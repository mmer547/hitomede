"""3D表示。Qtには依存しない (画面なしでもテストできる)。

設計の要点: 断面は1枚だけ。スライス・カット・ベクトル・LIC・流線の出発点は
すべてこの断面を共有する。
"""
from __future__ import annotations

import math
import os
import textwrap
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import vtkmodules.vtkInteractionStyle  # noqa: F401  (描画バックエンドの登録)
import vtkmodules.vtkRenderingFreeType  # noqa: F401
import vtkmodules.vtkRenderingOpenGL2  # noqa: F401
from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
from vtkmodules.vtkCommonCore import VTK_FONT_FILE, vtkLookupTable, vtkPoints, vtkSMPTools
from vtkmodules.vtkCommonDataModel import vtkPlane, vtkPolyData, vtkStaticCellLocator
from vtkmodules.vtkFiltersCore import (vtkCellDataToPointData, vtkExtractCells, vtkFeatureEdges, vtkPlaneCutter,
                                       vtkPointDataToCellData, vtkProbeFilter)
from vtkmodules.vtkFiltersFlowPaths import vtkStreamTracer
from vtkmodules.vtkFiltersModeling import vtkOutlineFilter
from vtkmodules.vtkFiltersPoints import vtkPointInterpolator, vtkVoronoiKernel
from vtkmodules.vtkFiltersSources import vtkArrowSource, vtkPlaneSource
from vtkmodules.vtkIOImage import vtkPNGWriter
from vtkmodules.vtkRenderingAnnotation import vtkScalarBarActor
from vtkmodules.vtkRenderingCore import (vtkActor, vtkActor2D, vtkCoordinate, vtkGlyph3DMapper,
                                         vtkPolyDataMapper, vtkPolyDataMapper2D, vtkRenderer, vtkTextActor,
                                         vtkWindowToImageFilter)
from vtkmodules.vtkRenderingLICOpenGL2 import vtkSurfaceLICMapper

from .data import OWNER, Frame, array, face_areas, face_centers, outer_surface
from .theme import FIGURE, rgb

vtkSMPTools.SetBackend("STDThread")
vtkSMPTools.Initialize(min(16, os.cpu_count() or 1))

COLOR = "ofv_color"
NEAR_WALL = "ofv_near_wall_velocity"
# 薄い板は表と裏の面がほぼ重なっていて、裏側の値が表に透けてまだらになる。
# 面の向きは流体の外向きなので、こちらを向いている面 (= 固体側から見た面) をわずかに奥へずらす
SOLID_SIDE_BEHIND = ("//VTK::Depth::Impl\n"
                     "gl_FragDepth = gl_FragCoord.z + (gl_FrontFacing ? 0.003 * (1.0 - gl_FragCoord.z) : 0.0);\n")
ARROW_RGB = "ofv_arrow_rgb"
# 大小だけの量は明度が順に変わるViridis、正負のある成分は0を中立色とする発散色
VIRIDIS = ("440154", "482878", "3e4989", "31688e", "26828e", "1f9e89", "35b779", "6ece58", "b5de2b", "fde725")
DIVERGING = ("3b4cc0", "8db0fe", "dddddd", "f4987a", "b40426")
RAINBOW = ("0000ff", "00ffff", "00ff00", "ffff00", "ff0000")
TURBO = ("30123b", "4145ab", "4675ed", "39a2fc", "1bcfd4", "24eca6", "61fc6c", "a4fc3b", "d1e834", "f3c63a",
         "fe9b2d", "f36315", "d93806", "b11901", "7a0402")
CIVIDIS = ("00224e", "123570", "3b496c", "575d6d", "707173", "8a8678", "a59c74", "c3b369", "e1cc55", "fee838")
PALETTES = {  # 選択肢の名前と色。autoは、量の性質に合わせてVIRIDISとDIVERGINGを使い分ける
    "auto": ("自動 (量に合わせる)", None),
    "viridis": ("紫～緑～黄", VIRIDIS),
    "rainbow": ("虹色 (青～緑～赤)", RAINBOW),
    "turbo": ("虹色 (なめらか)", TURBO),
    "diverging": ("青～灰～赤", DIVERGING),
    "cividis": ("青～黄 (色覚に配慮)", CIVIDIS),
    "gray": ("黒～白", ("101010", "f4f4f4")),
}
# 上下限を超えた値の (名前, 色)。使っている配色に含まれない色にする
ABOVE = "ピンク", "#FF2DA0"
BELOW = "水色", "#00E5FF"
BELOW_RAINBOW = "薄紫", "#C9A0FF"
GRAY = (0.74, 0.77, 0.80)
INK = "#17202D"


