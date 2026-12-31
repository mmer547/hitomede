"""結果ファイルの探索と読み込み。

foamToVTK の出力 (.vtm.series / .vtm / internal.vtu / 旧形式 .vtk) と、
単体の .vtu、OpenFOAMのケース (foam.py) の、どれを選んでも同じ「ケース」として扱えるようにする。
"""
from __future__ import annotations

import json
import re
import threading
import xml.etree.ElementTree as ET
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np
from vtkmodules.numpy_interface import dataset_adapter as dsa
from vtkmodules.util.numpy_support import numpy_to_vtk, numpy_to_vtkIdTypeArray, vtk_to_numpy
from vtkmodules.vtkCommonCore import vtkCommand
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData, vtkUnstructuredGrid
from vtkmodules.vtkFiltersCore import vtkAppendFilter, vtkCellDataToPointData, vtkCleanPolyData
from vtkmodules.vtkFiltersGeometry import vtkGeometryFilter
from vtkmodules.vtkIOLegacy import vtkDataSetReader
from vtkmodules.vtkIOXML import vtkXMLPolyDataReader, vtkXMLUnstructuredGridReader

from .foam import FoamCase, LoadCancelled, LoadError, find_case

EXTENSIONS = (".series", ".vtm", ".vtu", ".vtk")
OWNER = "ofv_owner"  # 表面の各面がどのセルに属するか (内部用)
HIDDEN_FIELDS = re.compile(r"^(vtk|ofv_|cellID|procID|patchID|pointID|TimeValue|Normals$)", re.I)
GROUND_NAMES = re.compile(r"ground|floor|terrain|road|lower|bottom", re.I)


@dataclass
class Step:
    time: float
    volumes: list[Path]
    patches: list[tuple[str, Path]] = field(default_factory=list)
    foam: FoamCase | None = None  # OpenFOAMのケースから直接読む場合

    def megabytes(self) -> float:
        if self.foam:
            return self.foam.megabytes(self.time)
        return sum(p.stat().st_size for p in self.volumes if p.exists()) / 1e6


@dataclass
class Case:
    name: str
    steps: list[Step]
    is_foam: bool = False  # OpenFOAMの結果か (単位系がSIだと分かる)
    units: dict[str, str] = field(default_factory=dict)  # ファイルに記録されている単位


@dataclass
class Part:
    name: str
    surface: vtkPolyData
    visible: bool
    outer: bool  # 計算領域の外枠 (入口・出口・対称面など) だけでできた面か


@dataclass
class Frame:
    grid: vtkUnstructuredGrid
    parts: list[Part]
    size_mb: float


# ---------------------------------------------------------------- 探索

def discover(path) -> Case:
    path = Path(path).resolve()
    if not path.exists():
        raise LoadError(f"ファイルが見つかりません。\n{path}", "case.not_found")
    if path.suffix not in EXTENSIONS and (root := find_case(path)):
        try:
            foam = FoamCase(root)
        except LoadError:
            # 元の結果がなくても、変換済みのVTKがあればそれを開く
            try:
                path = _main_file(root)
            except LoadError:
                path = None
            if path is None:
                raise
        else:
            return Case(root.name, [Step(t, [], foam=foam) for t in sorted(foam.times)], True, foam.units)
    if path.is_dir():
        path = _main_file(path)
    if path.suffix == ".vtu":
        # foamToVTK の internal.vtu を直接選んだ場合は、形状も含む親の .vtm を使う
        vtm = path.parent.with_name(path.parent.name + ".vtm")
        if vtm.exists() and any(_same(p, path) for p in _parse_vtm(vtm)[0]):
            path = vtm
    if path.suffix not in EXTENSIONS:
        raise LoadError("対応しているのは、OpenFOAMのケースフォルダと .foam / .vtu / .vtm / .vtk / .series ファイルです。",
                        "case.unsupported")

    if path.suffix == ".series":
        entries = _read_series(path)
        name = path.name.split(".")[0]
    else:
        entries, name = _siblings(path)
    if not entries:
        raise LoadError(f"読み込める結果がありません。\n{path}", "case.no_results")
    steps = [_make_step(p, t) for t, p in entries]
    first = steps[0].volumes[0]
    return Case(name, steps, first.exists() and "<!-- case='" in _head(first))


