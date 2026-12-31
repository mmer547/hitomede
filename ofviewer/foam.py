"""OpenFOAMのケースを、foamToVTK を通さずに直接読む。読むだけで、ケースには何も書き込まない。"""
from __future__ import annotations

import gzip
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
from vtkmodules.vtkCommonCore import vtkCommand
from vtkmodules.vtkCommonDataModel import vtkCompositeDataSet, vtkMultiBlockDataSet, vtkUnstructuredGrid
from vtkmodules.vtkFiltersCore import (vtkAppendFilter, vtkAppendPolyData, vtkCellDataToPointData,
                                       vtkStaticCleanPolyData, vtkStaticCleanUnstructuredGrid)
from vtkmodules.vtkIOGeometry import vtkOpenFOAMReader

NUMBER = re.compile(r"\d+(\.\d*)?([eE][-+]?\d+)?$")
# 物体の形ではなく、計算の都合で置かれる面。最初は隠しておく
VIRTUAL = re.compile(r"cyclic|empty|wedge|symmetry", re.I)
# 流れが面を横切らない境界条件。値の記録がなく、VTKは隣のセルの流速をそのまま入れる
SLIP = {"slip", "symmetry", "symmetryPlane", "basicSymmetry"}
# 値の記録がなくても、読み込まれる値が正しい境界条件
DERIVED = SLIP | {"zeroGradient", "noSlip"}
KNOWN_UNITS = {(1, -1, -2): "Pa", (1, -1, -1): "Pa·s", (1, 0, -3): "W/m²", (1, 2, -3): "W", (1, 1, -2): "N"}


class LoadError(Exception):
    """画面にそのまま表示できる読み込みエラー。code は文章が変わっても変えない識別子。"""

    def __init__(self, message, code="case.unreadable"):
        super().__init__(message)
        self.code = code


class LoadCancelled(LoadError):
    def __init__(self):
        super().__init__("読み込みを中止しました。", "cancelled")


def find_case(path: Path) -> Path | None:
    """ケースのフォルダ、またはその中のファイルや時刻フォルダから、ケースの場所を求める。"""
    def is_case(d):
        return not re.match(r"processor\d+$", d.name) and (
            (d / "system" / "controlDict").exists() or (d / "constant" / "polyMesh").is_dir()
            or (d / "processor0").is_dir())

    if path.is_dir():
        inside = path.name in ("constant", "system") or NUMBER.match(path.name) \
            or re.match(r"processor\d+$", path.name)
        folders = [path] + list(path.parents)[:2] if inside else [path]
    else:
        folders = list(path.parents)[:4]
    return next((d for d in folders if is_case(d)), None)


def _file(folder: Path, name: str) -> Path | None:
    return next((p for p in (folder / name, folder / f"{name}.gz") if p.is_file()), None)


def _text(path: Path, size: int) -> str:
    with (gzip.open if path.suffix == ".gz" else open)(path, "rb") as f:
        return f.read(size).decode("latin-1")


def _field_names(folder: Path) -> set[str]:
    return {p.name.removesuffix(".gz") for p in folder.iterdir() if p.is_file()}


