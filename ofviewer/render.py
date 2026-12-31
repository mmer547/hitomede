"""画面を出さずに画像を作る。描き方と初期設定は、画面と同じ scene.py と defaults.py を使う。"""
from __future__ import annotations

import numpy as np
from vtkmodules.vtkRenderingAnnotation import vtkAxesActor
from vtkmodules.vtkRenderingCore import vtkRenderer, vtkRenderWindow

from . import defaults
from .colors import FIGURE, rgb
from .data import Frame
from .scene import Scene


class BadImage(Exception):
    """メッシュを読んで初めて分かる指定の誤り。path は画像の設定の中の場所。"""

    def __init__(self, code, path, message, hint):
        super().__init__(message)
        self.code, self.path, self.message, self.hint = code, path, message, hint


def resolve(image: dict, frame: Frame, components: int, length_unit: str) -> dict:
    """省略された設定を、画面で開いたときと同じ値で埋める。"""
    scene = Scene()
    scene.set_frame(frame)
    bounds, focus = scene.bounds, scene.focus_bounds()
    names = [p.name for p in frame.parts]
    out = {"component": "magnitude", "keep_side": "positive", "color_range": "auto", "palette": "auto",
           "lic_on": "section", "surface_colored": True, "outline": True, "perspective": False,
           "size": [1600, 1000], **image}
    if components == 1:
        del out["component"]
    if "section" not in image:
        axis = defaults.axis_of(bounds)
        out["section"] = {"axis": "xyz"[axis], "position": {"value": float(focus[axis].mean()),
                                                            "unit": length_unit or "file"}}
    check_position(out["section"], bounds, "/section/position/value")
    out["streams"] = {"seed": "section", "count": 80, "spread": defaults.spread_of(bounds, focus),
                      **image.get("streams", {})}
    out["vectors"] = {"density": 30, "scale": 1.0, "uniform": False, **image.get("vectors", {})}
    cut = "cut" in image["show"]
    if "parts" not in image:
        out["parts"] = [p.name for p in frame.parts if p.visible or (cut and p.outer)]
    if "surface_opacity" not in image:
        out["surface_opacity"] = 0.25 if not cut and (scene.is_enclosed() or _enclosing(out["parts"], frame, bounds)) \
            else 1.0
    if "view" not in image:
        out["view"] = f"+{'xyz'[defaults.axis_of(bounds)]}" if defaults.is_flat(bounds) else "iso"
    seed = out["streams"]["seed"]
    wanted = [(n, f"/parts/{i}") for i, n in enumerate(out["parts"])]
    if "patch" in seed and isinstance(seed, dict):
        wanted.append((seed["patch"], "/streams/seed/patch"))
    for name, path in wanted:
        if name not in names:
            raise BadImage("patch.not_found", path, f"形状「{name}」がありません。", f"使える名前: {'、'.join(names)}")
    if isinstance(seed, dict) and "point" in seed:
        point = np.array(seed["point"])
        if not ((point >= bounds[:, 0]) & (point <= bounds[:, 1])).all():
            raise BadImage("seed.out_of_range", "/streams/seed/point", "流線の出発点が計算領域の外にあります。",
                           f"範囲: {bounds.tolist()}")
    return out


def _enclosing(parts, frame: Frame, bounds) -> bool:
    """表示する形状が領域全体を囲み、中の断面や流線を隠すか。"""
    boxes = np.array([p.surface.GetBounds() for p in frame.parts if p.name in parts]).reshape(-1, 3, 2)
    if not len(boxes):
        return False
    size = boxes[:, :, 1].max(axis=0) - boxes[:, :, 0].min(axis=0)
    return bool((size > 0.9 * (bounds[:, 1] - bounds[:, 0])).all())


def check_position(section: dict, bounds, path: str):
    lo, hi = bounds["xyz".index(section["axis"])]
    if not lo <= section["position"]["value"] <= hi:
        raise BadImage("section.out_of_range", path, f"断面の位置 {section['position']['value']:g} が計算領域の外にあります。",
                       f"{section['axis'].upper()} の範囲: {lo:g} ～ {hi:g}")


