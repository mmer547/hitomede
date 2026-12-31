"""色の凡例。

vtkScalarBarActor は目盛りが色の帯とずれる (上端の値が帯の途中に付く) ため、帯と目盛りを自前で描く。
"""
from __future__ import annotations

import numpy as np
from vtkmodules.util.numpy_support import numpy_to_vtk, numpy_to_vtkIdTypeArray
from vtkmodules.vtkCommonCore import vtkPoints
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData
from vtkmodules.vtkRenderingCore import vtkActor2D, vtkCoordinate, vtkPolyDataMapper2D, vtkTextActor

LABELS = 5
BAR = 28      # 帯の幅 (画素)
SWATCH = 18   # 範囲外の色見本の高さ


class Legend:
    def __init__(self, renderer, text_style):
        self.renderer = renderer
        self.plate, self.bar = self._shape(renderer), self._shape(renderer)
        self.plate.GetProperty().SetOpacity(0.85)
        self.title = self._text(renderer, text_style, 16)
        self.title.GetTextProperty().SetJustificationToCentered()
        self.title.GetTextProperty().SetVerticalJustificationToTop()
        self.title.GetTextProperty().SetLineSpacing(1.3)
        self.labels = [self._text(renderer, text_style, 15) for _ in range(LABELS)]
        for a in self.labels:
            a.GetTextProperty().SetVerticalJustificationToCentered()
        self.below = self.above = None  # 範囲外の色。なければ None
        self.show(False)

    @staticmethod
    def _shape(renderer):
        in_pixels = vtkCoordinate()
        in_pixels.SetCoordinateSystemToViewport()
        mapper = vtkPolyDataMapper2D()
        mapper.SetTransformCoordinate(in_pixels)
        mapper.SetInputData(vtkPolyData())
        actor = vtkActor2D()
        actor.SetMapper(mapper)
        renderer.AddViewProp(actor)
        return actor

    @staticmethod
    def _text(renderer, text_style, size):
        actor = vtkTextActor()
        actor.GetPositionCoordinate().SetCoordinateSystemToViewport()
        text_style(actor.GetTextProperty(), size)
        renderer.AddViewProp(actor)
        return actor

    def set_theme(self, text, panel):
        for a in (self.title, *self.labels):
            a.GetTextProperty().SetColor(*text)
        self.plate.GetProperty().SetColor(*panel)

    def set_scale(self, lo, hi, table, below=None, above=None):
        self.table, self.below, self.above = table, below, above
        for a, value in zip(self.labels, np.linspace(lo, hi, LABELS)):
            a.SetInput(f"{value:.4g}")

    def show(self, on):
        for a in (self.plate, self.bar, self.title, *self.labels):
            a.SetVisibility(on)

    def place(self, w, h):
        """画面の大きさ (画素) に合わせて並べる。"""
        width, height = min(150, .3 * w), min(430, .8 * h)
        x, y = w - width - 16, max(.02 * h, (h - height) / 2)
        self.title.SetPosition(x + width / 2, y + height)
        lines = (self.title.GetInput() or "").count("\n") + 1
        self.bottom = y + (SWATCH + 6 if self.below else 0)
        self.top = y + height - 22 * lines - 14 - (SWATCH + 6 if self.above else 0)
        self.left = x + 6
        edges = np.linspace(self.bottom, self.top, len(self.table) + 1)
        boxes = [(a, b, c) for a, b, c in zip(edges[:-1], edges[1:], self.table)]
        if self.below:
            boxes.append((y, y + SWATCH, self.below))
        if self.above:
            boxes.append((self.top + 6, self.top + 6 + SWATCH, self.above))
        self._fill(self.bar, [(self.left, a, self.left + BAR, b) for a, b, _ in boxes], [c for *_, c in boxes])
        self._fill(self.plate, [(x - 8, y - 12, x + width + 4, y + height + 8)])
        for a, at in zip(self.labels, np.linspace(self.bottom, self.top, LABELS)):
            a.SetPosition(self.left + BAR + 10, at)

    @staticmethod
    def _fill(actor, boxes, colors=None):
        n = len(boxes)
        xy = np.array([[(l, b, 0), (r, b, 0), (r, t, 0), (l, t, 0)] for l, b, r, t in boxes], float).reshape(-1, 3)
        points = vtkPoints()
        points.SetData(numpy_to_vtk(xy, deep=True))
        cells = vtkCellArray()
        cells.SetData(numpy_to_vtkIdTypeArray(np.arange(n + 1, dtype=np.int64) * 4, deep=True),
                      numpy_to_vtkIdTypeArray(np.arange(4 * n, dtype=np.int64), deep=True))
        data = vtkPolyData()
        data.SetPoints(points)
        data.SetPolys(cells)
        if colors is not None:
            data.GetCellData().SetScalars(numpy_to_vtk((np.array(colors) * 255).round().astype(np.uint8), deep=True))
        actor.GetMapper().SetInputData(data)
