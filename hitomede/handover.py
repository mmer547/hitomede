"""画面の状態と、CLIの要求 (JSON) の受け渡し。"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

from . import api, defaults

LETTERS = "xyz"
SHOWS = ("slice", "cut", "streams", "vectors", "lic")


def image_of(window, name="view") -> dict:
    """いま画面に出ている3D表示を、要求の image にする。"""
    v, scene = window.view, window.scene
    unit = v.length_unit or "file"
    shows = [k for k in SHOWS if getattr(v, k)]
    seed = "section"
    if v.seed == "point":
        if v.seed_point is None:  # まだ場所を選んでいないので、流線は出ていない
            shows = [k for k in shows if k != "streams"]
        else:
            point = np.clip(v.seed_point, scene.bounds[:, 0], scene.bounds[:, 1])
            seed = {"point": [float(x) for x in point], "unit": unit}
    elif v.seed != "section":
        seed = {"patch": v.seed}
    camera = scene.renderer.GetActiveCamera()
    out = {
        "name": name, "field": v.field, "show": shows,
        "section": {"axis": LETTERS[v.axis], "position": {"value": float(v.position), "unit": unit}},
        "keep_side": "negative" if v.flip else "positive", "color_range": "auto", "palette": v.palette,
        "streams": {"seed": seed, "count": v.seed_count, "spread": v.seed_spread},
        "vectors": {"density": v.arrow_density, "scale": v.arrow_scale, "uniform": v.arrow_uniform},
        "lic_on": "surface" if v.lic_on_surface else "section",
        "parts": [n for n, a in scene.part_actors.items() if a.GetVisibility()],
        "surface_colored": v.surface_colored, "surface_opacity": v.surface_opacity, "outline": v.outline,
        "view": {"position": list(camera.GetPosition()), "focal_point": list(camera.GetFocalPoint()),
                 "view_up": list(camera.GetViewUp()), "parallel_scale": camera.GetParallelScale(),
                 "view_angle": camera.GetViewAngle()},
        "perspective": not camera.GetParallelProjection(),
        "size": [max(200, min(4096, n)) for n in window.window3d.GetSize()],
    }
    if dict(window.fields)[v.field] == 3:
        out["component"] = ("magnitude", *LETTERS)[v.component + 1]
    if v.vmin < v.vmax:
        units = {**defaults.units_of(window.loader.case), **given_units(window)}
        out["color_range"] = {"min": float(v.vmin), "max": float(v.vmax), "unit": public(units.get(v.field)) or "file"}
    return out


def public(unit):
    return "1" if unit == "-" else unit


def given_units(window) -> dict[str, str]:
    """利用者が入力した単位。ファイルに記録のある量は、記録の方を使う。"""
    recorded = defaults.units_of(window.loader.case)
    names = {n for n, _ in window.fields}
    return {n: public(u) for n, u in window._units.items() if u and n in names and n not in recorded}


def save(window, path) -> str:
    """条件を要求のファイルに保存し、再実行するコマンドを返す。"""
    path = Path(path).resolve()
    now = datetime.now()
    stamp = f"{now:%Y%m%d-%H%M%S}"
    out = f"runs/{stamp}"
    if case := api.enclosing_case(path.parent):  # ケースの中には結果を書き込まない
        out = str(case.parent / "hitomede_runs" / stamp)
    parameters = {"case": str(window.source), "time": window.loader.case.steps[window.step].time,
                  "images": [image_of(window, window.image_name)]}
    if units := given_units(window):
        parameters["units"] = units
    if window.kept_metrics:
        parameters["metrics"] = window.kept_metrics
    request = {"schema_version": "1.0", "tool": api.TOOL, "case_id": f"gui-{stamp}", "run_id": f"r-{stamp}",
               "operation": "run", "parameters": parameters, "output_dir": out}
    path.write_text(json.dumps(request, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return command(path)


def command(path) -> str:
    if getattr(sys, "frozen", False):
        program = Path(sys.executable).with_name(f"{api.COMMAND}.exe")
    else:
        program = Path(__file__).resolve().parents[1] / f"{api.COMMAND}.bat"
    program = f'& "{program}"' if " " in str(program) else str(program)  # & はPowerShell用
    return f'{program} run "{path}" --json'


def summary(record: dict | None) -> str:
    """実行の記録のうち、人が確かめるべきこと。"""
    if not record:
        return ""
    report, manifest = record.get("report", {}), record.get("manifest", {})
    lines = [f"ケース {report.get('case_id')}　実行 {report.get('run_id')}　終了値 {report.get('exit_code')}"]
    if metrics := report.get("metrics"):
        lines += ["", "■ 評価値"] + [f"{n} = {m['value']:.6g} {'' if m['unit'] == '1' else m['unit']}\n　{m['definition']}"
                                     for n, m in metrics.items()]
    if changes := manifest.get("changes"):
        lines += ["", f"■ 元の条件 ({manifest.get('parent_case_id')}) からの変更: {changes[0]['reason']}"]
        lines += [f"{c['path'].removeprefix('/parameters/')}: {_short(c['before'])} → {_short(c['after'])}" for c in changes[:15]]
        if len(changes) > 15:
            lines.append(f"ほか {len(changes) - 15} 件")
    for title, key in (("■ エラー", "errors"), ("■ 警告", "warnings")):
        if report.get(key):
            lines += ["", title] + [x["message"] for x in report[key]]
    lines += ["", "元の解析の収束と、実験との一致は、確認していません。"]
    return "\n".join(lines)


def _short(value) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 60 else text[:57] + "…"
