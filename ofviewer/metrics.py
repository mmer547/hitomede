"""評価値の計算。表示用の節点値 (周りのセルの平均) ではなく、結果ファイルのセル値と面の値を使う。"""
from __future__ import annotations

import numpy as np
from vtkmodules.util.numpy_support import vtk_to_numpy
from vtkmodules.vtkCommonDataModel import vtkPlane
from vtkmodules.vtkFiltersCore import vtkCutter, vtkPointDataToCellData

from .data import face_areas, faces, inside

STATISTICS = {"minimum": "最小値", "maximum": "最大値", "average": "平均", "flow_rate": "体積流量"}


class EmptyRegion(Exception):
    """指定した領域に、面やセルがない。"""


def bounds_of(grids) -> np.ndarray:
    boxes = np.array([g.GetBounds() for g in grids]).reshape(-1, 3, 2)
    return np.stack([boxes[:, :, 0].min(axis=0), boxes[:, :, 1].max(axis=0)], axis=1)


class Raw:
    """1つの時刻の、平均前の値。領域分割されたケースでは、分割されたまま合計する。"""

    def __init__(self, grids, patches):
        self.grids, self.patches = grids, patches
        self.bounds = bounds_of(grids)
        self.from_points = set()  # セル値がなく、節点値で代用した量
        self._sections, self._volumes = {}, None

    def _section(self, axis: int, position: float):
        key = axis, position
        if key not in self._sections:
            plane = vtkPlane()
            plane.SetNormal(np.eye(3)[axis])
            plane.SetOrigin(np.eye(3)[axis] * inside(self.bounds[axis], position))
            found = []
            for grid in self.grids:
                cut = vtkCutter()
                cut.SetCutFunction(plane)
                cut.SetInputData(grid)
                cut.GenerateTrianglesOff()
                cut.Update()
                if cut.GetOutput().GetNumberOfPolys():
                    found.append(cut.GetOutput())
            self._sections[key] = found
        return self._sections[key]

    def pieces(self, region: dict):
        """領域を、(データの一覧, 重み (面積か体積) の一覧) にする。"""
        if "volume" in region:
            if self._volumes is None:
                self._volumes = [_volumes(g) for g in self.grids]
            return self.grids, self._volumes
        if "patch" in region:
            data = self.patches.get(region["patch"], [])
        else:
            s = region["section"]
            data = self._section("xyz".index(s["axis"]), s["position"]["value"])
        if not data:
            raise EmptyRegion
        return data, [face_areas(d) for d in data]

    def _values(self, data, name):
        """セル (面) ごとの値。"""
        a = data.GetCellData().GetArray(name)
        if a is None:
            self.from_points.add(name)
            convert = vtkPointDataToCellData()
            convert.SetInputData(data)
            convert.Update()
            a = convert.GetOutput().GetCellData().GetArray(name)
        return vtk_to_numpy(a).astype(np.float64)

    def value(self, statistic: str, field: str, component: str | None, region: dict) -> float:
        data, weights = self.pieces(region)
        values = np.concatenate([self._values(d, field) for d in data])
        weight = np.concatenate(weights)
        if statistic == "flow_rate":
            if "patch" in region:
                return float(sum((self._values(d, field) * _area_vectors(d)).sum() for d in data))
            return float((values[:, "xyz".index(region["section"]["axis"])] * weight).sum())
        if values.ndim == 2:
            values = np.linalg.norm(values, axis=1) if component == "magnitude" else values[:, "xyz".index(component)]
        if statistic == "average":
            return float((values * weight).sum() / weight.sum())
        return float(values.min() if statistic == "minimum" else values.max())

    def components(self, field: str) -> int | None:
        for data in (self.grids[0].GetCellData(), self.grids[0].GetPointData()):
            if a := data.GetArray(field):
                return a.GetNumberOfComponents()
        return None


# セルの種類ごとの面 (節点の順番は、すべて外向きか、すべて内向き)
CELL_FACES = {
    10: ((0, 1, 3), (1, 2, 3), (2, 0, 3), (0, 2, 1)),
    11: ((0, 4, 6, 2), (1, 3, 7, 5), (0, 1, 5, 4), (2, 6, 7, 3), (0, 2, 3, 1), (4, 5, 7, 6)),
    12: ((0, 4, 7, 3), (1, 2, 6, 5), (0, 1, 5, 4), (3, 7, 6, 2), (0, 3, 2, 1), (4, 5, 6, 7)),
    13: ((0, 1, 2), (3, 5, 4), (0, 3, 4, 1), (1, 4, 5, 2), (2, 5, 3, 0)),
    14: ((0, 3, 2, 1), (0, 1, 4), (1, 2, 4), (2, 3, 4), (3, 0, 4)),
}
POLYHEDRON = 42