def home_of(path) -> Path:
    """開いた結果のある場所 (画像の保存先)。ケースなら、時刻やprocessor*の中ではなくケースのフォルダ。"""
    path = Path(path).resolve()
    root = find_case(path) if path.suffix not in EXTENSIONS else None
    return root or (path if path.is_dir() else path.parent)


def image_path(folder: Path, case: str, title: str, now: datetime) -> Path:
    """既にあるファイルと重ならない画像の名前。"""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", f"{case}_{title}_{now:%Y%m%d_%H%M%S}")
    path, n = folder / f"{name}.png", 2
    while path.exists():
        path, n = folder / f"{name}_{n}.png", n + 1
    return path


def _same(a: Path, b: Path) -> bool:
    return a.resolve() == b


def _main_file(folder: Path) -> Path:
    for d in (folder, folder / "VTK"):
        for pattern in ("*.vtm.series", "*.vtu.series", "*.vtk.series", "*.vtm", "*.vtu", "*.vtk"):
            found = sorted(p for p in d.glob(pattern) if p.stem != "boundary")
            if found:
                return found[0]
    raise LoadError(f"フォルダの中に、OpenFOAMの結果もVTKファイルも見つかりません。\n{folder}", "case.no_results")


def _read_series(path: Path):
    try:
        files = json.loads(path.read_text(encoding="utf-8"))["files"]
        entries = [(float(f["time"]), _listed(path.parent, f["name"])) for f in files]
    except (ValueError, KeyError, TypeError) as e:
        raise LoadError(f"時系列ファイルを読めません。\n{path}\n{e}") from e
    return sorted((e for e in entries if e[1].exists()), key=lambda e: e[0])


def _siblings(path: Path):
    """同じケースの他の時刻 (name_123.vtm など) を集める。"""
    m = re.match(r"^(.*?)(\d+)$", path.stem)
    base = m[1].rstrip("_") if m else path.stem
    series = path.with_name(f"{base}{path.suffix}.series")
    if series.exists():
        entries = _read_series(series)
        if any(p.name == path.name for _, p in entries):
            return entries, base
    if not m:
        return [(_time_of(path) or 0.0, path)], base
    pattern = re.compile(re.escape(m[1]) + r"(\d+)" + re.escape(path.suffix) + "$")
    entries = []
    for p in path.parent.iterdir():
        if hit := pattern.match(p.name):
            t = _time_of(p)
            entries.append((float(hit[1]) if t is None else t, p))
    return sorted(entries, key=lambda e: (e[0], e[1].name)), base or path.stem


def _head(path: Path) -> str:
    with open(path, "rb") as f:
        return f.read(600).decode("ascii", "ignore")


def _time_of(path: Path):
    """foamToVTK がヘッダーに書く時刻。なければ None。"""
    m = re.search(r"\btime='([^']+)'", _head(path))
    try:
        return float(m[1]) if m else None
    except ValueError:
        return None


# WSLは、Windowsのファイル名に使えない文字を U+F000 台の文字に置き換えて保存する
WSL_NAMES = {ord(c): chr(0xF000 + ord(c)) for c in ':*?"<>|'}


def _listed(folder: Path, name: str) -> Path:
    """結果ファイルに書かれた相対パスの実体。面の名前に「:」などが入る場合にも探し当てる。"""
    path = folder / name
    if not path.exists() and (stored := folder / name.translate(WSL_NAMES)).exists():
        return stored
    return path


def _plain(name: str) -> str:
    return name.translate({ord(v): chr(k) for k, v in WSL_NAMES.items()})


def _parse_vtm(path: Path):
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as e:
        raise LoadError(f"ファイルが壊れています。\n{path}\n{e}") from e
    volumes, patches = [], []
    for ds in root.iter("DataSet"):
        if not ds.get("file"):
            continue
        p = _listed(path.parent, ds.get("file"))
        if p.suffix == ".vtu":
            volumes.append(p)
        elif p.suffix == ".vtp":
            patches.append((ds.get("name") or p.stem, p))
    return volumes, patches


