"""評価値の計算。表示用の節点値 (周りのセルの平均) ではなく、結果ファイルのセル値と面の値を使う。"""
from __future__ import annotations

import numpy as np
from vtkmodules.util.numpy_support import vtk_to_numpy
from vtkmodules.vtkCommonDataModel import vtkPlane
from vtkmodules.vtkFiltersCore import vtkCutter, vtkPointDataToCellData
from vtkmodules.vtkFiltersVerdict import vtkCellSizeFilter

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


def _volumes(grid) -> np.ndarray:
    size = vtkCellSizeFilter()
    size.SetInputData(grid)
    size.ComputeVertexCountOff()
    size.ComputeLengthOff()
    size.ComputeAreaOff()
    size.Update()
    return np.abs(vtk_to_numpy(size.GetOutput().GetCellData().GetArray("Volume")).astype(np.float64))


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