def _volumes(grid) -> np.ndarray:
    """セルの体積。OpenFOAMと同じく、面とセルの中心で作る角錐の和とする。

    vtkCellSizeFilter は、面が平らでないセルや多面体で値がずれるので使わない。
    """
    xyz = vtk_to_numpy(grid.GetPoints().GetData()).astype(np.float64)
    cells = grid.GetCells()
    offsets = vtk_to_numpy(cells.GetOffsetsArray()).astype(np.int64)
    conn = vtk_to_numpy(cells.GetConnectivityArray()).astype(np.int64)
    types = vtk_to_numpy(grid.GetCellTypes())
    volume = np.zeros(len(types))
    for kind in np.unique(types):
        at = np.flatnonzero(types == kind)
        if kind in CELL_FACES:
            for part in np.array_split(at, len(at) // 500_000 + 1):  # メモリを使いすぎないよう分けて計算する
                owner, sizes, points = [], [], []
                for face in CELL_FACES[kind]:
                    owner.append(np.arange(len(part)))
                    sizes.append(np.full(len(part), len(face)))
                    points.append(conn[offsets[part][:, None] + np.array(face)].ravel())
                volume[part] = _pyramids(xyz, np.concatenate(owner), np.concatenate(sizes), np.concatenate(points), len(part))
        elif kind == POLYHEDRON:
            faces_of, faces_at = grid.GetPolyhedronFaces(), grid.GetPolyhedronFaceLocations()
            start = vtk_to_numpy(faces_at.GetOffsetsArray()).astype(np.int64)
            ids = vtk_to_numpy(faces_at.GetConnectivityArray()).astype(np.int64)
            face_start = vtk_to_numpy(faces_of.GetOffsetsArray()).astype(np.int64)
            face_points = vtk_to_numpy(faces_of.GetConnectivityArray()).astype(np.int64)
            for part in np.array_split(at, len(at) // 200_000 + 1):
                count = start[part + 1] - start[part]
                used = ids[_ranges(start[part], count)]
                sizes = face_start[used + 1] - face_start[used]
                volume[part] = _pyramids(xyz, np.repeat(np.arange(len(part)), count), sizes,
                                         face_points[_ranges(face_start[used], sizes)], len(part))
        else:
            raise ValueError(f"体積を計算できない種類のセルがあります (VTKの種類 {kind})")
    return volume


def _ranges(start, count) -> np.ndarray:
    """start から count 個ずつの連番を、つないだもの。"""
    skipped = np.cumsum(count) - count
    return np.repeat(start - skipped, count) + np.arange(count.sum())


def _pyramids(xyz, owner, sizes, points, cells) -> np.ndarray:
    first = np.cumsum(sizes) - sizes
    face = np.repeat(np.arange(len(sizes)), sizes)
    p = xyz[points]
    following = np.arange(len(points)) + 1
    following[first + sizes - 1] = first
    middle = np.add.reduceat(p, first, axis=0) / sizes[:, None]
    # 面を、平均の点を頂点とする三角形に分け、面積ベクトルと図心を求める
    normal = np.cross(p[following] - p, middle[face] - p) / 2
    area = np.linalg.norm(normal, axis=1)
    centroid = (p + p[following] + middle[face]) / 3
    vector = np.add.reduceat(normal, first, axis=0)
    total = np.add.reduceat(area, first)
    center = np.add.reduceat(centroid * area[:, None], first, axis=0) / np.where(total > 0, total, 1)[:, None]
    center = np.where(total[:, None] > 0, center, middle)

    def gather(values):
        return np.stack([np.bincount(owner, values[:, k], cells) for k in range(3)], axis=1)

    inside_point = gather(center) / np.bincount(owner, minlength=cells)[:, None]
    pyramid = (vector * (center - inside_point[owner])).sum(axis=1) / 3
    closed = np.linalg.norm(gather(vector), axis=1) <= 1e-3 * np.bincount(owner, total, cells)
    # 面の向きがそろっていれば符号付きで足す (へこんだセルでも正しい)。そろっていなければ大きさを足す
    return np.where(closed, np.abs(np.bincount(owner, pyramid, cells)), np.bincount(owner, np.abs(pyramid), cells))


def _area_vectors(surface) -> np.ndarray:
    """面積を長さに持つ、面の法線。OpenFOAMの境界面は流体の外向き。"""
    offsets, conn, xyz = faces(surface)
    following = np.arange(len(conn)) + 1
    following[offsets[1:] - 1] = offsets[:-1]
    origin = np.repeat(xyz[conn[offsets[:-1]]], np.diff(offsets), axis=0)
    return np.add.reduceat(np.cross(xyz[conn] - origin, xyz[conn[following]] - origin), offsets[:-1], axis=0) / 2


def describe(metric: dict, length_unit: str) -> str:
    """結果に添える、値の定義。"""
    def place(region):
        if "volume" in region:
            return "計算領域全体"
        if "patch" in region:
            return f"境界面 {region['patch']}"
        s = region["section"]
        return f"断面 {s['axis'].upper()} = {s['position']['value']:g} {length_unit or '(ファイルの座標)'}"

    statistic = metric["statistic"]
    what = metric["field"]
    if statistic != "flow_rate" and "component" in metric:
        what += " の大きさ" if metric["component"] == "magnitude" else f" の{metric['component'].upper()}成分"
    weight = {"average": "体積重み" if "volume" in metric["region"] else "面積重み"}.get(statistic, "")
    text = f"{place(metric['region'])} の {what} の{weight}{STATISTICS[statistic]}"
    if statistic == "flow_rate":
        text += " (外向きが正)" if "patch" in metric["region"] else " (軸の正の向きが正)"
    if "minus" in metric:
        text += f" から、{place(metric['minus'])} の同じ値を引いた差"
    return text