def _make_step(path: Path, time: float) -> Step:
    if path.suffix == ".vtm":
        volumes, patches = _parse_vtm(path)
        if not volumes:
            raise LoadError(f"内部の流れ場 (internal.vtu) が含まれていません。\n{path}")
        return Step(time, volumes, patches)
    patches = []
    if path.suffix == ".vtu" and (path.parent / "boundary").is_dir():
        patches = [(_plain(p.stem), p) for p in sorted((path.parent / "boundary").glob("*.vtp"))]
    elif path.suffix == ".vtk" and (m := re.search(r"_(\d+)$", path.stem)):
        # OpenFOAM.org 版: VTK/case_100.vtk と VTK/inlet/inlet_100.vtk
        for d in sorted(p for p in path.parent.iterdir() if p.is_dir()):
            f = d / f"{d.name}_{m[1]}.vtk"
            if f.exists():
                patches.append((d.name, f))
    return Step(time, [path], patches)


# ---------------------------------------------------------------- 読み込み

class Loader:
    """時刻ごとのデータを読み、メモリの許す範囲で保持する。"""

    def __init__(self, case: Case, cache_mb: float = 4000):
        self.case = case
        self.cache_mb = cache_mb
        self._cache: OrderedDict[int, Frame] = OrderedDict()

    def is_cached(self, index: int) -> bool:
        return index in self._cache

    def get(self, index: int, progress=None) -> Frame:
        if index not in self._cache:
            # 先に場所を空けてから読む (大きいデータでのメモリ不足対策)
            largest = max((f.size_mb for f in self._cache.values()), default=0)
            while self._cache and sum(f.size_mb for f in self._cache.values()) + largest > self.cache_mb:
                self._cache.popitem(last=False)
            self._cache[index] = load_step(self.case.steps[index], progress)
        self._cache.move_to_end(index)
        return self._cache[index]


def load_step(step: Step, progress=None) -> Frame:
    """progress(0～1の進み) が False を返したら読み込みを中止する。

    読み込みは裏のスレッドで行い、progress は呼び出し元のスレッドで呼び続ける。
    中止したら終わりを待たずに戻る (裏の読み込みは次の区切りで止まり、結果は捨てられる)。
    """
    if progress is None:
        return _load(step, lambda f: True)
    fraction, cancelled, result, error = 0.0, False, None, None

    def report(f):
        nonlocal fraction
        fraction = max(fraction, f)
        return not cancelled

    def work():
        nonlocal result, error
        try:
            result = _load(step, report)
        except BaseException as e:  # 呼び出し元で投げ直す
            error = e

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    while True:
        if not progress(fraction):
            cancelled = True
            raise LoadCancelled
        thread.join(.03)
        if not thread.is_alive():
            break
    if error:
        raise error
    return result


def _load(step: Step, progress) -> Frame:
    if step.foam:
        grid, surfaces = step.foam.read(step.time, progress)
        virtual = step.foam.virtual
    else:
        grid, surfaces = _load_vtk(step, progress)
        virtual = ()
    if surfaces:
        bounds = grid.GetBounds()
        parts = []
        for name, surface in surfaces:
            if not isinstance(surface, vtkPolyData) or surface.GetNumberOfCells() == 0:
                continue
            outer = name in virtual or bool(
                _on_box(vtk_to_numpy(surface.GetPoints().GetData()), bounds).any(axis=1).all())
            parts.append(Part(name, surface, not outer or bool(GROUND_NAMES.search(name)), outer))
    else:
        parts = _split_surface(grid)
    if parts and not any(p.visible for p in parts):
        for p in parts:
            p.visible = True
    size = grid.GetActualMemorySize() + sum(p.surface.GetActualMemorySize() for p in parts)
    return Frame(grid, parts, size / 1024)