@dataclass
class View:
    """画面の設定値。"""
    field: str = ""
    component: int = -1  # -1: 大きさ, 0..2: X/Y/Z成分
    vmin: float = 0.0
    vmax: float = 1.0
    velocity: str = "U"

    axis: int = 1
    position: float = 0.0
    flip: bool = False

    slice: bool = False
    cut: bool = False
    streams: bool = False
    vectors: bool = False
    lic: bool = False

    lic_on_surface: bool = False
    seed: str = "section"  # "section" / "point" / 面の名前
    seed_point: tuple | None = None
    seed_count: int = 80
    seed_spread: float = 0.5
    arrow_density: int = 30
    arrow_scale: float = 1.0
    arrow_uniform: bool = False
    surface_colored: bool = True
    surface_opacity: float = 1.0

    # 図に書き込む説明。単位は分からなければ空のままにする
    palette: str = "auto"
    outline: bool = True  # 計算領域の枠線

    title: str = ""
    unit: str = ""
    velocity_unit: str = ""
    length_unit: str = ""
    digits: int = 3  # 断面位置の小数点以下の桁数
    case: str = ""
    time: str = ""

    @property
    def diverging(self) -> bool:
        return self.component >= 0 and self.vmin < 0 < self.vmax

    @property
    def below(self) -> tuple[str, str]:
        """下限未満を示す色の (名前, 色)。"""
        return BELOW_RAINBOW if self.palette in ("rainbow", "turbo") else BELOW


def make_lut() -> vtkLookupTable:
    lut = vtkLookupTable()
    lut.SetNumberOfTableValues(256)
    lut.SetAboveRangeColor(*rgb(ABOVE[1]), 1)
    lut.SetBelowRangeColor(*rgb(BELOW[1]), 1)
    return lut


def fill_lut(lut, lo, hi, diverging, palette="auto") -> np.ndarray:
    """色を範囲に割り当て、その表 (256x3) を返す。発散色では範囲が偏っていても0が必ず中立色になる。"""
    stops = PALETTES[palette][1] or (DIVERGING if diverging else VIRIDIS)
    diverging = diverging and stops is DIVERGING
    colors = np.array([rgb("#" + h) for h in stops])
    value = np.linspace(lo, hi, 256)
    t = 0.5 + 0.5 * value / max(abs(lo), abs(hi)) if diverging else np.linspace(0, 1, 256)
    table = np.stack([np.interp(t, np.linspace(0, 1, len(stops)), colors[:, k]) for k in range(3)], axis=1)
    for i, c in enumerate(table):
        lut.SetTableValue(i, *c, 1.0)
    lut.SetTableRange(lo, hi)
    return table


def ink_on(colors: np.ndarray) -> np.ndarray:
    """下地の色ごとに、読みやすい方の色 (白か濃色) を選ぶ。"""
    linear = np.where(colors <= .04045, colors / 12.92, ((colors + .055) / 1.055) ** 2.4)
    dark = linear @ np.array([.2126, .7152, .0722]) < .19
    return np.where(dark[:, None], 1.0, np.array(rgb(INK)))


