"""プログラムやAIエージェントから使う入口。CLI (cli.py) も、同じ関数を呼ぶだけにしている。

    capabilities()             できること
    schema(name)               入出力のJSON Schema
    inspect(path)              ケースに入っている時刻・量・境界面
    execute(request)           要求 (辞書かJSONファイル) の検査 / 実行。結果は report の辞書

execute は例外を投げず、失敗も report (要求を識別できないときは intake_error) で返す。
VTKのエラー出力を差し替えるため、1つのプロセスの中では1件ずつ順番に実行する。
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import platform
import re
import subprocess
import threading
import time
import traceback
from dataclasses import asdict, dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import vtkmodules
from jsonschema import Draft202012Validator
from vtkmodules.vtkCommonCore import vtkOutputWindow, vtkStringOutputWindow

from . import __version__, defaults
from .data import LoadCancelled, LoadError, discover, fields_of, load_step, names_in, raw_step
from .foam import DERIVED, find_case
from .metrics import EmptyRegion, Raw, describe
from .render import BadImage, check_position, draw, resolve

TOOL = "ofviewer"
COMMAND = "ofviewer-cli"
SCHEMAS = Path(__file__).with_name("schemas")
SCHEMA_NAMES = ("request", "parameters", "report", "manifest", "capabilities", "intake_error", "inspect")
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
CRITERIA = ["requested_metrics_are_finite: required", "solver_convergence: not_evaluated (このツールでは判定しない)",
            "experimental_validation: not_evaluated (このツールでは照合しない)", "mesh_quality: not_specified"]
HINTS = {
    "case.not_found": "パスを確認してください。相対パスは、要求ファイルの場所を基準にします。",
    "case.unsupported": "OpenFOAMのケースフォルダか、.foam / .vtu / .vtm / .vtk / .series を指定してください。",
    "case.collated": "reconstructPar を実行してから指定してください。",
    "case.multi_region": "foamToVTK で領域ごとに変換し、その出力を指定してください。",
    "case.no_mesh": "constant/polyMesh のあるケースを指定してください。",
    "case.no_results": "計算結果の時刻が出力されているか確認してください。",
    "case.unreadable": "ファイルが壊れていないか、計算が書き込み中でないか確認してください。",
    "field.unreadable": "その量のファイルに nan などが入っていないか (計算の発散)、書き込みが終わっているかを確認してください。",
}
_lock = threading.Lock()


@dataclass
class Issue:
    code: str
    message: str
    path: str | None
    hint: str
    retryable: bool = False


class Stop(Exception):
    """処理を打ち切って、終了値と理由を返す。"""

    def __init__(self, exit_code: int, *issues: Issue):
        super().__init__(issues[0].message)
        self.exit_code, self.issues = exit_code, list(issues)


class IntakeError(Exception):
    """どの要求か識別できない。"""

    def __init__(self, code, message, hint):
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


# ---------------------------------------------------------------- 仕様の公開

@lru_cache
def version() -> str:
    """版番号。ソースから動かすときはGitの版、配布用exeでは作成時に埋め込んだ版を付ける。"""
    root = Path(__file__).resolve().parents[1]
    mark = Path(__file__).with_name("_build.txt")
    try:
        if (root / ".git").exists():
            out = subprocess.run(["git", "-C", str(root), "describe", "--always", "--dirty", "--exclude=*"],
                                 capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
            commit = out.stdout.strip() if out.returncode == 0 else ""
        else:
            commit = mark.read_text(encoding="utf-8").strip()
    except (OSError, subprocess.SubprocessError):
        commit = ""
    return f"{__version__}+{commit.replace('-', '.')}" if commit else __version__


def schema(name: str) -> dict:
    if name not in SCHEMA_NAMES:
        raise KeyError(name)
    return json.loads((SCHEMAS / f"{name}.schema.json").read_text(encoding="utf-8"))


def capabilities() -> dict:
    return {
        "schema_version": "1.1", "tool": TOOL, "tool_version": version(), "core_schema_versions": ["1.0"],
        "operations": ["validate", "run"],
        "schemas": {name: f"{COMMAND} schema {name}" for name in SCHEMA_NAMES},
        "features": ["intake_error", "inspect", "images", "metrics", "lineage"],
        "limitations": [
            "計算済みの結果を読むだけで、流体解析は実行しない。",
            "元の解析の収束、メッシュ品質、実験との一致は判定しない。eligible_for_ranking は常に false。",
            "複数領域のケースとcollated形式は直接読めない。",
            "VTK形式には単位の記録がない。単位が分からない評価値は、units で指定しない限り警告を付けて省く。",
            "値の単位は換算しない。非圧縮性ソルバーの p は、密度で割った値 (m²/s²) のまま返す。",
            "評価値はセル値と境界面の値、画像の色は節点へ平均した値を使うため、最小・最大は一致しないことがある。",
            "値の記録がない境界面 (cyclic など) では、隣のセルの値などで代用し、警告を付ける。",
            "flow_rate は面の流速から計算する。ソルバーの phi とは一致しないことがある。",
            "時刻が秒か、定常計算の反復回数かは判定しない。",
            "2次元計算の flow_rate は、メッシュの厚さの分だけの値。",
            "画像の作成にはOpenGLが要る。動作を確認したのはWindowsだけ。",
        ],
        "examples": [f"{COMMAND} inspect <ケース> --json", f"{COMMAND} inspect <ケース> --load --json",
                     f"{COMMAND} validate request.json --json", f"{COMMAND} run request.json --json",
                     f"{COMMAND} run request.json --json --parent runs/r001 --reason \"断面を下流へ移動\""],
    }


def inspect(path, at: float | None = None, load: bool = False) -> dict:
    """ケースの中身。load を付けるとメッシュも読み、寸法と値の範囲を加える。"""
    with _vtk_messages():
        case = discover(path)
        step = case.steps[-1] if at is None else _find_step(case, at)
        names, components = _inventory(step)
        frame = load_step(step) if load else None
        if frame:
            components = dict(fields_of(frame))
            names = list(components)
        units = defaults.units_of(case)
        out = {
            "schema_version": "1.0", "kind": "inspect", "tool": TOOL, "tool_version": version(),
            "case": str(Path(path).resolve()), "name": case.name,
            "format": "openfoam" if step.foam else "vtk",
            "decomposed": bool(step.foam) and len(step.foam.folders) > 1,
            "times": [s.time for s in case.steps], "time": step.time,
            "length_unit": defaults.length_unit_of(case) or None,
            "fields": None if names is None else [
                {"name": n, "label": defaults.LABELS.get(n), "components": components.get(n),
                 "unit": _public_unit(units.get(n))} for n in names],
            "patches": _patches(step), "size_mb": round(step.megabytes(), 3),
        }
        if frame:
            box = frame.grid.GetBounds()
            out["bounds"] = {a: [box[2 * i], box[2 * i + 1]] for i, a in enumerate("xyz")}
            out["cells"] = frame.grid.GetNumberOfCells()
            out["parts"] = [{"name": p.name, "outer": p.outer} for p in frame.parts]
            out["display_ranges"] = {n: [_finite(x) for x in frame.grid.GetPointData().GetArray(n).GetRange(-1 if c > 1 else 0)]
                                     for n, c in components.items()}
        return out


def _finite(x):
    return x if math.isfinite(x) else None


def _public_unit(unit: str | None) -> str | None:
    """内部では無次元を「-」と書くが、公開する結果では「1」とする。"""
    return "1" if unit == "-" else unit or None


def _patches(step) -> list[dict] | None:
    if step.foam:
        return [{"name": n, "type": kind} for n, kind in step.foam.patches.items()]
    return [{"name": n, "type": None} for n, _ in step.patches] or None


def _inventory(step) -> tuple[list[str] | None, dict[str, int]]:
    return names_in(step), step.foam.components if step.foam else {}


def _find_step(case, at: float):
    step = min(case.steps, key=lambda s: abs(s.time - at))
    if abs(step.time - at) > 1e-9 * max(1, abs(at)):
        times = [s.time for s in case.steps]
        shown = "、".join(f"{t:g}" for t in times[:20]) + (f" … (全{len(times)}個)" if len(times) > 20 else "")
        raise Stop(1, Issue("time.not_found", f"時刻 {at:g} の結果がありません。", "/parameters/time", f"使える時刻: {shown}"))
    return step


class _vtk_messages:
    """VTKの警告が標準出力やウィンドウに出ないよう、文字列として受け取る。"""

    def __enter__(self):
        _lock.acquire()
        self.before, self.window = vtkOutputWindow.GetInstance(), vtkStringOutputWindow()
        vtkOutputWindow.SetInstance(self.window)
        return self

    def text(self) -> str:
        return self.window.GetOutput() or ""

    def __exit__(self, *_):
        vtkOutputWindow.SetInstance(self.before)
        _lock.release()


# ---------------------------------------------------------------- 要求の受付

def read_json(data: bytes) -> dict:
    """重複キー、NaN、無限大を認めずに読む。"""
    def unique(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise IntakeError("request.duplicate_key", f"キー「{k}」が重複しています。", "同じキーは1つにしてください。")
            out[k] = v
        return out

    def number(text):
        if not math.isfinite(value := float(text)):
            raise IntakeError("request.not_finite", f"有限でない数値があります: {text}", "有限の数値にしてください。")
        return value

    try:
        return json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique, parse_float=number, parse_constant=number)
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise IntakeError("request.invalid_json", f"要求をJSONとして読めません。{e}", "UTF-8のJSONか確認してください。") from e


def _pointer(parts) -> str:
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def _schema_issues(name: str, value, base: str) -> list[Issue]:
    issues = []
    for e in sorted(Draft202012Validator(schema(name)).iter_errors(value), key=lambda e: _pointer(e.absolute_path)):
        hint = e.schema.get("description") if isinstance(e.schema, dict) else None
        issues.append(Issue(f"{name}.{e.validator}", f"仕様に合わない値があります: {e.message[:300]}",
                            (base + _pointer(e.absolute_path)) or None,
                            hint or f"{COMMAND} schema {name} で仕様を確認してください。"))
    return issues


def _intake(request, operation) -> None:
    """report を作れるだけの識別子がそろっているか。"""
    if not isinstance(request, dict):
        raise IntakeError("request.not_object", "要求はJSONのオブジェクトにしてください。", f"{COMMAND} schema request を参照してください。")
    if request.get("schema_version") != "1.0":
        raise IntakeError("request.unsupported_version", "schema_version は \"1.0\" だけに対応しています。",
                          "schema_version を \"1.0\" にし、その仕様に合わせてください。")
    if request.get("tool") != TOOL:
        raise IntakeError("request.tool_mismatch", f"tool が「{TOOL}」ではありません。", "別のツールへの要求でないか確認してください。")
    for key in ("case_id", "run_id"):
        if not isinstance(request.get(key), str) or not IDENTIFIER.fullmatch(request[key]):
            raise IntakeError("request.bad_identifier", f"{key} がないか、使えない文字が入っています。",
                              "英数字で始まり、英数字と _ . - だけの文字列にしてください。")
    if request.get("operation") not in ("validate", "run"):
        raise IntakeError("request.unsupported_operation", "operation は validate か run にしてください。",
                          f"{COMMAND} capabilities --json で、使える操作を確認してください。")
    if operation and request["operation"] != operation:
        raise IntakeError("request.operation_mismatch",
                          f"コマンドは {operation} ですが、要求の operation は {request['operation']} です。",
                          "コマンドと要求の operation を同じにしてください。")


# ---------------------------------------------------------------- 検査

@dataclass
class Plan:
    """メッシュを読む前の検査を通った要求。"""
    params: dict
    case: object
    step: object
    names: list[str] | None
    components: dict[str, int]
    units: dict[str, str]  # 内部の書き方 (無次元は「-」)
    length_unit: str
    warnings: list[Issue]
    unchecked: list[str]


def check(params: dict, base: Path) -> Plan:
    issues = _schema_issues("parameters", params, "/parameters")
    if issues:
        raise Stop(1, *issues)
    params = copy.deepcopy(params)
    params["case"] = str((base / params["case"]).resolve())
    try:
        case = discover(params["case"])
    except LoadError as e:
        raise Stop(1, _load_issue(e, "/parameters/case")) from e
    params.setdefault("time", "latest")
    step = case.steps[-1] if params["time"] == "latest" else _find_step(case, params["time"])
    params["time"] = step.time
    try:
        names, components = _inventory(step)
    except LoadError as e:
        raise Stop(1, _load_issue(e, "/parameters/case")) from e
    units, length_unit = defaults.units_of(case), defaults.length_unit_of(case)
    recorded = set(units)
    unchecked = ["断面と出発点の位置が計算領域に入るか", "量のファイルを最後まで読めるか"]
    if names is None:
        unchecked.append("量の名前")

    def bad(code, message, path, hint):
        issues.append(Issue(code, message, "/parameters" + path, hint))

    for name, unit in params.setdefault("units", {}).items():
        unit = "-" if unit == "1" else unit
        if name in recorded and units[name] != unit:
            bad("unit.conflict", f"「{name}」の単位は {_public_unit(units[name])} と記録されています。", _pointer(["units", name]),
                "単位の指定を消すか、記録に合わせてください。このツールは値を換算しません。")
        elif names is not None and name not in names:
            bad("field.not_found", f"量「{name}」がありません。", _pointer(["units", name]), f"使える量: {'、'.join(names)}")
        else:
            units[name] = unit

    patches = _patches(step)
    known = [p["name"] for p in patches] if patches else None

    def field(item, path):
        name = item["field"]
        if names is not None and name not in names:
            bad("field.not_found", f"量「{name}」がありません。", path + "/field", f"使える量: {'、'.join(names)}")
        elif components.get(name) == 1 and "component" in item:
            bad("component.not_vector", f"「{name}」はスカラー量なので、成分を選べません。", path + "/component", "component を消してください。")

    def length(position, path):
        if position["unit"] == "m" and length_unit != "m":
            bad("unit.unknown_length", "このファイルには長さの単位の記録がありません。", path + "/unit",
                "ファイルの座標の数値で指定し、unit を \"file\" にしてください。")
        elif length_unit:
            position["unit"] = length_unit

    def patch(name, path):
        if known is not None and name not in known:
            bad("patch.not_found", f"境界面「{name}」がありません。", path, f"使える境界面: {'、'.join(known)}")

    empty = {p["name"] for p in patches or () if p["type"] == "empty"}
    for kind in ("images", "metrics"):
        seen = set()
        for i, item in enumerate(params.get(kind, [])):
            if item["name"].lower() in seen:
                bad("name.duplicate", f"名前「{item['name']}」が重複しています。", f"/{kind}/{i}/name", "別の名前にしてください。")
            seen.add(item["name"].lower())
    for i, image in enumerate(params.get("images", [])):
        path = f"/images/{i}"
        field(image, path)
        if "section" in image:
            length(image["section"]["position"], path + "/section/position")
        seed = image.get("streams", {}).get("seed")
        if isinstance(seed, dict):
            if "patch" in seed:
                patch(seed["patch"], path + "/streams/seed/patch")
            else:
                length(seed, path + "/streams/seed")
        for k, name in enumerate(image.get("parts", [])):
            patch(name, f"{path}/parts/{k}")
        colors = image.get("color_range", "auto")
        if colors != "auto":
            unit = _public_unit(units.get(image["field"])) or "file"
            if colors["unit"] != unit:
                bad("unit.mismatch", f"色の範囲の単位は {unit} にしてください (指定は {colors['unit']})。",
                    path + "/color_range/unit", "数値も、その単位の値になっているか確認してください。")
            if colors["min"] >= colors["max"]:
                bad("range.invalid", "色の範囲の下限は、上限より小さくしてください。", path + "/color_range", "min < max にしてください。")
        if components and set(image["show"]) & {"streams", "vectors", "lic"} \
                and not defaults.velocity_of([(n, components[n]) for n in names]):
            bad("velocity.not_found", "流線・ベクトル・LICに使う流速がありません。", path + "/show", "slice か cut だけにしてください。")
    for i, metric in enumerate(params.get("metrics", [])):
        path = f"/metrics/{i}"
        field(metric, path)
        if metric["statistic"] == "flow_rate":
            if components.get(metric["field"]) == 1:
                bad("metric.not_velocity", "flow_rate には流速 (ベクトル量) を指定してください。", path + "/field", "例: U")
            if "component" in metric:
                bad("component.not_allowed", "flow_rate は法線方向の流速を使うので、成分を選べません。", path + "/component",
                    "component を消してください。")
        for key in ("region", "minus"):
            region = metric.get(key, {})
            if "patch" in region:
                if patches is None:
                    bad("patch.unavailable", "このファイルには境界面の名前がありません。", f"{path}/{key}/patch",
                        "OpenFOAMのケースか、boundary を含む foamToVTK の出力を指定してください。")
                patch(region["patch"], f"{path}/{key}/patch")
                if region["patch"] in empty:
                    bad("patch.no_values", f"「{region['patch']}」は2次元計算の empty 面なので、値がありません。", f"{path}/{key}/patch",
                        "別の境界面か断面を指定してください。")
            if "section" in region:
                length(region["section"]["position"], f"{path}/{key}/section/position")
            if "volume" in region and metric["statistic"] == "flow_rate":
                bad("region.not_surface", "flow_rate は面でだけ計算できます。", f"{path}/{key}", "patch か section を指定してください。")
        if len({"volume" in metric[k] for k in ("region", "minus") if k in metric}) > 1:
            bad("region.mixed", "体積の値と面の値の差は計算できません。", path + "/minus", "同じ種類の領域どうしにしてください。")
    if issues:
        raise Stop(1, *issues)
    warnings = [w for i, m in enumerate(params.get("metrics", [])) if (w := _unit_warning(m, i, units, length_unit))]
    if step.foam and step.time == 0:
        warnings.append(Issue("time.initial_condition", "時刻0は初期条件で、計算した結果ではない可能性があります。", "/parameters/time",
                              "計算が済んでいるか、inspect の times で確認してください。"))
    return Plan(params, case, step, names, components, units, length_unit, warnings, unchecked)


def _unit_warning(metric, index, units, length_unit) -> Issue | None:
    name, unit = metric["field"], units.get(metric["field"])
    if metric["statistic"] == "flow_rate" and unit and (unit != "m/s" or length_unit != "m"):
        return Issue("metric.unit_unknown", f"「{metric['name']}」を省きました。体積流量は、流速が m/s で、座標が m の結果でだけ計算します。",
                     f"/parameters/metrics/{index}", "OpenFOAMのケースを直接指定してください。")
    if not unit:
        return Issue("metric.unit_unknown", f"「{metric['name']}」を省きました。「{name}」の単位が分かりません。",
                     f"/parameters/metrics/{index}", f"単位が分かっていれば、units に {{\"{name}\": \"単位\"}} を加えてください。")
    return None


def _load_issue(e: LoadError, path) -> Issue:
    return Issue(e.code, str(e).replace("\n", " "), path, HINTS.get(e.code, HINTS["case.unreadable"]))


def read_parameters(path) -> tuple[dict, Path, dict | None]:
    """保存された条件を読む。(parameters, 相対パスの基準, 実行の記録) を返す。

    path: 要求のJSON、resolved_input.json、または実行結果のフォルダ。
    実行結果のフォルダの中の要求は、元の場所からの相対パスを含むことがあるので、resolved_input.json を使う。
    """
    path = Path(path).resolve()
    folder = path if path.is_dir() else path.parent
    record = None
    if (folder / "report.json").is_file() and (folder / "resolved_input.json").is_file():
        path = folder / "resolved_input.json"
        record = {name: read_json((folder / f"{name}.json").read_bytes()) for name in ("report", "manifest")
                  if (folder / f"{name}.json").is_file()}
    value = read_json(path.read_bytes())
    if isinstance(value, dict) and "parameters" in value:
        _intake(value, None)
        if issues := _schema_issues("request", value, ""):
            raise Stop(1, *issues)
        value = value["parameters"]
    if issues := _schema_issues("parameters", value, "/parameters"):
        raise Stop(1, *issues)
    return value, folder, record


def is_saved(path) -> bool:
    """保存された条件か、実行結果のフォルダか。"""
    path = Path(path)
    return path.suffix.lower() == ".json" or (path.is_dir() and (path / "resolved_input.json").is_file())


def enclosing_case(path: Path) -> Path | None:
    """その場所を含むOpenFOAMのケース。"""
    return next((d for d in (path, *path.parents) if d.is_dir() and find_case(d) == d), None)


# ---------------------------------------------------------------- 実行

class _Run:
    """1回分の実行と、その記録。"""

    def __init__(self, request: dict, raw: bytes, base: Path, invocation: str, parent, reason, log):
        self.request, self.raw, self.base, self.invocation = request, raw, base, invocation
        self.parent, self.reason = parent, reason
        self.started, self.clock = datetime.now().astimezone(), time.perf_counter()
        self.echo, self.lines = log, []
        self.out: Path | None = None
        self.metrics, self.warnings, self.artifacts, self.diagnostics = {}, [], [], {}
        self.resolved = self.dependencies = None
        self.changes, self.parent_case = [], None
        self.quality = "not_evaluated"

    def log(self, text):
        line = f"[{time.perf_counter() - self.clock:8.2f}s] {text}"
        self.lines.append(line)
        if self.echo:
            self.echo(line)

    def write(self, name, value, role):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        (self.out / name).write_text(text, encoding="utf-8", newline="\n")
        if role:
            self.artifacts.append({"role": role, "path": name})

    def claim_output(self):
        """結果の置き場所を新しく作る。既存の結果や、元のケースの中には書かない。"""
        where = self.request.get("output_dir")
        if not isinstance(where, str) or not where:
            return  # 仕様の検査で報告する
        out = (self.base / where).resolve()
        hint = "実行ごとに、まだない別のフォルダを指定してください。"
        if out.exists():
            raise Stop(1, Issue("output.exists", f"出力先が既にあります: {out}", "/output_dir", hint))
        if inside := enclosing_case(out):
            raise Stop(1, Issue("output.inside_case", f"出力先がOpenFOAMのケースの中にあります: {inside}", "/output_dir",
                                "ケースの外のフォルダを指定してください。"))
        try:
            out.mkdir(parents=True, exist_ok=False)
        except FileExistsError as e:
            raise Stop(1, Issue("output.exists", f"出力先が既にあります: {out}", "/output_dir", hint)) from e
        except OSError as e:
            raise Stop(1, Issue("output.not_writable", f"出力先を作れません: {e}", "/output_dir", "書き込める場所を指定してください。")) from e
        self.out = out

    def go(self):
        self.claim_output()
        issues = _schema_issues("request", self.request, "")
        if issues:
            raise Stop(1, *issues)
        if (self.parent is None) != (self.reason is None) or (self.reason is not None and not self.reason.strip()):
            raise Stop(1, Issue("lineage.incomplete", "親の実行と変更理由は、両方を指定してください。", None, "--parent と --reason をそろえてください。"))
        self.log(f"検査を開始: {self.request['parameters'].get('case')}")
        plan = check(self.request["parameters"], self.base)
        self.warnings += plan.warnings
        if self.request["operation"] == "validate":
            self.warnings.append(Issue("validate.not_checked", "メッシュを読むまで確認できない項目があります: " + "、".join(plan.unchecked),
                                       None, "run の実行時に検査します。"))
            if self.parent is not None:
                self.warnings.append(Issue("lineage.not_recorded", "validate では、親の実行との関係を検査も記録もしません。", None,
                                           "run に --parent と --reason を付けてください。"))
            return
        self.run(plan)

    def run(self, plan: Plan):
        p, step = plan.params, plan.step
        images, metrics = p.get("images", []), p.get("metrics", [])
        frame = raw = None
        fields, needed = [], [m for m in metrics if not _unit_warning(m, 0, plan.units, plan.length_unit)]
        try:
            if images:
                if step.foam:
                    # 使う量だけを読む。流速は流線などのほか、壁の色の判断にも使う
                    velocity = defaults.velocity_of([(n, plan.components[n]) for n in plan.names])
                    step.foam.fields = [n for n in plan.names if n == velocity or n in {i["field"] for i in images}]
                self.log(f"表示用のデータを読み込み中 (時刻 {step.time:g})")
                frame = load_step(step, lambda _: True)
                fields = fields_of(frame)
            if metrics:
                self.log("評価値用のデータを読み込み中")
                raw = Raw(*raw_step(step, sorted({m["field"] for m in metrics})))
        except LoadCancelled:
            raise
        except LoadError as e:
            raise Stop(3, _load_issue(e, "/parameters/case")) from e
        self.resolve(plan, frame, dict(fields), raw)
        self.trace(plan)
        if images:
            info = {"fields": fields, "units": plan.units, "length_unit": plan.length_unit, "case": plan.case.name,
                    "time": "" if len(plan.case.steps) == 1 and step.time == 0 else f"{step.time:g}"}
            for i, image in enumerate(p["images"]):
                self.log(f"画像を作成中: {image['name']}")
                name = f"{image['name']}.png"
                try:
                    used, notes = draw(image, frame, self.out / name, info)
                except OSError as e:
                    raise Stop(3, Issue("image.not_written", str(e).replace("\n", " "), f"/parameters/images/{i}",
                                        "空き容量と書き込みの権限を確認してください。")) from e
                self.artifacts.append({"role": "image", "path": name})
                self.diagnostics.setdefault("images", {})[image["name"]] = used
                self.warnings += [Issue(code, f"{image['name']}: {text}", f"/parameters/images/{i}",
                                        "意図した表示か、画像と diagnostics.json で確認してください。") for code, text in notes]
        self.measure(plan, raw, needed)

    def resolve(self, plan, frame, components, raw):
        """メッシュを読んで初めて分かる指定の誤りを調べ、省略された設定を埋める。"""
        issues = []

        def attempt(path, action):
            try:
                return action()
            except BadImage as e:
                issues.append(Issue(e.code, e.message, path + e.path, e.hint))

        for i, image in enumerate(plan.params.get("images", [])):
            path, name = f"/parameters/images/{i}", image["field"]
            if name not in components:
                if step_has(plan, name):
                    raise Stop(3, Issue("field.unreadable", f"量「{name}」を読めませんでした。", path + "/field", HINTS["field.unreadable"]))
                issues.append(Issue("field.not_found", f"量「{name}」がありません。", path + "/field", f"使える量: {'、'.join(components)}"))
                continue
            if components[name] == 1 and "component" in image:
                issues.append(Issue("component.not_vector", f"「{name}」はスカラー量なので、成分を選べません。", path + "/component",
                                    "component を消してください。"))
                continue
            if set(image["show"]) & {"streams", "vectors", "lic"} and not defaults.velocity_of(components.items()):
                issues.append(Issue("velocity.not_found", "流線・ベクトル・LICに使う流速がありません。", path + "/show",
                                    "slice か cut だけにしてください。"))
                continue
            full = attempt(path, lambda: resolve(image, frame, components[name], plan.length_unit))
            if full:
                plan.params["images"][i] = full
        for i, metric in enumerate(plan.params.get("metrics", [])):
            path, count = f"/parameters/metrics/{i}", raw.components(metric["field"])
            if count not in (1, 3):
                issues.append(Issue("field.not_found", f"量「{metric['field']}」がないか、スカラーでもベクトルでもありません。",
                                    path + "/field", f"{COMMAND} inspect で量を確認してください。"))
            elif metric["statistic"] == "flow_rate":
                if count == 1:
                    issues.append(Issue("metric.not_velocity", "flow_rate には流速 (ベクトル量) を指定してください。", path + "/field", "例: U"))
            elif count == 1 and "component" in metric:
                issues.append(Issue("component.not_vector", f"「{metric['field']}」はスカラー量なので、成分を選べません。",
                                    path + "/component", "component を消してください。"))
            elif count == 3:
                metric.setdefault("component", "magnitude")
            for key in ("region", "minus"):
                if "section" in metric.get(key, {}):
                    attempt(f"{path}/{key}", lambda: check_position(metric[key]["section"], raw.bounds, "/section/position/value"))
        if issues:
            raise Stop(1, *issues)
        self.resolved = plan.params

    def trace(self, plan):
        """使ったファイルのチェックサムと、親の実行との違いを記録する。"""
        step, p = plan.step, plan.params
        used = {i["field"] for i in p.get("images", [])} | {m["field"] for m in p.get("metrics", [])}
        if step.foam:
            if p.get("images"):
                used |= set(step.foam.fields)
            files = step.foam.files(step.time, sorted(used))
        else:
            files = step.volumes + [f for _, f in step.patches]
        self.log(f"元のファイルのチェックサムを計算中 ({len(files)}個)")
        self.dependencies = [{"path": str(f), "revision": f"sha256:{_sha256(f)}"} for f in files]
        if self.parent is None:
            return

        def bad(code, message, hint):
            raise Stop(1, Issue(code, message, None, hint))

        folder = Path(self.parent).resolve()
        try:
            manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
            before = json.loads((folder / manifest["resolved_input"]).read_text(encoding="utf-8"))
            files_before = {d["path"]: d["revision"] for d in manifest["dependencies"]}
            tool, parent_case = manifest["tool"], manifest["case_id"]
        except (OSError, ValueError, KeyError, TypeError) as e:
            bad("lineage.unreadable", f"親の実行の記録を読めません: {folder} ({e})", "manifest.json のある実行フォルダを指定してください。")
        if tool != TOOL:
            bad("lineage.other_tool", "親が、別のツールの実行です。", f"{TOOL} の実行フォルダを指定してください。")
        if parent_case == self.request["case_id"]:
            bad("lineage.same_case", "親と同じ case_id です。", "条件を変えたときは新しい case_id にし、同じ条件での再試行では親を指定しないでください。")
        self.changes = [{"path": path, "before": a, "after": b, "reason": self.reason}
                        for path, a, b in _differences(before, self.resolved, "/parameters")]
        now = {d["path"]: d["revision"] for d in self.dependencies}
        self.changes += [{"path": f"dependency:{f}", "before": files_before.get(f), "after": now.get(f), "reason": self.reason}
                         for f in sorted(files_before.keys() | now.keys()) if files_before.get(f) != now.get(f)]
        if not self.changes:
            bad("lineage.no_change", "親の実行と条件が同じです。", "同じ条件での再試行では、親を指定せず、同じ case_id と新しい run_id を使ってください。")
        self.parent_case = parent_case

    def measure(self, plan, raw, needed):
        wrong = []
        for i, metric in enumerate(plan.params.get("metrics", [])):
            if metric not in needed:
                continue
            self.log(f"評価値を計算中: {metric['name']}")
            path, component = f"/parameters/metrics/{i}", metric.get("component")
            values = []
            for key in ("region", "minus"):
                if key in metric:
                    try:
                        values.append(raw.value(metric["statistic"], metric["field"], component, metric[key]))
                    except EmptyRegion:
                        wrong.append(Issue("region.empty", f"「{metric['name']}」の領域に、面がありません。", f"{path}/{key}",
                                           "別の境界面か断面を指定してください。"))
                        break
            else:
                value = values[0] - (values[1] if len(values) > 1 else 0)
                if not math.isfinite(value):
                    wrong.append(Issue("metric.not_finite", f"「{metric['name']}」が有限の値になりません。計算が発散している可能性があります。",
                                       path, "元の解析のログと収束を確認してください。"))
                    continue
                unit = "m³/s" if metric["statistic"] == "flow_rate" else _public_unit(plan.units[metric["field"]])
                text = f"{describe(metric, plan.length_unit)}、時刻 {plan.step.time:g}"
                if metric["statistic"] == "flow_rate" and plan.step.foam and "empty" in plan.step.foam.patches.values():
                    text += f"、2次元計算の厚さ {min(raw.bounds[:, 1] - raw.bounds[:, 0]):.4g} m の分"
                self.metrics[metric["name"]] = {"value": value, "unit": unit, "definition": text}
        self.warnings += _assumed_values(plan, needed)
        for name in sorted(raw.from_points if raw else ()):
            self.warnings.append(Issue("metric.point_data_used", f"「{name}」にはセルの値がないため、節点の値を平均して使いました。", None,
                                       "精度が必要なら、OpenFOAMのケースを直接指定してください。"))
        if wrong:
            self.quality = "failed"
            raise Stop(2, *wrong)

    def finish(self, exit_code, issues, messages) -> dict:
        status = {0: "completed", 1: "rejected", 2: "completed", 3: "failed", 130: "cancelled"}[exit_code]
        reason = "completed" if exit_code == 0 else issues[0].code
        for issue in issues:
            self.log(f"{issue.code}: {issue.message}")
        self.log(f"終了: {status} ({reason})")
        report = {
            "schema_version": "1.0", "tool": TOOL, "case_id": self.request["case_id"], "run_id": self.request["run_id"],
            "operation": self.request["operation"], "tool_version": version(), "exit_code": exit_code,
            "execution_status": status, "stop_reason": reason, "convergence_status": "not_evaluated",
            "validation_status": "not_evaluated", "quality_status": self.quality, "eligible_for_ranking": False,
            "metrics": self.metrics, "warnings": [asdict(w) for w in self.warnings],
            "errors": [asdict(i) for i in issues], "artifacts": self.artifacts,
        }
        if not self.out:
            return report
        (self.out / "request.json").write_bytes(self.raw)
        self.artifacts.append({"role": "request", "path": "request.json"})
        if self.resolved is not None:
            self.write("resolved_input.json", self.resolved, "resolved_input")
        if self.diagnostics:
            self.write("diagnostics.json", self.diagnostics, "diagnostics")
        if messages:
            self.lines += ["", "--- VTK ---", messages]
        self.write("run.log", "\n".join(self.lines) + "\n", "log")
        if self.resolved is not None and self.dependencies is not None:
            self.write("manifest.json", {
                "schema_version": "1.0", "tool": TOOL, "case_id": report["case_id"], "run_id": report["run_id"],
                "operation": report["operation"], "tool_version": report["tool_version"],
                "started_at": self.started.isoformat(timespec="seconds"),
                "duration_s": round(time.perf_counter() - self.clock, 3), "invocation": self.invocation,
                "environment": f"{platform.platform()}; Python {platform.python_version()}; "
                               f"VTK {vtkmodules.__version__}",
                "solver": "not_applicable", "parallelism": min(16, os.cpu_count() or 1),
                "seed": 1 if any("streams" in i["show"] for i in self.resolved.get("images", [])) else None,
                "parent_case_id": self.parent_case, "changes": self.changes,
                "request": "request.json", "resolved_input": "resolved_input.json", "report": "report.json",
                "log": "run.log", "coordinate_system": "元の結果の座標系 (変換なし)",
                "unit_system": "元の結果の単位 (換算なし)。評価値の単位は report に記載",
                "dependencies": self.dependencies, "criteria": CRITERIA}, "manifest")
        self.write("report.json", report, None)
        return report


def _assumed_values(plan: Plan, metrics) -> list[Issue]:
    """値の記録がなく、読み込み時の推定値を使った境界面。"""
    if not plan.step.foam:
        return []
    found, read = [], {}
    for i, metric in enumerate(plan.params.get("metrics", [])):
        names = [metric[k]["patch"] for k in ("region", "minus") if "patch" in metric.get(k, {})]
        if metric not in metrics or not names:
            continue
        field = metric["field"]
        if field not in read:
            read[field] = plan.step.foam.conditions(plan.step.time, field)
        for name in names:
            kind, has_value = read[field].get(name, ("不明", False))
            if not has_value and kind not in DERIVED:
                found.append(Issue("metric.boundary_value_assumed",
                                   f"「{metric['name']}」: 境界面 {name} の {field} は値の記録がなく (境界条件 {kind})、隣のセルの値などで代用しました。",
                                   f"/parameters/metrics/{i}", "foamToVTK の出力を指定すると、OpenFOAMが計算した境界の値を使えます。"))
    return found


def step_has(plan: Plan, name: str) -> bool:
    return plan.names is not None and name in plan.names


def _sha256(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _differences(a, b, path):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(a.keys() | b.keys()):
            yield from _differences(a.get(k), b.get(k), path + _pointer([k]))
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            yield from _differences(x, y, f"{path}/{i}")
    elif a != b:
        yield path, a, b


def execute(request, operation: str | None = None, base=None, parent=None, reason: str | None = None,
            tracking_id: str | None = None, invocation: str | None = None, log=None) -> dict:
    """要求を検査・実行し、report (識別できない要求では intake_error) を返す。

    request: 要求の辞書か、JSONファイルの場所。base: 辞書のときの、相対パスの基準 (省略時は現在のフォルダ)
    parent, reason: 条件を変える元にした実行のフォルダと、変えた理由。log: 経過を1行ずつ受け取る関数
    """
    try:
        if isinstance(request, dict):
            try:
                raw = json.dumps(request, ensure_ascii=False, indent=2).encode("utf-8")
            except (TypeError, ValueError) as e:
                raise IntakeError("request.invalid_json", f"要求をJSONにできません。{e}", "JSONで表せる値にしてください。") from e
            base = Path(base or ".").resolve()
        else:
            path = Path(request).resolve()
            try:
                raw = path.read_bytes()
            except OSError as e:
                raise IntakeError("request.unreadable", f"要求のファイルを読めません: {e}", "パスを確認してください。") from e
            base = path.parent
        request = read_json(raw)
        _intake(request, operation)
    except IntakeError as e:
        return intake_error(e, tracking_id)

    run = _Run(request, raw, base, invocation or f"ofviewer.api.execute (operation={request['operation']})", parent, reason, log)
    with _vtk_messages() as vtk:
        code, issues = 0, []
        try:
            run.go()
        except Stop as e:
            code, issues = e.exit_code, e.issues
        except (KeyboardInterrupt, LoadCancelled):
            code, issues = 130, [Issue("cancelled", "中断しました。", None, "必要なら、新しい run_id で実行し直してください。", True)]
        except MemoryError:
            code, issues = 3, [Issue("system.out_of_memory", "メモリが足りません。", None, "他のプログラムを閉じるか、小さいケースで試してください。", True)]
        except OSError as e:
            code, issues = 3, [Issue("system.io_error", f"ファイルの読み書きに失敗しました: {e}", None, "ファイルの権限と空き容量を確認してください。", True)]
        except Exception as e:  # 想定外でも、壊れた出力ではなく記録を残す
            run.lines.append(traceback.format_exc())
            code, issues = 3, [Issue("internal.error", f"想定外のエラー: {type(e).__name__}: {e}", None, "run.log を開発者に送ってください。")]
        try:
            return run.finish(code, issues, vtk.text())
        except OSError as e:
            run.out, run.artifacts = None, []
            return run.finish(3, [Issue("output.not_written", f"結果を保存できませんでした: {e}", "/output_dir",
                                        "空き容量と書き込みの権限を確認してください。", True)], "")


def intake_error(e, tracking_id=None) -> dict:
    return {"schema_version": "1.1", "kind": "intake_error", "tool": TOOL, "tracking_id": tracking_id, "exit_code": 1,
            "code": e.code, "message": e.message, "hint": e.hint, "retryable": False}