def _load_vtk(step: Step, progress):
    files = step.volumes + [p for _, p in step.patches]
    sizes = {p: p.stat().st_size if p.exists() else 0 for p in files}
    total, done = max(sum(sizes.values()), 1), 0

    def read(path):
        nonlocal done
        start, size = done / total, sizes[path] / total
        data = _read(path, lambda f: progress(start + f * size))
        done += sizes[path]
        return data

    grids = [read(p) for p in step.volumes]
    if len(grids) == 1:
        grid = grids[0]
    else:
        append = vtkAppendFilter()
        for g in grids:
            append.AddInputData(g)
        append.Update()
        grid = append.GetOutput()
    if not isinstance(grid, vtkUnstructuredGrid) or grid.GetNumberOfCells() == 0:
        raise LoadError("流れ場のメッシュ (UnstructuredGrid) が入っていないファイルです。\n"
                        f"{step.volumes[0]}")
    return grid, [(name, read(path)) for name, path in step.patches]


def _read(path: Path, progress):
    if not path.exists():
        raise LoadError(f"ファイルが見つかりません。\n{path}")
    errors = []
    if path.suffix == ".vtk":
        reader = vtkDataSetReader()
        reader.ReadAllScalarsOn()
        reader.ReadAllVectorsOn()
        reader.ReadAllFieldsOn()
    else:
        reader = vtkXMLUnstructuredGridReader() if path.suffix == ".vtu" else vtkXMLPolyDataReader()
    reader.AddObserver(vtkCommand.ErrorEvent, lambda *_: errors.append(1))
    cancelled = []
    parsed = path.suffix == ".vtk"  # XML形式は、構造の解析 (経過が取れない) → 値の読み込み の2段階

    def tick(source, _event):
        if not cancelled and not progress(.25 + .75 * source.GetProgress() if parsed else 0):
            cancelled.append(1)
        if cancelled:
            source.SetAbortExecute(1)

    reader.AddObserver(vtkCommand.ProgressEvent, tick)
    reader.SetFileName(str(path))
    if path.suffix != ".vtk":
        # 節点データがある量は、同じ名前のセルデータを読まない (時間とメモリの節約)
        if not progress(0):
            raise LoadCancelled
        reader.UpdateInformation()
        if cancelled or not progress(.25):
            raise LoadCancelled
        parsed = True
        on_points = {reader.GetPointArrayName(i) for i in range(reader.GetNumberOfPointArrays())}
        for i in range(reader.GetNumberOfCellArrays()):
            name = reader.GetCellArrayName(i)
            reader.SetCellArrayStatus(name, int(name not in on_points and not HIDDEN_FIELDS.match(name)))
    reader.Update()
    data = reader.GetOutput()
    if cancelled:
        raise LoadCancelled
    if errors or data is None:
        raise LoadError(f"ファイルを読めませんでした。壊れているか、書き込み途中の可能性があります。\n{path}")
    return _to_point_data(data)


def _to_point_data(data):
    """表示は節点データに統一する。"""
    pd, cd = data.GetPointData(), data.GetCellData()
    names = [cd.GetArrayName(i) for i in range(cd.GetNumberOfArrays())]
    if any(n and not pd.HasArray(n) and not HIDDEN_FIELDS.match(n) for n in names):
        for n in names:
            if n and (pd.HasArray(n) or HIDDEN_FIELDS.match(n)):
                cd.RemoveArray(n)
        convert = vtkCellDataToPointData()
        convert.SetInputData(data)
        convert.Update()
        out = data.NewInstance()
        out.ShallowCopy(convert.GetOutput())
        for i in range(pd.GetNumberOfArrays()):
            out.GetPointData().AddArray(pd.GetAbstractArray(i))
        data = out
    data.GetCellData().Initialize()
    return data