class Scene:
    def __init__(self):
        self.view = View()
        self.frame: Frame | None = None
        self.renderer = vtkRenderer()
        self.renderer.SetUseDepthPeeling(True)  # 半透明の重なりを正しく描く
        self.renderer.SetMaximumNumberOfPeels(6)
        self.renderer.GetActiveCamera().ParallelProjectionOn()  # 寸法や傾きを見誤らないよう、標準はパースなし
        self.lut = make_lut()
        self.plane = vtkPlane()       # 断面
        self.clip_plane = vtkPlane()  # カットで残す側を決める面

        self.cutter = vtkPlaneCutter()
        self.cutter.SetPlane(self.plane)
        self.section = vtkPolyData()
        self.section_mapper = self._mapper(vtkPolyDataMapper())
        self.section_lic = self._mapper(self._lic_mapper())
        # 凡例と同じ色で見せるため陰影は付けない。照明ごと切ると、LICが面の向きを得られず縞の方向が狂う
        self.section_actor = self._actor(self.section_mapper)
        self.section_actor.GetProperty().SetAmbient(1)
        self.section_actor.GetProperty().SetDiffuse(0)

        # 流線やベクトルだけを出すときに、断面の位置を示す薄い面と輪郭
        self.place_mapper = vtkPolyDataMapper()
        self.place_mapper.ScalarVisibilityOff()
        self.place_actor = self._actor(self.place_mapper, lighting=False)
        self.place_actor.GetProperty().SetOpacity(0.14)
        self._place_edges = vtkFeatureEdges()
        self._place_edges.FeatureEdgesOff()
        self._place_edges.NonManifoldEdgesOff()
        self._place_edges.ColoringOff()
        edge_mapper = vtkPolyDataMapper()
        edge_mapper.SetInputConnection(self._place_edges.GetOutputPort())
        edge_mapper.ScalarVisibilityOff()
        self.place_edge_actor = self._actor(edge_mapper, lighting=False)
        self.place_edge_actor.GetProperty().SetLineWidth(2)

        self.part_actors: dict[str, vtkActor] = {}
        self._part_mappers: dict[str, tuple] = {}
        self._near_wall_ready = False

        self.locator = vtkStaticCellLocator()
        self.tracer = vtkStreamTracer()
        self.tracer.SetCellLocator(self.locator)
        self.tracer.SetIntegratorTypeToRungeKutta45()
        self.tracer.SetIntegrationDirectionToBoth()
        self.tracer.SetComputeVorticity(False)
        self.tracer.SetMaximumNumberOfSteps(4000)
        self.stream_mapper = self._mapper(vtkPolyDataMapper())
        self.stream_actor = self._actor(self.stream_mapper)
        self.stream_actor.GetProperty().SetLineWidth(2.5)
        self.stream_actor.GetProperty().RenderLinesAsTubesOn()

        arrow = vtkArrowSource()
        arrow.SetTipResolution(12)
        arrow.SetShaftResolution(8)
        arrow.SetTipRadius(0.11)
        arrow.SetTipLength(0.3)
        arrow.SetShaftRadius(0.032)
        self.arrow_mapper = self._mapper(vtkGlyph3DMapper())
        self.arrow_mapper.SetSourceConnection(arrow.GetOutputPort())
        self.arrow_mapper.SetOrientationArray("vec")
        self.arrow_mapper.SetScaleArray("len")
        self.arrow_mapper.SetScaleModeToScaleByMagnitude()
        self.arrow_actor = self._actor(self.arrow_mapper)

        self.outline = vtkOutlineFilter()
        outline_mapper = vtkPolyDataMapper()
        outline_mapper.SetInputConnection(self.outline.GetOutputPort())
        self.outline_actor = self._actor(outline_mapper, lighting=False)
        self.outline_actor.VisibilityOff()

        self.legend = self._make_legend()
        self.caption = vtkTextActor()  # 図題。画像だけを見ても条件が分かるようにする
        self.caption.GetPositionCoordinate().SetCoordinateSystemToNormalizedViewport()
        self.caption.SetPosition(0.012, 0.98)
        self.caption.GetTextProperty().SetVerticalJustificationToTop()
        self.caption.GetTextProperty().SetLineSpacing(1.25)
        self._text_style(self.caption.GetTextProperty(), 16)
        self.renderer.AddViewProp(self.caption)
        self.table = fill_lut(self.lut, 0, 1, False)
        self.is_clipped = False, False
        self.set_theme(FIGURE)
        self.renderer.AddObserver("StartEvent", self._annotate)

    def set_theme(self, theme):
        self.renderer.SetBackground(*rgb(theme.background))
        self.outline_actor.GetProperty().SetColor(*rgb(theme.subtext))
        for a in (self.place_actor, self.place_edge_actor):
            a.GetProperty().SetColor(*rgb(theme.accent))
        for p in (self.legend.GetTitleTextProperty(), self.legend.GetLabelTextProperty(),
                  self.legend.GetAnnotationTextProperty(), self.caption.GetTextProperty()):
            p.SetColor(*rgb(theme.text))
        self.legend_plate.GetProperty().SetColor(*rgb(theme.panel))
        self.caption.GetTextProperty().SetBackgroundColor(*rgb(theme.panel))
        self.caption.GetTextProperty().SetBackgroundOpacity(0.85)

    # ------------------------------------------------------------ 部品

    def _mapper(self, m):
        m.SetLookupTable(self.lut)
        m.UseLookupTableScalarRangeOn()
        m.SetScalarModeToUsePointFieldData()
        m.SelectColorArray(COLOR)
        if not isinstance(m, vtkGlyph3DMapper):
            m.InterpolateScalarsBeforeMappingOn()
        return m

    @staticmethod
    def _lic_mapper():
        m = vtkSurfaceLICMapper()
        lic = m.GetLICInterface()
        lic.SetNumberOfSteps(40)
        lic.SetStepSize(0.4)
        lic.SetEnhanceContrast(1)  # LICの濃淡をはっきりさせる
        lic.SetColorMode(1)  # MAP: 色 x 模様。混ぜ合わせ(BLEND)だと色が濁り凡例と合わない
        lic.SetMapModeBias(0.35)
        return m

    def _actor(self, mapper, lighting=True):
        a = vtkActor()
        a.SetMapper(mapper)
        a.VisibilityOff()
        a.GetProperty().SetLighting(lighting)
        a.GetProperty().SetAmbient(0.4)
        a.GetProperty().SetDiffuse(0.65)
        self.renderer.AddActor(a)
        return a

    def _make_legend(self):
        bar = vtkScalarBarActor()
        bar.SetLookupTable(self.lut)
        bar.SetNumberOfLabels(5)
        bar.SetLabelFormat("{:.4g}")
        bar.UnconstrainedFontSizeOn()
        bar.SetBarRatio(0.22)
        bar.SetVerticalTitleSeparation(14)
        bar.SetAboveRangeAnnotation("")  # 図に重なるので、説明は図題に書く
        bar.SetBelowRangeAnnotation("")
        for prop, size in ((bar.GetTitleTextProperty(), 16), (bar.GetLabelTextProperty(), 15),
                           (bar.GetAnnotationTextProperty(), 13)):
            self._text_style(prop, size)
        bar.SetTextPad(10)
        bar.VisibilityOff()
        # 凡例の下地。標準の下地は日本語の見出しが上にはみ出すので、ひと回り大きく自前で描く
        self._plate = vtkPlaneSource()
        in_window = vtkCoordinate()
        in_window.SetCoordinateSystemToNormalizedViewport()
        mapper = vtkPolyDataMapper2D()
        mapper.SetInputConnection(self._plate.GetOutputPort())
        mapper.SetTransformCoordinate(in_window)
        self.legend_plate = vtkActor2D()
        self.legend_plate.SetMapper(mapper)
        self.legend_plate.GetProperty().SetOpacity(0.85)
        self.legend_plate.VisibilityOff()
        self.renderer.AddViewProp(self.legend_plate)
        self.renderer.AddViewProp(bar)
        return bar

    @staticmethod
    def _text_style(prop, size):
        prop.SetFontSize(size)
        prop.ItalicOff()
        prop.BoldOff()
        prop.ShadowOff()
        fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        for name in ("meiryo.ttc", "YuGothM.ttc", "msgothic.ttc"):
            if (fonts / name).exists():
                prop.SetFontFamily(VTK_FONT_FILE)
                prop.SetFontFile(str(fonts / name))
                break

    def _annotate(self, *_):
        """描画の直前に、凡例の寸法と図題を合わせる。"""
        w, h = self.renderer.GetSize()
        if not self.frame or not w or not h:
            return
        width, height = min(150 / w, .3), min(430 / h, .8)
        self.legend.SetWidth(width)
        self.legend.SetHeight(height)
        x, y = 1 - width - 16 / w, max(0.02, .5 - height / 2)
        self.legend.GetPositionCoordinate().SetValue(x, y)
        x0, x1, y0, y1 = x - 8 / w, x + width + 4 / w, y - 8 / h, y + height + 12 / h
        self._plate.SetOrigin(x0, y0, 0)
        self._plate.SetPoint1(x1, y0, 0)
        self._plate.SetPoint2(x0, y1, 0)
        self.legend_plate.SetVisibility(self.legend.GetVisibility())
        text = self.caption_text()
        if text != self.caption.GetInput():
            self.caption.SetInput(text)

    def caption_text(self) -> str:
        v = self.view
        lines = [f"{v.case}　時刻 {v.time}" if v.time else v.case]
        if self._section_shown or self._section_used:
            lines.append(f"断面 {'XYZ'[v.axis]} = {v.position:.{v.digits}f} {v.length_unit}".rstrip())
        if self.arrow_actor.GetVisibility():
            unit = f" {v.velocity_unit}" if v.velocity_unit else ""
            lines.append("矢印: 長さは一定 (向きのみ)" if v.arrow_uniform
                         else f"矢印: 長さは流速に比例 (最長 {self.arrow_top:.3g}{unit})")
        if v.lic and v.lic_on_surface:
            lines.append("表面の模様: 壁に接するセルの流速")
        below, above = self.is_clipped
        if below or above:
            lines.append("範囲外: " + "、".join([f"{v.below[0]} = 下限未満"] * below + [f"{ABOVE[0]} = 上限超え"] * above))
        return "\n".join(x for x in lines if x)

    # ------------------------------------------------------------ データ

    def set_frame(self, frame: Frame):
        same_shape = self.frame is not None and set(self.part_actors) == {p.name for p in frame.parts}
        self.frame = frame
        self.bounds = np.array(frame.grid.GetBounds()).reshape(3, 2)
        self.size = float(np.linalg.norm(self.bounds[:, 1] - self.bounds[:, 0]))
        self.cutter.SetInputData(frame.grid)
        self.outline.SetInputData(frame.grid)
        self.outline_actor.SetVisibility(self.view.outline)
        self._near_wall_ready = False
        self._stream_grid = None
        if not same_shape:
            for a in self.part_actors.values():
                self.renderer.RemoveActor(a)
            self.part_actors, self._part_mappers = {}, {}
            for p in frame.parts:
                plain, lic = self._mapper(vtkPolyDataMapper()), self._mapper(self._lic_mapper())
                self._part_mappers[p.name] = plain, lic
                actor = self._actor(plain)
                actor.GetProperty().SetColor(*GRAY)
                actor.GetShaderProperty().AddFragmentShaderReplacement("//VTK::Depth::Impl", True, SOLID_SIDE_BEHIND,
                                                                       False)
                actor.SetVisibility(p.visible)
                self.part_actors[p.name] = actor
        self._part_data = {}
        for p in frame.parts:
            data = vtkPolyData()
            data.ShallowCopy(p.surface)
            self._part_data[p.name] = data
            for m in self._part_mappers[p.name]:
                m.SetInputData(data)

    def focus_bounds(self) -> np.ndarray:
        """注目すべき範囲。外枠に載っていない形状があればその範囲、なければ全体。"""
        if not self.frame:
            return np.array([[0, 1]] * 3, float)
        boxes = [np.array(p.surface.GetBounds()).reshape(3, 2) for p in self.frame.parts if not p.outer]
        if not boxes:
            return self.bounds.copy()
        boxes = np.array(boxes)
        return np.stack([boxes[:, :, 0].min(axis=0), boxes[:, :, 1].max(axis=0)], axis=1)

    def is_enclosed(self) -> bool:
        """配管のように、壁が領域全体を囲んでいて中が見えない形か。"""
        size = self.bounds[:, 1] - self.bounds[:, 0]
        focus = self.focus_bounds()
        return any(not p.outer for p in self.frame.parts) and bool(
            (focus[:, 1] - focus[:, 0] > 0.9 * size).all())

    def _has_surface_color(self, data) -> bool:
        """形状に色を付けるか。流速が一様に0の壁は、黒く塗らず素の灰色にする (カットでは全体に色を付ける)。"""
        if not (self.view.surface_colored and data.GetPointData().HasArray(COLOR)):
            return False
        if self.view.cut or self.view.field != self.view.velocity:
            return True
        top = self.frame.grid.GetPointData().GetArray(self.view.velocity).GetRange(-1)[1]
        return data.GetPointData().GetArray(self.view.velocity).GetRange(-1)[1] > 1e-6 * top

    def field_range(self, visible_only=False) -> tuple[float, float]:
        """現在の量の最小・最大。visible_only なら画面に出しているものだけ。"""
        v = self.view
        data = []
        if visible_only:
            if self.section_actor.GetVisibility():
                data.append(self.section)
            if v.surface_colored:
                data += [self._part_data[n] for n, a in self.part_actors.items() if a.GetVisibility()]
            if self.stream_actor.GetVisibility():
                data.append(self.stream_mapper.GetInput())
        ranges = []
        for d in data or [self.frame.grid]:
            if d.GetNumberOfPoints() and d.GetPointData().HasArray(v.field):
                a = d.GetPointData().GetArray(v.field)
                ranges.append(a.GetRange(v.component if a.GetNumberOfComponents() > 1 else 0))
        if not ranges:
            return 0.0, 1.0
        return min(r[0] for r in ranges), max(r[1] for r in ranges)

    def auto_range(self, visible_only=False) -> tuple[float, float]:
        """色の範囲。正負にまたがる成分は、同じ濃さが同じ大きさを表すよう0に対して対称にする。"""
        lo, hi = self.field_range(visible_only)
        if self.view.component >= 0 and lo < 0 < hi:
            hi = max(-lo, hi)
            lo = -hi
        return lo, hi

    def clipped(self) -> tuple[bool, bool]:
        """色の範囲の (下限未満, 上限超え) の値が結果の中にあるか。"""
        lo, hi = self.field_range()
        tol = 1e-5 * (self.view.vmax - self.view.vmin)
        return bool(lo < self.view.vmin - tol), bool(hi > self.view.vmax + tol)

    def _color(self, data):
        """表示中の量を1成分の配列にして色付け用に登録する。"""
        pd = data.GetPointData()
        pd.RemoveArray(COLOR)
        if data.GetNumberOfPoints() == 0 or not pd.HasArray(self.view.field):
            return False
        a = array(data, self.view.field)
        if a.ndim == 2:
            c = self.view.component
            a = np.linalg.norm(a, axis=1) if c < 0 else a[:, c]
        out = numpy_to_vtk(np.ascontiguousarray(a, dtype=np.float32), deep=True)
        out.SetName(COLOR)
        pd.AddArray(out)
        data.Modified()
        return True

    # ------------------------------------------------------------ 更新

    def update_all(self):
        self.update_plane()
        self.update_surfaces()
        self.update_streams()
        self.update_colors()

    def update_plane(self):
        """断面位置・向き・カットの変更を反映する。"""
        v = self.view
        lo, hi = self.bounds[v.axis]
        margin = 1e-4 * (hi - lo)  # 外枠と重なると断面が欠けるため、わずかに内側にする
        v.position = float(np.clip(v.position, lo + margin, hi - margin))
        origin = self.bounds.mean(axis=1)
        origin[v.axis] = v.position
        normal = np.eye(3)[v.axis]
        self.plane.SetOrigin(origin)
        self.plane.SetNormal(normal)
        self.clip_plane.SetOrigin(origin)
        self.clip_plane.SetNormal(normal * (-1 if v.flip else 1))
        self.update_section()

    @property
    def _section_shown(self) -> bool:
        """断面そのものを色や模様で見せるか。"""
        v = self.view
        return v.slice or v.cut or (v.lic and not v.lic_on_surface)

    @property
    def _section_used(self) -> bool:
        """矢印を置く場所や流線の出発点として、断面を使っているか。"""
        v = self.view
        return bool(v.velocity) and (v.vectors or (v.streams and v.seed == "section"))

    def _update_place(self):
        on = self._section_used and not self._section_shown and self.section.GetNumberOfCells() > 0
        if on:
            self.place_mapper.SetInputData(self.section)
            self._place_edges.SetInputData(self.section)
        self.place_actor.SetVisibility(on)
        self.place_edge_actor.SetVisibility(on)

    def update_section(self):
        v = self.view
        lic_here = v.lic and not v.lic_on_surface
        shown = self._section_shown
        if shown or self._section_used:
            self.cutter.Update()
            self.section = vtkPolyData()
            self.section.ShallowCopy(self.cutter.GetOutputDataObject(0))
            self._color(self.section)
            mapper = self.section_mapper
            if lic_here and self.section.GetPointData().HasArray(v.velocity):
                mapper = self.section_lic
                mapper.SetInputArrayToProcess(0, 0, 0, 0, v.velocity)
            mapper.SetInputData(self.section)
            self.section_actor.SetMapper(mapper)
        self.section_actor.SetVisibility(shown and self.section.GetNumberOfCells() > 0)
        self._update_place()
        self.update_vectors()

    def update_surfaces(self):
        v = self.view
        lic_here = v.lic and v.lic_on_surface
        if lic_here:
            self._compute_near_wall()
        frame_faces = {p.name for p in self.frame.parts if p.outer}
        for name, actor in self.part_actors.items():
            # カットで見せる平らな外枠は、陰影を弱めて凡例と見比べやすくする
            flat = v.cut and name in frame_faces
            actor.GetProperty().SetAmbient(0.8 if flat else 0.4)
            actor.GetProperty().SetDiffuse(0.2 if flat else 0.65)
            data = self._part_data[name]
            plain, lic = self._part_mappers[name]
            use_lic = lic_here and data.GetPointData().HasArray(NEAR_WALL)
            mapper = lic if use_lic else plain
            if use_lic:
                lic.SetInputArrayToProcess(0, 0, 0, 0, NEAR_WALL)
            self._color(data)
            for m in (plain, lic):
                m.SetScalarVisibility(self._has_surface_color(data))
                m.RemoveAllClippingPlanes()
                if v.cut:
                    m.AddClippingPlane(self.clip_plane)
            actor.SetMapper(mapper)
            actor.GetProperty().SetOpacity(1.0 if use_lic else v.surface_opacity)

    def update_colors(self):
        """色の量・範囲の変更を反映する。"""
        v = self.view
        lo, hi = v.vmin, v.vmax
        if not hi > lo:
            hi = lo + max(abs(lo) * 1e-6, 1e-12)
        self.table = fill_lut(self.lut, lo, hi, v.diverging, v.palette)
        self.lut.SetBelowRangeColor(*rgb(v.below[1]), 1)
        below, above = self.clipped()
        self.is_clipped = below, above
        # 本当に範囲外があるときだけ別色にする (丸め誤差で最大値そのものが範囲外になるのを防ぐ)
        self.lut.SetUseBelowRangeColor(below)
        self.lut.SetUseAboveRangeColor(above)
        self.legend.SetDrawBelowRangeSwatch(below)
        self.legend.SetDrawAboveRangeSwatch(above)
        unit = f"[{v.unit}]" if v.unit else "[単位未設定]"
        self.legend.SetTitle("\n".join(textwrap.wrap(v.title, 15) + [unit]))
        self._color(self.section)
        for name, data in self._part_data.items():
            self._color(data)
            for m in self._part_mappers[name]:
                m.SetScalarVisibility(self._has_surface_color(data))
        for m in (self.stream_mapper, self.arrow_mapper):
            if m.GetInputDataObject(0, 0):
                self._color(m.GetInputDataObject(0, 0))
        self._style_arrows()
        self.legend.SetVisibility(bool(v.field))

    def _compute_near_wall(self):
        """壁面では流速が0なので、壁に接するセルの流速を面に写す。"""
        if self._near_wall_ready:
            return
        self._near_wall_ready = True
        name, grid = self.view.velocity, self.frame.grid
        if not grid.GetPointData().HasArray(name):
            return
        surface = outer_surface(grid)
        owner = vtk_to_numpy(surface.GetCellData().GetArray(OWNER))
        ids, inverse = np.unique(owner, return_inverse=True)
        light = grid.NewInstance()  # 流速だけを持つ軽い写し
        light.CopyStructure(grid)
        light.GetPointData().AddArray(grid.GetPointData().GetArray(name))
        extract = vtkExtractCells()
        extract.SetInputData(light)
        extract.SetCellIds(ids.astype(np.int64), len(ids))
        average = vtkPointDataToCellData()
        average.SetInputConnection(extract.GetOutputPort())
        average.Update()
        velocity = vtk_to_numpy(average.GetOutput().GetCellData().GetArray(name))[inverse]

        source = vtkPolyData()
        source.SetPoints(_points(face_centers(surface)))
        vec = numpy_to_vtk(np.ascontiguousarray(velocity, dtype=np.float32), deep=True)
        vec.SetName(NEAR_WALL)
        source.GetPointData().AddArray(vec)
        for data in self._part_data.values():
            nearest = vtkPointInterpolator()
            nearest.SetKernel(vtkVoronoiKernel())
            targets = vtkPolyData()
            targets.SetPoints(_points(face_centers(data)))
            nearest.SetInputData(targets)
            nearest.SetSourceData(source)
            nearest.Update()
            on_faces = vtkPolyData()
            on_faces.CopyStructure(data)
            on_faces.GetCellData().AddArray(nearest.GetOutput().GetPointData().GetArray(NEAR_WALL))
            to_points = vtkCellDataToPointData()
            to_points.SetInputData(on_faces)
            to_points.Update()
            data.GetPointData().AddArray(to_points.GetOutput().GetPointData().GetArray(NEAR_WALL))

    # ------------------------------------------------------------ ベクトル

    def update_vectors(self):
        v = self.view
        self.arrow_actor.VisibilityOff()
        if not v.vectors or not self.section.GetNumberOfCells() \
                or not self.section.GetPointData().HasArray(v.velocity):
            return
        points, spacing = self._arrow_grid()
        targets = vtkPolyData()
        targets.SetPoints(_points(points))
        # 断面の座標は単精度で、配置点と1e-6程度ずれて「断面の外」と判定されるため、同じ平面にそろえる
        flat = vtkPolyData()
        flat.ShallowCopy(self.section)
        xyz = vtk_to_numpy(self.section.GetPoints().GetData()).astype(np.float64)
        xyz[:, v.axis] = v.position
        flat.SetPoints(_points(xyz))
        probe = vtkProbeFilter()
        probe.SetInputData(targets)
        probe.SetSourceData(flat)
        probe.ComputeToleranceOff()
        probe.SetTolerance(1e-5 * self.size)
        probe.Update()
        found = probe.GetOutput()
        vel = array(found, v.velocity)
        speed = np.linalg.norm(vel, axis=1)
        top = float(speed.max(initial=0))
        ok = (array(found, "vtkValidPointMask") > 0) & (speed > 1e-6 * top)
        if not ok.any():
            return
        side = np.zeros(3)  # 断面に埋もれないよう、見ている側へ少し浮かせる
        camera = self.renderer.GetActiveCamera().GetPosition()
        side[v.axis] = math.copysign(0.15 * spacing, camera[v.axis] - v.position)
        arrows = vtkPolyData()
        arrows.SetPoints(_points(points[ok] + side))
        length = np.ones(ok.sum()) if v.arrow_uniform else speed[ok] / top
        for name, values in (("vec", vel[ok]), ("len", length * spacing * 1.4 * v.arrow_scale),
                             (v.field, array(found, v.field)[ok])):
            a = numpy_to_vtk(np.ascontiguousarray(values, dtype=np.float32), deep=True)
            a.SetName(name)
            arrows.GetPointData().AddArray(a)
        self._color(arrows)
        self.arrow_top = top
        self.arrow_mapper.SetInputData(arrows)
        self._style_arrows()
        self.arrow_actor.VisibilityOn()

    def _style_arrows(self):
        """断面に色が付いているときは、同じ色だと見えないので下地に応じて白か濃色にする。"""
        arrows = self.arrow_mapper.GetInputDataObject(0, 0)
        if arrows is None or not arrows.GetPointData().HasArray(COLOR):
            return
        if not self.section_actor.GetVisibility():
            self.arrow_mapper.SelectColorArray(COLOR)
            self.arrow_mapper.SetColorModeToMapScalars()
            return
        v = self.view
        t = (array(arrows, COLOR) - v.vmin) / max(v.vmax - v.vmin, 1e-30)
        base = self.table[np.clip(t * 255, 0, 255).astype(int)]
        ink = numpy_to_vtk((ink_on(base) * 255).astype(np.uint8), deep=True)
        ink.SetName(ARROW_RGB)
        arrows.GetPointData().RemoveArray(ARROW_RGB)
        arrows.GetPointData().AddArray(ink)
        arrows.Modified()
        self.arrow_mapper.SelectColorArray(ARROW_RGB)
        self.arrow_mapper.SetColorModeToDirectScalars()

    def _arrow_grid(self):
        """画面に見えている範囲に、画面上でほぼ等間隔の格子点を置く。"""
        a, b = [i for i in range(3) if i != self.view.axis]
        rect = np.array(self.section.GetBounds()).reshape(3, 2)[[a, b]]
        seen = self._visible_rect(a, b, rect)
        if seen is not None:
            clipped = np.stack([np.maximum(rect[:, 0], seen[:, 0]), np.minimum(rect[:, 1], seen[:, 1])], axis=1)
            if (clipped[:, 1] > clipped[:, 0]).all():
                rect = clipped
        spacing = max(rect[:, 1] - rect[:, 0]) / self.view.arrow_density
        spacing = 2 ** (round(math.log2(spacing) * 2) / 2)  # 視点を少し動かしても格子が揺れないように
        axes = [np.arange(math.ceil(lo / spacing - 0.5), math.floor(hi / spacing - 0.5) + 1) * spacing
                + spacing / 2 for lo, hi in rect]
        axes = [x if len(x) else np.array([r.mean()]) for x, r in zip(axes, rect)]
        u, w = np.meshgrid(*axes)
        points = np.empty((u.size, 3))
        points[:, a], points[:, b], points[:, self.view.axis] = u.ravel(), w.ravel(), self.view.position
        return points, spacing

    def _visible_rect(self, a, b, rect):
        """断面のうち画面に映っている範囲。画面上の格子点から断面へ光線を飛ばして調べる。"""
        ren, axis = self.renderer, self.view.axis
        if not ren.GetRenderWindow():
            return None
        hits = []
        for x in np.linspace(-1, 1, 9):
            for y in np.linspace(-1, 1, 9):
                ends = []
                for depth in (0.0, 1.0):
                    ren.SetViewPoint(x, y, depth)
                    ren.ViewToWorld()
                    world = np.array(ren.GetWorldPoint())
                    ends.append(world[:3] / world[3])
                near, far = ends
                step = far[axis] - near[axis]
                t = (self.view.position - near[axis]) / step if abs(step) > 1e-12 else -1
                if t >= 0:
                    hits.append((near + t * (far - near))[[a, b]])
        for u in rect[0]:  # 引いた視点では光線の間に端が入るので、画面内の角は必ず含める
            for w in rect[1]:
                corner = np.empty(3)
                corner[[a, b, axis]] = u, w, self.view.position
                ren.SetWorldPoint(*corner, 1.0)
                ren.WorldToView()
                if max(abs(ren.GetViewPoint()[0]), abs(ren.GetViewPoint()[1])) <= 1:
                    hits.append(np.array([u, w]))
        hits = np.array(hits).reshape(-1, 2)
        hits = hits[((hits >= rect[:, 0]) & (hits <= rect[:, 1])).all(axis=1)]
        if len(hits) < 4:
            return None
        lo, hi = hits.min(axis=0), hits.max(axis=0)
        margin = (hi - lo) / 6  # 光線の間隔のぶん広めに取る
        return np.stack([lo - margin, hi + margin], axis=1)

    # ------------------------------------------------------------ 流線

    def update_streams(self):
        v = self.view
        self.stream_actor.VisibilityOff()
        if self._section_used and not self._section_shown and not self.place_actor.GetVisibility():
            self.update_section()
        self._update_place()
        grid = self.frame.grid
        if not v.streams or not grid.GetPointData().HasArray(v.velocity):
            return
        seeds = self._seeds()
        if seeds is None or not len(seeds):
            return
        if self._stream_grid is not grid:
            grid.GetPointData().SetActiveVectors(v.velocity)
            self.locator.SetDataSet(grid)
            self.tracer.SetInputData(grid)
            self._stream_grid = grid
        source = vtkPolyData()
        source.SetPoints(_points(seeds))
        self.tracer.SetSourceData(source)
        self.tracer.SetMaximumPropagation(10 * self.size)
        top = grid.GetPointData().GetArray(v.velocity).GetRange(-1)[1]
        self.tracer.SetTerminalSpeed(1e-6 * top)
        self.tracer.Update()
        lines = vtkPolyData()
        lines.ShallowCopy(self.tracer.GetOutput())
        self.stream_mapper.SetScalarVisibility(self._color(lines))
        self.stream_mapper.SetInputData(lines)
        self.stream_actor.SetVisibility(lines.GetNumberOfLines() > 0)

    def _seeds(self):
        v = self.view
        rng = np.random.default_rng(1)  # 毎回同じ線になるよう固定
        if v.seed == "point":
            if v.seed_point is None:
                return None
            d = rng.normal(size=(v.seed_count, 3))
            d *= (rng.random((v.seed_count, 1)) ** (1 / 3)) / np.linalg.norm(d, axis=1, keepdims=True)
            return np.array(v.seed_point) + d * v.seed_spread * 0.1 * self.size
        part = next((p for p in self.frame.parts if p.name == v.seed), None)
        if part is not None:
            centers, areas = face_centers(part.surface), face_areas(part.surface)
            n = min(v.seed_count, len(centers))
            weight = areas / areas.sum() if areas.sum() > 0 else None
            pick = centers[rng.choice(len(centers), n, replace=weight is not None, p=weight)]
            middle = self.bounds.mean(axis=1)
            return pick + (middle - pick) * 2e-3  # 面上は計算領域の端なので、わずかに内側から
        a, b = [i for i in range(3) if i != v.axis]
        center = self.focus_bounds().mean(axis=1)
        half = (self.bounds[:, 1] - self.bounds[:, 0]) / 2 * v.seed_spread
        lo = np.maximum(center - half, self.bounds[:, 0])[[a, b]]
        hi = np.minimum(center + half, self.bounds[:, 1])[[a, b]]
        w, h = hi - lo
        nu = max(1, round(math.sqrt(v.seed_count * w / h)))
        nv = max(1, round(v.seed_count / nu))
        u, s = np.meshgrid(lo[0] + (np.arange(nu) + 0.5) / nu * w, lo[1] + (np.arange(nv) + 0.5) / nv * h)
        points = np.empty((u.size, 3))
        points[:, a], points[:, b], points[:, v.axis] = u.ravel(), s.ravel(), v.position
        return points

    # ------------------------------------------------------------ 視点・画像

    def set_perspective(self, on: bool):
        """パースの有無を、見えている大きさを変えずに切り替える。"""
        camera = self.renderer.GetActiveCamera()
        if on != bool(camera.GetParallelProjection()):
            return
        half = math.tan(math.radians(camera.GetViewAngle()) / 2)
        if on:
            focus = np.array(camera.GetFocalPoint())
            camera.SetPosition(focus - np.array(camera.GetDirectionOfProjection()) * camera.GetParallelScale() / half)
        else:
            camera.SetParallelScale(camera.GetDistance() * half)
        camera.SetParallelProjection(not on)
        self.renderer.ResetCameraClippingRange()

    def look(self, direction: str):
        """direction: 'iso' または '+x' '-x' '+y' ... (その側から見る)"""
        box = self.focus_bounds()
        center, extent = box.mean(axis=1), box[:, 1] - box[:, 0]
        if direction == "iso":
            d = np.array([-0.55, -0.70, 0.45])
        else:
            d = np.zeros(3)
            d["xyz".index(direction[1])] = 1 if direction[0] == "+" else -1
        camera = self.renderer.GetActiveCamera()
        camera.SetFocalPoint(center)
        camera.SetPosition(center + d * max(np.linalg.norm(extent), 1e-9))
        camera.SetViewUp(*((0, 1, 0) if direction[-1] == "z" else (0, 0, 1)))
        # 注目範囲より一回り広く。凡例の分の余白も含む
        pad = 0.5 * extent.max()
        fit = np.stack([np.maximum(box[:, 0] - pad, self.bounds[:, 0]),
                        np.minimum(box[:, 1] + pad, self.bounds[:, 1])], axis=1)
        self.renderer.ResetCamera(fit.ravel())
        if direction != "iso":
            camera.Zoom(1.25)
        self.renderer.ResetCameraClippingRange()

    def save_png(self, path):
        grab = vtkWindowToImageFilter()
        grab.SetInput(self.renderer.GetRenderWindow())
        grab.ReadFrontBufferOff()
        writer = vtkPNGWriter()
        writer.SetFileName(str(path))
        writer.SetInputConnection(grab.GetOutputPort())
        writer.Write()
        if writer.GetErrorCode():
            raise OSError(f"画像を保存できませんでした。\n{path}")


def _points(xyz: np.ndarray) -> vtkPoints:
    p = vtkPoints()
    p.SetData(numpy_to_vtk(np.ascontiguousarray(xyz, dtype=np.float64), deep=True))
    return p