def unit_of(dimensions) -> str:
    """[kg m s K mol A cd] の指数を単位の文字列にする。"""
    d = [float(x) for x in dimensions] + [0] * (7 - len(dimensions))
    if not any(d):
        return "-"
    if not any(d[3:]) and tuple(d[:3]) in KNOWN_UNITS:
        return KNOWN_UNITS[tuple(d[:3])]
    top, bottom = [], []
    for symbol, power in zip(("kg", "m", "s", "K", "mol", "A", "cd"), d):
        if power:
            n = f"{abs(power):g}"
            n = "" if n == "1" else n.translate(str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")) if n.isdigit() else f"^{n}"
            (top if power > 0 else bottom).append(symbol + n)
    below = "·".join(bottom)
    return ("·".join(top) or "1") + (f"/({below})" if len(bottom) > 1 else f"/{below}" if bottom else "")


class FoamCase:
    def __init__(self, root: Path):
        self.root = root
        own = self._times(root)
        processors = sorted((d for d in root.glob("processor*") if re.match(r"processor\d+$", d.name) and d.is_dir()),
                            key=lambda d: int(d.name[9:]))
        shared = {}
        if processors:
            each = [self._times(d) for d in processors]
            # 計算中のケースでは書き込み途中の時刻があるので、全領域にそろっている時刻だけ使う
            shared = {t: name for t, name in each[0].items() if all(t in e for e in each)}
        # 並列計算の結果が未結合 (reconstructPar 前) なら、分割されたまま読んでつなぐ
        split = bool(shared) and (not own or max(shared) > max(own))
        self.folders = processors if split else [root]
        self.times = shared if split else own
        if not self.times:
            raise LoadError(*self._why_empty())

        last = self.folders[0] / self.times[max(self.times)]
        self.units: dict[str, str] = {}
        self.fields = []
        self.components: dict[str, int] = {}
        for name in sorted(_field_names(last)):
            head = _text(_file(last, name), 4000)
            kind = re.search(r"\bclass\s+(\w+)\s*;", head)
            if not kind or kind[1] not in ("volScalarField", "volVectorField"):
                continue
            self.fields.append(name)
            self.components[name] = 3 if kind[1] == "volVectorField" else 1
            if m := re.search(r"\bdimensions\s*\[([-+\d.eE\s]*)\]", head):
                self.units[name] = unit_of(m[1].split())
        if 0.0 in self.times and len(self.times) > 1:
            # 時刻0は初期条件。結果の量がそろっているときだけ残す
            if not set(self.fields) <= _field_names(self.folders[0] / self.times[0.0]):
                del self.times[0.0]
        self.patches = self._patches()  # 面の名前と種類
        self.virtual = {name for name, kind in self.patches.items() if VIRTUAL.search(kind)}
        self._readers = None
        self._merged, self._border = {}, None

    @staticmethod
    def _times(folder: Path) -> dict[float, str]:
        if not _file(folder / "constant" / "polyMesh", "faces"):
            return {}
        return {float(d.name): d.name for d in folder.iterdir()
                if NUMBER.match(d.name) and d.is_dir() and any(p.is_file() for p in d.iterdir())}

    def _why_empty(self) -> tuple[str, str]:
        if any(re.match(r"processors\d+", d.name) for d in self.root.iterdir()):
            return ("並列計算の結果が1つにまとめた形式 (collated) で保存されているため、直接は読めません。\n"
                    f"reconstructPar を実行してから開いてください。\n{self.root}", "case.collated")
        if any(self.root.glob("constant/*/polyMesh")):
            return ("複数領域 (流体と固体など) のケースは、直接は読めません。\n"
                    f"foamToVTK で領域ごとに変換してから開いてください。\n{self.root}", "case.multi_region")
        if not _file(self.root / "constant" / "polyMesh", "faces"):
            return f"メッシュ (constant/polyMesh) がありません。\n{self.root}", "case.no_mesh"
        return f"計算結果 (時刻のフォルダ) がありません。\n{self.root}", "case.no_results"

    def _patches(self) -> dict[str, str]:
        found = {}
        for folder in self.folders:
            path = _file(folder / "constant" / "polyMesh", "boundary")
            text = re.sub(r"//[^\n]*|/\*.*?\*/", "", _text(path, 10_000_000), flags=re.S) if path else ""
            for name, kind in re.findall(r"([^\s{}()]+)\s*\{[^{}]*?\btype\s+(\w+)\s*;", text):
                if not kind.startswith("processor"):
                    found.setdefault(name, kind)
        return found

    def fields_at(self, time: float) -> list[str]:
        """その時刻に、全領域でそろっている量。"""
        names = set.intersection(*(_field_names(d / self.times[time]) for d in self.folders))
        return [f for f in self.fields if f in names]

    def files(self, time: float, fields) -> list[Path]:
        """その時刻の読み込みに使うファイル (メッシュと量)。"""
        found = []
        for d in self.folders:
            meshes = [d / "constant" / "polyMesh"]
            meshes += [d / name / "polyMesh" for t, name in sorted(self.times.items()) if t <= time]
            found += [_file(m, name) for m in meshes for name in ("points", "faces", "owner", "neighbour", "boundary")]
            found += [_file(d / self.times[time], name) for name in fields]
        return [f for f in found if f]

    def megabytes(self, time: float) -> float:
        files = [p for d in self.folders for sub in (d / "constant" / "polyMesh", d / self.times[time])
                 for p in sub.iterdir()]
        return sum(p.stat().st_size for p in files if p.is_file()) / 1e6

    # ------------------------------------------------------------ 読み込み

    def read(self, time: float, report):
        """(内部の格子, [(面の名前, 面)]) を返す。値は節点データ。"""
        # 同じ読み込み器を使い続けると、時刻を変えたときにメッシュを読み直さずに済む。
        # 中止した読み込みが裏で使っている可能性があるので、使う間は手元に取り出しておく
        readers, self._readers = self._readers or [None] * len(self.folders), None
        lock, done, total = threading.Lock(), 0, len(self.folders) * (len(self.fields) + 3)

        def tick(steps=1):
            nonlocal done
            with lock:
                done += steps
                if not report(min(done / total, 1)):
                    raise LoadCancelled

        def one(folder, reader):
            return self._read_folder(folder, reader, time, tick)

        if len(self.folders) == 1:
            results = [one(self.folders[0], readers[0])]
        else:
            with ThreadPoolExecutor(min(8, max(1, (os.cpu_count() or 2) // 2))) as pool:
                results = list(pool.map(one, self.folders, readers))
        self._readers = [r[0] for r in results]
        # どこかの領域で読めなかった量は、全体でも使わない
        common = set.intersection(*(r[3] for r in results))
        if len(results) == 1:
            return results[0][1], list(results[0][2].items())
        return self._join([r[1] for r in results], [r[2] for r in results], common)

    def _read_folder(self, folder, reader, time, tick):
        errors = []
        if reader is None:
            reader = vtkOpenFOAMReader()
            reader.SetFileName(str(folder / "case.foam"))  # 場所を示すだけで、ファイルはなくてよい
            reader.CacheMeshOn()
            reader.SetCreateCellToPoint(len(self.folders) == 1)  # 分割されている場合は、つないでから節点へ
            reader.UpdateInformation()
        tag = reader.AddObserver(vtkCommand.ErrorEvent, lambda *_: errors.append(1))
        value = _select(reader, folder, time)

        # 中止を早く効かせるため、メッシュ → 量を1つずつ、の順に分けて読む
        tick(0)
        reader.DisableAllCellArrays()
        reader.DisableAllPointArrays()
        reader.DisableAllLagrangianArrays()
        reader.UpdateTimeStep(value)
        blocks = {name: _copy(block) for name, block in _blocks(reader.GetOutput())}
        grid = blocks.pop("internalMesh", None)
        if errors or grid is None or grid.GetNumberOfCells() == 0:
            raise LoadError(f"メッシュを読めませんでした。壊れているか、書き込み途中の可能性があります。\n{folder}")
        tick(3)
        loaded = set()
        for field in self.fields:
            errors.clear()
            reader.DisableAllCellArrays()
            reader.SetCellArrayStatus(field, 1)
            reader.UpdateTimeStep(value)
            values = self._values
            arrays = {name: values(block).GetArray(field) for name, block in _blocks(reader.GetOutput())}
            if not errors and arrays.get("internalMesh"):  # 読めない書き方の量は飛ばす
                loaded.add(field)
                values(grid).AddArray(arrays.pop("internalMesh"))
                for name, a in arrays.items():
                    if a and name in blocks:
                        values(blocks[name]).AddArray(a)
            tick()
        reader.RemoveObserver(tag)
        return reader, grid, blocks, loaded

    def conditions(self, time: float, field: str) -> dict[str, tuple[str, bool]]:
        """境界面ごとの、境界条件の種類と、値の記録があるか。"""
        found = {}
        for folder in self.folders:
            path = _file(folder / self.times[time], field)
            with (gzip.open if path.suffix == ".gz" else open)(path, "rb") as f:
                data = f.read()
            start = data.rfind(b"boundaryField")
            if start < 0:
                continue
            text = data[start:].decode("latin-1")
            blocks = []
            for name in self.patches:
                raw_name = re.escape(name.encode("utf-8").decode("latin-1"))
                if hit := re.search(rf'[\s{{}}"]{raw_name}"?\s*\{{\s', text):
                    blocks.append((hit.end() - 1, name))
            blocks += [(hit.end() - 1, "") for hit in re.finditer(r"\sprocBoundary\w+\s*\{\s", text)]
            blocks.sort()
            for (at, name), (end, _) in zip(blocks, blocks[1:] + [(len(text), "")]):
                if name and (kind := re.search(r"\btype\s+([\w:<>]+)\s*;", text[at:end])):
                    found.setdefault(name, (kind[1], bool(re.search(r"\svalue\s+(non)?uniform\b", text[at:end]))))
        return found

    def raw(self, time: float, fields) -> tuple[list, dict[str, list]]:
        """評価値の計算用に、節点へ平均する前のセルと面の値を、領域ごとに分けたまま返す。"""
        grids, patches = [], {}
        conditions = {field: self.conditions(time, field) for field in fields}
        for folder in self.folders:
            errors = []
            reader = vtkOpenFOAMReader()
            reader.SetFileName(str(folder / "case.foam"))
            reader.SetCreateCellToPoint(False)
            reader.AddObserver(vtkCommand.ErrorEvent, lambda *_, e=errors: e.append(1))
            reader.UpdateInformation()
            value = _select(reader, folder, time)
            reader.DisableAllCellArrays()
            reader.DisableAllPointArrays()
            reader.DisableAllLagrangianArrays()
            for name in fields:
                reader.SetCellArrayStatus(name, 1)
            reader.UpdateTimeStep(value)
            blocks = dict(_blocks(reader.GetOutput()))
            grid = blocks.pop("internalMesh", None)
            if grid is None or grid.GetNumberOfCells() == 0:
                raise LoadError(f"メッシュを読めませんでした。壊れているか、書き込み途中の可能性があります。\n{folder}")
            if errors or not all(grid.GetCellData().HasArray(name) for name in fields):
                raise LoadError(f"量を読めませんでした: {'、'.join(fields)}\n{folder}", "field.unreadable")
            grids.append(grid)
            for field in fields:
                if self.components[field] == 3:
                    for name, (kind, has_value) in conditions[field].items():
                        if kind in SLIP and not has_value and name in blocks and blocks[name].GetNumberOfCells():
                            _remove_normal(blocks[name], field)
            for name, block in blocks.items():
                if block.GetNumberOfCells():
                    patches.setdefault(name, []).append(block)
        return grids, patches

    def _values(self, block):
        return block.GetPointData() if len(self.folders) == 1 else block.GetCellData()

    def _join(self, grids, patches, fields):
        """分割された領域をつなぐ。境目で重なる節点を1つにまとめてから、値を節点へ移す。"""
        surfaces = []
        for name in dict.fromkeys(n for p in patches for n in p):
            pieces = [p[name] for p in patches if name in p and p[name].GetNumberOfCells()]
            if pieces:
                surfaces.append((name, self._merge(name, pieces, fields)))
        grid = self._merge("", grids, fields)
        # 境界上の節点には、セルの平均ではなく境界面の値を使う (壁の流速を0にする)
        faces = [p for patch in patches for p in patch.values() if p.GetNumberOfCells()]
        if faces:
            border = self._merge(None, faces, fields)
            points = grid.GetPoints(), border.GetPoints()
            if not (self._border and all(a is b for a, b in zip(self._border[0], points))):
                _, at, source = np.intersect1d(_keys(grid), _keys(border), return_indices=True)
                self._border = points, at, source
            _, at, source = self._border
            for name in fields:
                a, b = grid.GetPointData().GetArray(name), border.GetPointData().GetArray(name)
                if a and b:
                    vtk_to_numpy(a)[at] = vtk_to_numpy(b)[source]
                    a.Modified()
        return grid, surfaces

    def _merge(self, key, pieces, fields):
        """つないだ形は覚えておき、メッシュが変わらない限り、時刻を変えても使い回す。"""
        points = [p.GetPoints() for p in pieces]
        kept = self._merged.get(key)
        if not (kept and len(kept[0]) == len(points) and all(a is b for a, b in zip(kept[0], points))):
            solid = isinstance(pieces[0], vtkUnstructuredGrid)
            append = vtkAppendFilter() if solid else vtkAppendPolyData()
            start = 0
            for piece in pieces:
                shape = _copy(piece)
                n = shape.GetNumberOfCells()
                ids = numpy_to_vtk(np.arange(start, start + n), deep=True)
                ids.SetName("ofv_cell")
                shape.GetCellData().AddArray(ids)
                append.AddInputData(shape)
                start += n
            clean = vtkStaticCleanUnstructuredGrid() if solid else vtkStaticCleanPolyData()
            clean.SetInputConnection(append.GetOutputPort())
            clean.ToleranceIsAbsoluteOn()
            clean.SetAbsoluteTolerance(0)
            clean.Update()
            shape = clean.GetOutput()
            order = vtk_to_numpy(shape.GetCellData().GetArray("ofv_cell")).copy()
            kept = self._merged[key] = points, _copy(shape), order
        _, shape, order = kept
        data = _copy(shape)
        for name in sorted(fields):
            values = np.concatenate([vtk_to_numpy(p.GetCellData().GetArray(name)) for p in pieces])[order]
            a = numpy_to_vtk(values, deep=True)
            a.SetName(name)
            data.GetCellData().AddArray(a)
        convert = vtkCellDataToPointData()
        convert.SetInputData(data)
        convert.Update()
        out = convert.GetOutput()
        out.GetCellData().Initialize()
        return out


def _keys(data) -> np.ndarray:
    """節点の座標を、そのまま照合できる1つの整数にしたもの。"""
    xyz = np.ascontiguousarray(vtk_to_numpy(data.GetPoints().GetData()), dtype=np.float32) + 0  # -0 を 0 にそろえる
    x, y, z = xyz.view(np.uint32).astype(np.uint64).T
    key = (x << np.uint64(32) | y) * np.uint64(0x9E3779B97F4A7C15)
    return (key ^ key >> np.uint64(31) ^ z) * np.uint64(0xBF58476D1CE4E5B9)


def _remove_normal(surface, field):
    """ベクトル量から、面に垂直な成分を除く。"""
    polys, xyz = surface.GetPolys(), vtk_to_numpy(surface.GetPoints().GetData()).astype(np.float64)
    offsets, conn = (vtk_to_numpy(a).astype(np.int64) for a in (polys.GetOffsetsArray(), polys.GetConnectivityArray()))
    following = np.arange(len(conn)) + 1
    following[offsets[1:] - 1] = offsets[:-1]
    origin = np.repeat(xyz[conn[offsets[:-1]]], np.diff(offsets), axis=0)
    normal = np.add.reduceat(np.cross(xyz[conn] - origin, xyz[conn[following]] - origin), offsets[:-1], axis=0)
    normal /= np.maximum(np.linalg.norm(normal, axis=1), 1e-300)[:, None]
    values = vtk_to_numpy(surface.GetCellData().GetArray(field)).astype(np.float64)
    out = numpy_to_vtk(values - (values * normal).sum(axis=1)[:, None] * normal, deep=True)
    out.SetName(field)
    surface.GetCellData().AddArray(out)


def _select(reader, folder, time) -> float:
    """内部の格子と物体・境界の面だけを読むようにして、指定に最も近い時刻を返す。"""
    for i in range(reader.GetNumberOfPatchArrays()):
        name = reader.GetPatchArrayName(i)
        reader.SetPatchArrayStatus(name, int(name == "internalMesh" or (
            name.startswith("patch/") and not name.startswith("patch/procBoundary"))))
    known = reader.GetTimeValues()
    times = [known.GetValue(i) for i in range(known.GetNumberOfTuples())] if known else []
    if not times:
        raise LoadError(f"計算結果の時刻を読めませんでした。\n{folder}")
    return min(times, key=lambda t: abs(t - time))


def _blocks(tree):
    for i in range(tree.GetNumberOfBlocks()):
        block, info = tree.GetBlock(i), tree.GetMetaData(i)
        if isinstance(block, vtkMultiBlockDataSet):
            yield from _blocks(block)
        elif block is not None:
            yield info.Get(vtkCompositeDataSet.NAME()), block


def _copy(block):
    out = block.NewInstance()
    out.CopyStructure(block)
    return out