def raw_step(step: Step, fields) -> tuple[list, dict[str, list]]:
    """評価値の計算用に、結果ファイルの値をそのまま読む。(内部の格子の一覧, {面の名前: 面の一覧})"""
    if step.foam:
        return step.foam.raw(step.time, fields)
    grids = [_read_raw(p, fields) for p in step.volumes]
    if not all(isinstance(g, vtkUnstructuredGrid) and g.GetNumberOfCells() for g in grids):
        raise LoadError(f"流れ場のメッシュ (UnstructuredGrid) が入っていないファイルです。\n{step.volumes[0]}")
    patches = {}
    for name, path in step.patches:
        surface = _read_raw(path, fields)
        if isinstance(surface, vtkPolyData) and surface.GetNumberOfCells():
            patches.setdefault(name, []).append(surface)
    return grids, patches


def _read_raw(path: Path, fields):
    if not path.exists():
        raise LoadError(f"ファイルが見つかりません。\n{path}", "case.not_found")
    errors = []
    if path.suffix == ".vtk":
        reader = vtkDataSetReader()
        reader.ReadAllScalarsOn()
        reader.ReadAllVectorsOn()
        reader.ReadAllFieldsOn()
    else:
        reader = vtkXMLUnstructuredGridReader() if path.suffix == ".vtu" else vtkXMLPolyDataReader()
    reader.AddObserver(vtkCommand.ErrorEvent, lambda *_: errors.append(1))
    reader.SetFileName(str(path))
    if path.suffix != ".vtk":
        reader.UpdateInformation()
        for i in range(reader.GetNumberOfCellArrays()):
            reader.SetCellArrayStatus(reader.GetCellArrayName(i), int(reader.GetCellArrayName(i) in fields))
        for i in range(reader.GetNumberOfPointArrays()):
            reader.SetPointArrayStatus(reader.GetPointArrayName(i), int(reader.GetPointArrayName(i) in fields))
    reader.Update()
    if errors or reader.GetOutput() is None:
        raise LoadError(f"ファイルを読めませんでした。壊れているか、書き込み途中の可能性があります。\n{path}")
    return reader.GetOutput()


def names_in(step: Step) -> list[str] | None:
    """メッシュを読まずに分かる、量の名前。旧形式の .vtk では分からないので None。"""
    if step.foam:
        return step.foam.fields_at(step.time)
    path = step.volumes[0]
    if path.suffix != ".vtu" or not path.exists():
        return None
    errors = []
    reader = vtkXMLUnstructuredGridReader()
    reader.AddObserver(vtkCommand.ErrorEvent, lambda *_: errors.append(1))
    reader.SetFileName(str(path))
    reader.UpdateInformation()
    if errors:
        raise LoadError(f"ファイルを読めませんでした。壊れているか、書き込み途中の可能性があります。\n{path}")
    names = {reader.GetPointArrayName(i) for i in range(reader.GetNumberOfPointArrays())} \
        | {reader.GetCellArrayName(i) for i in range(reader.GetNumberOfCellArrays())}
    return sorted(n for n in names if n and not HIDDEN_FIELDS.match(n))


def inside(limits, position: float) -> float:
    """断面の位置を計算領域の中に収める。外枠と重なると断面が欠けるため、わずかに内側にする。"""
    lo, hi = limits
    margin = 1e-4 * (hi - lo)
    return float(np.clip(position, lo + margin, hi - margin))