def draw(image: dict, frame: Frame, path, info: dict) -> tuple[dict, list[tuple[str, str]]]:
    """resolve() 済みの設定で画像を保存し、(実際に使った値, [(警告の識別子, 説明)]) を返す。

    info: fields, units, length_unit, case, time
    """
    units, show = info["units"], image["show"]
    scene = Scene()
    window = vtkRenderWindow()
    window.SetOffScreenRendering(1)
    window.SetMultiSamples(4)
    window.SetAlphaBitPlanes(1)
    window.SetSize(*image["size"])
    window.AddRenderer(scene.renderer)
    try:
        v = scene.view
        v.outline = image["outline"]
        scene.set_frame(frame)
        for name, actor in scene.part_actors.items():
            actor.SetVisibility(name in image["parts"])
        v.velocity = defaults.velocity_of(info["fields"])
        v.velocity_unit = units.get(v.velocity, "")
        v.field = image["field"]
        is_vector = "component" in image
        v.component = ("magnitude", "x", "y", "z").index(image["component"]) - 1 if is_vector else -1
        v.title = defaults.title_of(v.field, v.component, is_vector)
        v.unit = units.get(v.field, "")
        v.length_unit, v.case, v.time = info["length_unit"], info["case"], info["time"]
        v.axis = "xyz".index(image["section"]["axis"])
        v.position = image["section"]["position"]["value"]
        v.digits = defaults.digits_of(*scene.bounds[v.axis])
        v.flip = image["keep_side"] == "negative"
        for key in show:
            setattr(v, key, True)
        v.lic_on_surface = image["lic_on"] == "surface"
        v.palette = image["palette"]
        v.surface_colored, v.surface_opacity = image["surface_colored"], image["surface_opacity"]
        streams, vectors = image["streams"], image["vectors"]
        seed = streams["seed"]
        if seed == "section":
            v.seed = "section"
        elif "patch" in seed:
            v.seed = seed["patch"]
        else:
            v.seed, v.seed_point = "point", tuple(seed["point"])
        v.seed_count, v.seed_spread = streams["count"], streams["spread"]
        v.arrow_density, v.arrow_scale, v.arrow_uniform = vectors["density"], vectors["scale"], vectors["uniform"]
        if image["color_range"] == "auto":
            v.vmin, v.vmax = scene.auto_range()
        else:
            v.vmin, v.vmax = image["color_range"]["min"], image["color_range"]["max"]

        # 矢印は見えている範囲に置くので、視点を先に決める
        camera = scene.renderer.GetActiveCamera()
        if isinstance(image["view"], str):
            scene.look(image["view"])
            scene.set_perspective(image["perspective"])
        else:
            camera.SetFocalPoint(image["view"]["focal_point"])
            camera.SetPosition(image["view"]["position"])
            camera.SetViewUp(image["view"]["view_up"])
            camera.SetParallelScale(image["view"]["parallel_scale"])
            camera.SetViewAngle(image["view"].get("view_angle", 30))
            camera.SetParallelProjection(not image["perspective"])
            scene.renderer.ResetCameraClippingRange()
        scene.update_all()
        _add_axes(window, camera)
        window.Render()
        scene.save_png(path)

        notes = []
        below, above = scene.is_clipped
        if below or above:
            notes.append(("image.values_clipped", "色の範囲の外に値があります (" + "・".join(
                ["下限未満"] * below + ["上限超え"] * above) + ")。"))
        inner = set(show) - ({"lic"} if v.lic_on_surface else set())
        if inner and not v.cut and v.surface_opacity > .9 and _enclosing(image["parts"], frame, scene.bounds):
            notes.append(("image.inside_hidden", "不透明な形状が領域を囲んでいて、中の表示が隠れている可能性があります。"))
        if ("slice" in show or "cut" in show) and not scene.section.GetNumberOfCells():
            notes.append(("image.section_empty", "断面に何も映っていません。"))
        if "streams" in show and not scene.stream_actor.GetVisibility():
            notes.append(("image.streams_empty", "流線が1本も引けませんでした。"))
        if "vectors" in show and not scene.arrow_actor.GetVisibility():
            notes.append(("image.vectors_empty", "矢印が1本も置けませんでした。"))
        used = {"color_range": {"min": float(v.vmin), "max": float(v.vmax), "unit": v.unit or "file"},
                "values_clipped": {"below": below, "above": above},
                "section_position": float(v.position),
                "camera": {"position": list(camera.GetPosition()), "focal_point": list(camera.GetFocalPoint()),
                           "view_up": list(camera.GetViewUp()), "parallel_scale": camera.GetParallelScale(),
                           "view_angle": camera.GetViewAngle(), "perspective": not camera.GetParallelProjection()}}
        return used, notes
    finally:
        window.Finalize()


def _add_axes(window, camera):
    """左下に、画面と同じ向きの座標軸を描く。"""
    axes = vtkAxesActor()
    for a in (axes.GetXAxisCaptionActor2D(), axes.GetYAxisCaptionActor2D(), axes.GetZAxisCaptionActor2D()):
        p = a.GetCaptionTextProperty()
        p.SetColor(*rgb(FIGURE.text))
        p.ItalicOff()
        p.ShadowOff()
    corner = vtkRenderer()
    corner.SetViewport(0, 0, .14, .2)
    corner.SetLayer(1)
    corner.InteractiveOff()
    corner.AddActor(axes)
    window.SetNumberOfLayers(2)
    window.AddRenderer(corner)
    mine = corner.GetActiveCamera()
    mine.ParallelProjectionOn()
    mine.SetFocalPoint(0, 0, 0)
    mine.SetPosition(-np.array(camera.GetDirectionOfProjection()))
    mine.SetViewUp(camera.GetViewUp())
    corner.ResetCamera()