def _on_box(points: np.ndarray, bounds) -> np.ndarray:
    """各点が計算領域の外枠6面 (-X,+X,-Y,+Y,-Z,+Z) に載っているか。"""
    b = np.asarray(bounds)
    # snappyHexMesh は外枠の節点もわずかに動かすので、厳密な一致は求めない
    tol = 1e-4 * max(b[1::2] - b[::2])
    return np.stack([np.abs(points[:, i // 2] - b[i]) <= tol for i in range(6)], axis=1)


def outer_surface(grid) -> vtkPolyData:
    """メッシュの外表面。各面の属するセル番号を OWNER に持つ。"""
    geo = vtkGeometryFilter()
    geo.SetInputData(grid)
    geo.PassThroughCellIdsOn()
    geo.SetOriginalCellIdsName(OWNER)
    geo.Update()
    return geo.GetOutput()


def _split_surface(grid) -> list[Part]:
    """形状ファイルがないとき、外表面を「外枠」と「物体・壁面」に分ける。"""
    surface = outer_surface(grid)
    if surface.GetNumberOfPolys() == 0:
        return []
    offsets, conn, xyz = faces(surface)
    on = _on_box(xyz, grid.GetBounds())
    on_side = np.logical_and.reduceat(on[conn], offsets[:-1], axis=0)
    # 円管の壁などが外枠に接している細い帯は、外枠とみなさない
    areas = face_areas(surface)
    box = np.reshape(grid.GetBounds(), (3, 2))
    size = box[:, 1] - box[:, 0]
    for i in range(6):
        if areas[on_side[:, i]].sum() < 0.15 * np.prod(np.delete(size, i // 2)):
            on_side[:, i] = False
    is_frame = on_side.any(axis=1)
    owner = vtk_to_numpy(surface.GetCellData().GetArray(OWNER))
    parts = []
    for name, mask, outer in (("物体・壁面", ~is_frame, False), ("外枠", is_frame, True)):
        if mask.any():
            parts.append(Part(name, _pick_faces(surface, offsets, conn, owner, mask), not outer, outer))
    return parts


def faces(surface):
    polys = surface.GetPolys()
    offsets = vtk_to_numpy(polys.GetOffsetsArray()).astype(np.int64)
    conn = vtk_to_numpy(polys.GetConnectivityArray()).astype(np.int64)
    return offsets, conn, vtk_to_numpy(surface.GetPoints().GetData()).astype(np.float64)


def face_centers(surface) -> np.ndarray:
    offsets, conn, xyz = faces(surface)
    return np.add.reduceat(xyz[conn], offsets[:-1], axis=0) / np.diff(offsets)[:, None]


def face_areas(surface) -> np.ndarray:
    offsets, conn, xyz = faces(surface)
    following = np.arange(len(conn)) + 1
    following[offsets[1:] - 1] = offsets[:-1]
    origin = np.repeat(xyz[conn[offsets[:-1]]], np.diff(offsets), axis=0)
    cross = np.cross(xyz[conn] - origin, xyz[conn[following]] - origin)
    return np.linalg.norm(np.add.reduceat(cross, offsets[:-1], axis=0), axis=1) / 2


def _pick_faces(surface, offsets, conn, owner, mask) -> vtkPolyData:
    sizes = np.diff(offsets)
    new_offsets = np.concatenate([[0], np.cumsum(sizes[mask])])
    cells = vtkCellArray()
    cells.SetData(numpy_to_vtkIdTypeArray(new_offsets.astype(np.int64), deep=True),
                  numpy_to_vtkIdTypeArray(conn[np.repeat(mask, sizes)], deep=True))
    out = vtkPolyData()
    out.SetPoints(surface.GetPoints())
    out.SetPolys(cells)
    out.GetPointData().ShallowCopy(surface.GetPointData())
    ids = numpy_to_vtk(owner[mask], deep=True)
    ids.SetName(OWNER)
    out.GetCellData().AddArray(ids)
    clean = vtkCleanPolyData()  # 使っていない節点を捨てる
    clean.PointMergingOff()
    clean.ConvertPolysToLinesOff()
    clean.ConvertLinesToPointsOff()
    clean.SetInputData(out)
    clean.Update()
    return clean.GetOutput()


def fields_of(frame: Frame) -> list[tuple[str, int]]:
    """表示できる量の (名前, 成分数)。圧力と流速を先頭に置く。"""
    pd = frame.grid.GetPointData()
    found = []
    for i in range(pd.GetNumberOfArrays()):
        a = pd.GetArray(i)
        if a and a.GetName() and not HIDDEN_FIELDS.match(a.GetName()) \
                and a.GetNumberOfComponents() in (1, 3):
            found.append((a.GetName(), a.GetNumberOfComponents()))
    first = {"U": 0, "p": 1, "p_rgh": 2, "T": 3}
    return sorted(found, key=lambda f: (first.get(f[0], 9), f[0].lower()))


def array(dataset, name: str) -> np.ndarray:
    return np.asarray(dsa.WrapDataObject(dataset).PointData[name])
