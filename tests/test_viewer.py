"""自動テスト: python -m unittest discover tests"""
import gzip
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import numpy as np
from vtkmodules.vtkCommonCore import vtkFloatArray
from vtkmodules.vtkFiltersCore import vtkCutter
from vtkmodules.vtkFiltersSources import vtkPlaneSource, vtkSphereSource
from vtkmodules.vtkIOXML import vtkXMLPolyDataWriter
from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
from vtkmodules.vtkRenderingCore import vtkRenderWindow, vtkWindowToImageFilter

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from hitomede import data  # noqa: E402
from hitomede import theme  # noqa: E402
from hitomede.foam import unit_of  # noqa: E402
from hitomede.scene import ABOVE, NEAR_WALL, PALETTES, Scene, View, fill_lut, make_lut  # noqa: E402
from sample import make_grid, make_pipe, write, write_foam  # noqa: E402


def frame_of(grid, folder):
    write(grid, Path(folder) / "a.vtu")
    return data.load_step(data.discover(Path(folder) / "a.vtu").steps[0])


def scene_of(frame, **settings):
    s = Scene()
    w = vtkRenderWindow()
    w.SetOffScreenRendering(1)
    w.SetSize(300, 200)
    w.AddRenderer(s.renderer)
    s.window = w
    s.set_frame(frame)
    s.view.field = "U"
    for k, v in settings.items():
        assert hasattr(s.view, k)
        setattr(s.view, k, v)
    s.look("iso")
    s.update_all()
    return s


class Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="結果★")  # 日本語パス
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def foam_case(self):
        """foamToVTK と同じ構成。通し番号(10,9)と時刻(0.5,1)の順番が逆の例。"""
        files = []
        for index, time in ((10, 0.5), (9, 1.0)):
            d = self.dir / "VTK" / f"case_{index}"
            (d / "boundary").mkdir(parents=True)
            write(make_grid(4), d / "internal.vtu")
            ball = vtkSphereSource()
            ball.SetCenter(1.25, 1, .25)
            w = vtkXMLPolyDataWriter()
            w.SetInputConnection(ball.GetOutputPort())
            w.SetFileName(str(d / "boundary" / "ball.vtp"))
            w.Write()
            name = f"case_{index}.vtm"
            (self.dir / "VTK" / name).write_text(
                f"<?xml version='1.0'?>\n<!-- time='{time}' -->\n<VTKFile type='vtkMultiBlockDataSet'>"
                f"<vtkMultiBlockDataSet><DataSet name='internal' file='case_{index}/internal.vtu'/>"
                f"<Block name='boundary'><DataSet name='ball' file='case_{index}/boundary/ball.vtp'/></Block>"
                "</vtkMultiBlockDataSet></VTKFile>", encoding="utf-8")
            files.append({"name": name, "time": time})
        return files

    def test_any_entry_point_opens_same_case(self):
        files = self.foam_case()
        vtk = self.dir / "VTK"
        starts = [self.dir, vtk, vtk / "case_9.vtm", vtk / "case_10" / "internal.vtu"]
        for with_series in (False, True):
            if with_series:
                (vtk / "case.vtm.series").write_text(json.dumps({"files": files}))
                starts.append(vtk / "case.vtm.series")
            for start in starts:
                with self.subTest(start=start.name, series=with_series):
                    case = data.discover(start)
                    self.assertEqual([s.time for s in case.steps], [0.5, 1.0])
                    self.assertEqual(case.steps[1].volumes[0].parent.name, "case_9")
                    self.assertEqual(case.steps[0].patches[0][0], "ball")

    def test_patch_name_with_colon_saved_by_wsl(self):
        files = self.foam_case()
        for f in files:
            vtm = self.dir / "VTK" / f["name"]
            vtm.write_text(vtm.read_text("utf-8").replace("ball", "bike_a:001%1"), "utf-8")
            boundary = vtm.with_suffix("") / "boundary"
            (boundary / "ball.vtp").rename(boundary / "bike_a\uf03a001%1.vtp")
        frame = data.load_step(data.discover(self.dir / "VTK").steps[-1])
        self.assertEqual([p.name for p in frame.parts], ["bike_a:001%1"])

    def test_numbered_vtu(self):
        for i in (1, 2, 10):
            write(make_grid(2), self.dir / f"r_{i}.vtu")
        write(make_grid(2), self.dir / "other_3.vtu")
        self.assertEqual([s.time for s in data.discover(self.dir / "r_2.vtu").steps], [1, 2, 10])

    def test_bad_files_give_message(self):
        (self.dir / "x.vtu").write_text("<VTKFile type='UnstructuredGrid'><Unstr")
        with self.assertRaises(data.LoadError):
            data.load_step(data.discover(self.dir / "x.vtu").steps[0])
        for path in (self.dir / "none.vtu", self.dir / "VTK"):
            with self.assertRaises(data.LoadError):
                data.discover(path)

    def test_cancel_loading(self):
        write(make_grid(24), self.dir / "a.vtu")
        step = data.discover(self.dir / "a.vtu").steps[0]
        seen = []
        data.load_step(step, lambda f: seen.append(f) or True)
        self.assertTrue(seen and all(0 <= f <= 1 for f in seen))
        with self.assertRaises(data.LoadCancelled):
            data.load_step(step, lambda f: False)

    def test_cell_data_only(self):
        grid = make_grid(6)
        cells = vtkFloatArray()
        cells.SetName("T")
        for i in range(grid.GetNumberOfCells()):
            cells.InsertNextValue(300)
        grid.GetCellData().AddArray(cells)
        frame = frame_of(grid, self.dir)
        self.assertEqual([f[0] for f in data.fields_of(frame)], ["U", "p", "T"])
        self.assertTrue(np.allclose(data.array(frame.grid, "T"), 300))

    def test_surface_split(self):
        frame = frame_of(make_grid(16), self.dir)
        parts = {p.name: p for p in frame.parts}
        self.assertTrue(parts["物体・壁面"].visible)
        self.assertFalse(parts["外枠"].visible)
        np.testing.assert_allclose(parts["物体・壁面"].surface.GetBounds(), [1, 1.5, .75, 1.25, 0, .5], atol=1e-6)
        # 箱の5面 (底面は開口)
        self.assertAlmostEqual(data.face_areas(parts["物体・壁面"].surface).sum(), 5 * .25, places=5)

    def test_pipe_wall_has_no_gap(self):
        frame = frame_of(make_pipe(16), self.dir)
        wall = next(p for p in frame.parts if not p.outer)
        area = data.face_areas(wall.surface).sum()
        self.assertAlmostEqual(area / (2 * np.pi * 4), 1, delta=.02)
        self.assertTrue(scene_of(frame).is_enclosed())


class OpenFoam(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="計算★")
        self.dir = Path(self.tmp.name) / "箱"
        self.addCleanup(self.tmp.cleanup)

    def split_case(self, times=(1, 2)):
        for d in ("system", "constant"):
            (self.dir / d).mkdir(parents=True, exist_ok=True)
        (self.dir / "system" / "controlDict").write_text("")
        write_foam(self.dir / "processor0", times, (2, 3, 3), 0, (None, "procBoundary0to1"))
        write_foam(self.dir / "processor1", times, (2, 3, 3), 2, ("procBoundary1to0", None))

    @staticmethod
    def values(frame):
        """節点の座標 → 値"""
        xyz = [tuple(np.round(frame.grid.GetPoint(i), 4)) for i in range(frame.grid.GetNumberOfPoints())]
        u, p = data.array(frame.grid, "U"), data.array(frame.grid, "p")
        return {k: (*u[i], p[i]) for i, k in enumerate(xyz)}

    def test_any_entry_point_and_values(self):
        write_foam(self.dir, (0, 0.5, 10))
        (self.dir / "0.orig").mkdir()
        (self.dir / "case.foam").write_text("")
        before = sorted(p for p in self.dir.rglob("*"))
        for start in (".", "case.foam", "10", "10/U", "constant", "constant/polyMesh/points"):
            with self.subTest(start=start):
                case = data.discover(self.dir / start)
                self.assertEqual((case.name, [s.time for s in case.steps]), ("箱", [0, .5, 10]))
        self.assertEqual(case.units, {"U": "m/s", "p": "m²/s²"})
        frame = data.Loader(case).get(2, lambda f: True)
        self.assertEqual({p.name for p in frame.parts}, {"inlet", "outlet", "wall"})
        at = self.values(frame)
        np.testing.assert_allclose(at[2, 1, 1], (10, 0, 2, 20), rtol=1e-6)  # 内部
        np.testing.assert_allclose(at[2, 0, 1], (0, 0, 0, 20), atol=1e-6)  # 壁では流速0
        self.assertEqual(before, sorted(p for p in self.dir.rglob("*")))  # ケースに書き込まない

    def test_images_go_beside_the_opened_result(self):
        self.split_case()
        write_foam(self.dir, (2,))
        vtk = self.dir / "VTK"
        vtk.mkdir()
        write(make_grid(2), vtk / "a.vtu")
        root = self.dir.resolve()
        for start in (".", "2", "2/U", "processor0", "processor0/2", "system/controlDict"):
            self.assertEqual(data.home_of(self.dir / start), root, start)
        for start in ("VTK", "VTK/a.vtu"):
            self.assertEqual(data.home_of(self.dir / start), root / "VTK", start)
        now = datetime(2026, 12, 31, 9, 5, 7)
        first = data.image_path(root, "箱", "a:b/c", now)
        self.assertEqual(first.name, "箱_a_b_c_20261231_090507.png")
        first.write_bytes(b"")  # 同じ秒に撮っても上書きしない
        self.assertEqual(data.image_path(root, "箱", "a:b/c", now).name, "箱_a_b_c_20261231_090507_2.png")

    def test_split_result_equals_whole(self):
        write_foam(self.dir / "whole")
        whole = data.load_step(data.discover(self.dir / "whole").steps[-1])
        self.split_case()
        (self.dir / "processor1" / "3").mkdir()  # 書き込み途中の時刻は使わない
        case = data.discover(self.dir / "processor0")
        self.assertEqual([s.time for s in case.steps], [1, 2])
        frame = data.load_step(case.steps[-1])
        self.assertEqual(frame.grid.GetNumberOfCells(), whole.grid.GetNumberOfCells())
        a, b = self.values(frame), self.values(whole)
        self.assertEqual(set(a), set(b))
        self.assertEqual(len(a), frame.grid.GetNumberOfPoints())
        for k in a:
            np.testing.assert_allclose(a[k], b[k], atol=1e-5)
        self.assertEqual({p.name: p.surface.GetNumberOfCells() for p in frame.parts},
                         {p.name: p.surface.GetNumberOfCells() for p in whole.parts})

    def test_reconstructed_result_is_preferred(self):
        self.split_case((1, 2))
        write_foam(self.dir, (2,))
        self.assertEqual(data.discover(self.dir).steps[-1].foam.folders, [self.dir.resolve()])

    def test_compressed_and_moving_mesh(self):
        write_foam(self.dir, (1, 2), shift=.25)
        for p in [q for q in self.dir.rglob("*") if q.is_file()]:
            p.with_name(p.name + ".gz").write_bytes(gzip.compress(p.read_bytes()))
            p.unlink()
        loader = data.Loader(data.discover(self.dir))
        self.assertEqual(loader.get(1).grid.GetBounds()[2:4], (.25, 3.25))
        self.assertEqual(loader.get(0).grid.GetBounds()[2:4], (0, 3))
        self.assertEqual(data.array(loader.get(0).grid, "U")[:, 0].max(), 1)

    def test_initial_time_without_results_is_skipped(self):
        write_foam(self.dir, (0, 5))
        (self.dir / "0" / "p").unlink()
        self.assertEqual([s.time for s in data.discover(self.dir).steps], [5])

    def test_unreadable_cases_explain_why(self):
        (self.dir / "constant" / "fluid" / "polyMesh").mkdir(parents=True)
        (self.dir / "system").mkdir()
        (self.dir / "system" / "controlDict").write_text("")
        for extra, word in ((None, "複数領域"), ("processors4", "reconstructPar")):
            if extra:
                (self.dir / extra).mkdir()
            with self.assertRaisesRegex(data.LoadError, word):
                data.discover(self.dir)
        write(make_grid(2), self.dir / "a.vtu")  # 変換済みのVTKがあれば開く
        self.assertEqual(len(data.discover(self.dir).steps), 1)

    def test_broken_mesh_gives_message(self):
        write_foam(self.dir, (1,))
        (self.dir / "constant" / "polyMesh" / "faces").write_text("FoamFile{}\n5\n(4(0 1")
        with self.assertRaises(data.LoadError):
            data.load_step(data.discover(self.dir).steps[0])

    def test_units(self):
        for dims, unit in (("1 -1 -2 0 0 0 0", "Pa"), ("0 2 -2 0 0 0 0", "m²/s²"), ("0 0 0 1 0 0 0", "K"),
                           ("0 0 0 0 0 0 0", "-"), ("0 0 -1 0 0 0 0", "1/s"), ("0 2 -2 -1 0 0 0", "m²/(s²·K)")):
            self.assertEqual(unit_of(dims.split()), unit)


class Display(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as d:
            cls.frame = frame_of(make_grid(24), d)

    def test_section_matches_vtk_reference(self):
        """多面体セルを含む断面が、標準のvtkCutterと同じ面積・同じ値になる。"""
        s = scene_of(self.frame, slice=True, axis=1, position=.913)
        ref = vtkCutter()
        ref.SetCutFunction(s.plane)
        ref.SetInputData(self.frame.grid)
        ref.Update()
        a, b = data.face_areas(s.section).sum(), data.face_areas(ref.GetOutput()).sum()
        self.assertAlmostEqual(a, b, places=4)
        self.assertAlmostEqual(a, 4 * 2 - .25, places=4)
        x = data.array(s.section, "p")
        np.testing.assert_allclose(x, np.asarray(
            [s.section.GetPoint(i)[0] * 10 for i in range(len(x))]), atol=1e-3)

    def test_section_never_empty(self):
        """外枠ぴったり・セル境界ぴったりの位置でも断面が消えない。"""
        for axis in range(3):
            for f in (0, .25, .5, 1):
                lo, hi = np.reshape(self.frame.grid.GetBounds(), (3, 2))[axis]
                s = scene_of(self.frame, slice=True, axis=axis, position=lo + f * (hi - lo))
                self.assertGreater(data.face_areas(s.section).sum(), 3.4, (axis, f))

    def test_arrows_at_any_position(self):
        """単精度で割り切れない位置でも矢印が出て、向きと値が流れと一致する。"""
        for axis, position in ((1, .6137), (1, 1.0), (0, 2.7123), (2, .8881)):
            s = scene_of(self.frame, vectors=True, axis=axis, position=position)
            self.assertTrue(s.arrow_actor.GetVisibility(), (axis, position))
            arrows = s.arrow_mapper.GetInputDataObject(0, 0)
            self.assertGreater(arrows.GetNumberOfPoints(), 50)
            vec = data.array(arrows, "vec")
            x = np.array([arrows.GetPoint(i)[0] for i in range(len(vec))])
            free = vec[:, 0] > .999
            if axis == 1:
                np.testing.assert_allclose(vec[free, 2], .2 * np.cos(2 * x[free]), atol=.01)

    def test_arrows_follow_view_in_both_projections(self):
        for perspective in (False, True):
            def view(factor):
                s = scene_of(self.frame, vectors=True, axis=1, position=1.03)
                before = s._arrow_grid()[1]
                s.set_perspective(perspective)
                camera = s.renderer.GetActiveCamera()
                camera.Dolly(factor) if perspective else camera.Zoom(factor)  # 斜めから近づく、遠ざかる
                s.renderer.ResetCameraClippingRange()
                s.update_vectors()
                return s, before
            with self.subTest(perspective=perspective):
                far, _ = view(.15)  # 引いても断面の全体に出る
                b = far.arrow_mapper.GetInputDataObject(0, 0).GetBounds()
                self.assertLess(b[0], .2)
                self.assertGreater(b[1], 3.8)
                near, before = view(6)  # 寄ると細かくなる
                self.assertLess(near._arrow_grid()[1], before / 2)

    def test_no_perspective_by_default_and_switch_keeps_size(self):
        s = scene_of(self.frame)
        camera = s.renderer.GetActiveCamera()
        self.assertTrue(camera.GetParallelProjection())

        def width():
            """注視点を通る、画面に平行な長さ1の線の、画面上の長さ"""
            side = np.cross(camera.GetDirectionOfProjection(), camera.GetViewUp())
            ends = []
            for k in (-.5, .5):
                s.renderer.SetWorldPoint(*(np.array(camera.GetFocalPoint()) + k * side / np.linalg.norm(side)), 1)
                s.renderer.WorldToDisplay()
                ends.append(s.renderer.GetDisplayPoint()[0])
            return ends[1] - ends[0]
        first = width()
        for on in (True, False):
            s.set_perspective(on)
            self.assertEqual(bool(camera.GetParallelProjection()), not on)
            self.assertAlmostEqual(width() / first, 1, places=3)
        s.look("-y")
        self.assertTrue(camera.GetParallelProjection())

    def test_perspective_does_not_fade_when_looking_again(self):
        s = scene_of(self.frame, slice=True)
        s.set_perspective(True)
        angles = []
        for _ in range(3):
            s.look("+x")
            angles.append(s.renderer.GetActiveCamera().GetViewAngle())
        self.assertEqual(len(set(angles)), 1)

    def test_streamlines(self):
        for seed, extra in (("section", {}), ("point", {"seed_point": (.5, 1, 1)}), ("外枠", {})):
            s = scene_of(self.frame, streams=True, seed=seed, position=1.03, **extra)
            self.assertTrue(s.stream_actor.GetVisibility(), seed)
        s = scene_of(self.frame, streams=True, seed="point", seed_point=(.1, 1, 1.5), seed_spread=.01)
        lines = s.stream_mapper.GetInput()
        p = np.array([lines.GetPoint(i) for i in range(lines.GetNumberOfPoints())])
        # 解析解 y = y0 - 0.2 cos(2x) から外れない
        const = p[:, 1] + .2 * np.cos(2 * p[:, 0])
        self.assertLess(const.max() - const.min(), .03)
        self.assertGreater(p[:, 0].max(), 3.9)

    def test_near_wall_velocity(self):
        """壁面LIC用の流速が0でなく、流れの向きと合っている。"""
        s = scene_of(self.frame, lic=True, lic_on_surface=True)
        body = s._part_data["物体・壁面"]
        vel = data.array(body, NEAR_WALL)
        self.assertGreater(np.linalg.norm(vel, axis=1).min(), .1)
        self.assertGreater(vel[:, 0].min(), 0)
        s.window.Render()

    def test_lic_follows_flow(self):
        """断面のLICの縞が、画面上の流れの向きと一致する。"""
        for flow, expected in (((1, 0, 0), 0), ((1, 0, .5), 26.6), ((0, 0, 1), 90), ((1, 0, -.5), 153.4)):
            with tempfile.TemporaryDirectory() as d:
                frame = frame_of(make_grid(8), d)
            data.array(frame.grid, "U")[:] = flow
            s = scene_of(frame, lic=True, position=1.6)
            s.window.SetSize(400, 400)
            s.look("-y")
            for part in s.part_actors.values():
                part.VisibilityOff()
            s.legend.show(False)
            s.renderer.ResetCamera(s.section.GetBounds())
            s.renderer.GetActiveCamera().Zoom(2.5)
            s.window.Render()
            grab = vtkWindowToImageFilter()
            grab.SetInput(s.window)
            grab.Update()
            image = vtk_to_numpy(grab.GetOutput().GetPointData().GetScalars()).reshape(400, 400, -1)
            g = image[100:300, 100:300].astype(float).mean(axis=2)
            similar = np.fft.fftshift(np.fft.ifft2(np.abs(np.fft.fft2(g - g.mean())) ** 2).real)
            r = np.arange(4, 24)
            score = [similar[np.rint(100 + r * np.sin(a)).astype(int), np.rint(100 + r * np.cos(a)).astype(int)].sum()
                     for a in np.radians(np.arange(180))]
            error = abs(int(np.argmax(score)) - expected) % 180
            self.assertLess(min(error, 180 - error), 5, flow)

    def test_thin_plate_shows_value_of_visible_side(self):
        """表と裏がほぼ重なる薄い板で、見ている側の値だけが見える。"""
        def side(z, value, up):
            plane = vtkPlaneSource()
            plane.SetOrigin(1, .5, z)
            plane.SetPoint1(*((3, .5, z) if up else (1, 1.5, z)))
            plane.SetPoint2(*((1, 1.5, z) if up else (3, .5, z)))
            plane.SetResolution(9, 9)
            plane.Update()
            surface = plane.GetOutput()
            surface.GetPointData().Initialize()
            a = numpy_to_vtk(np.full(surface.GetNumberOfPoints(), value, np.float32), deep=True)
            a.SetName("p")
            surface.GetPointData().AddArray(a)
            return surface
        # 面の向きは流体の外 (= 板の中) を向く。上の面は下向き、下の面は上向き
        parts = [data.Part("上", side(1.0, 40, False), True, False), data.Part("下", side(1.0, 0, True), True, False)]
        for order in (parts, parts[::-1]):
            s = scene_of(data.Frame(self.frame.grid, order, 0), field="p", vmin=0, vmax=40)
            s.legend.show(False)
            for look, bright, perspective in (("+z", True, False), ("-z", False, False), ("+z", True, True), ("-z", False, True)):
                s.set_perspective(perspective)
                s.look(look)
                s.renderer.ResetCamera(parts[0].surface.GetBounds())
                s.window.Render()
                grab = vtkWindowToImageFilter()
                grab.SetInput(s.window)
                grab.Update()
                image = vtk_to_numpy(grab.GetOutput().GetPointData().GetScalars()).reshape(200, 300, -1)
                red = image[80:120, 120:180, 0].astype(int)  # 黄 (大) は赤が強く、紫 (小) は弱い
                self.assertTrue((red > 110).all() if bright else (red < 90).all(), (look, red.min(), red.max()))

    def test_section_place_is_shown_for_streams_and_vectors(self):
        place = lambda s: (bool(s.place_actor.GetVisibility()), bool(s.section_actor.GetVisibility()))
        for on in ({"streams": True}, {"vectors": True}):
            s = scene_of(self.frame, position=1.1, **on)
            self.assertEqual(place(s), (True, False), on)
            np.testing.assert_allclose(s.place_mapper.GetInput().GetBounds()[2:4], 1.1, atol=1e-6)
            self.assertIn("断面 Y", s.caption_text())
            # 輪郭は外周 (4x2の四角) と箱の切り欠きだけ。途中の線は出ない
            s._place_edges.Update()
            self.assertEqual(s._place_edges.GetOutput().GetNumberOfLines(), 2 * (48 + 24) + 2 * 6)
            s.view.position = .4
            s.update_plane()
            np.testing.assert_allclose(s.place_mapper.GetInput().GetBounds()[2:4], .4, atol=1e-6)
            s.view.slice = True  # 断面そのものが見えていれば要らない
            s.update_section()
            self.assertEqual(place(s), (False, True), on)
        for extra in ({}, {"streams": True, "seed": "外枠"}, {"streams": True, "velocity": ""}):
            self.assertEqual(place(scene_of(self.frame, **extra)), (False, False), extra)
        s = scene_of(self.frame, position=1.1, streams=True)
        s.view.streams = False
        s.update_streams()
        self.assertEqual(place(s), (False, False))

    def test_cut_colors_walls_even_if_still(self):
        """流速0の壁は普段は灰色、カットでは凡例の色で塗る。"""
        s = scene_of(self.frame, slice=True)
        wall = s._part_mappers["物体・壁面"][0]
        self.assertFalse(wall.GetScalarVisibility())
        s.view.cut = True
        s.update_surfaces()
        self.assertTrue(wall.GetScalarVisibility())

    def test_missing_velocity_is_safe(self):
        s = scene_of(self.frame, velocity="", field="p", slice=True, vectors=True, streams=True,
                     lic=True, lic_on_surface=True)
        self.assertFalse(s.arrow_actor.GetVisibility() or s.stream_actor.GetVisibility())


class Colors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as d:
            cls.frame = frame_of(make_grid(12), d)

    def test_text_contrast(self):
        for t in (theme.LIGHT, theme.DARK, theme.FIGURE):
            for back in (t.background, t.panel):
                for fore in (t.text, t.subtext, t.accent, t.warning, t.error):
                    self.assertGreaterEqual(theme.contrast(fore, back), 4.5, (fore, back))
            self.assertGreaterEqual(theme.contrast(t.accent, t.selected), 4.5)
            self.assertGreaterEqual(theme.contrast(t.on_accent, t.accent), 4.5)
            self.assertGreaterEqual(theme.contrast(t.border, t.panel), 3)

    def test_figure_background_is_white(self):
        s = scene_of(self.frame)
        self.assertEqual(s.renderer.GetBackground(), (1, 1, 1))
        path = Path(tempfile.mkdtemp(prefix="図★")) / "a.png"
        s.save_png(path)
        self.assertGreater(path.stat().st_size, 0)
        path.unlink()
        path.parent.rmdir()
        with self.assertRaises(OSError):
            s.save_png(path)  # 書き込めない場所

    def test_magnitude_brightens_in_order(self):
        table = fill_lut(make_lut(), 0, 20, False)
        self.assertTrue((np.diff(table @ [.2126, .7152, .0722]) > 0).all())

    def test_zero_is_neutral_even_if_range_is_lopsided(self):
        lut = make_lut()
        fill_lut(lut, -2, 10, True)
        rgb = [0, 0, 0]
        lut.GetColor(0, rgb)
        self.assertLess(max(rgb) - min(rgb), .05)

    def test_legend_ticks_match_bar(self):
        """目盛りの高さにある帯の色が、その値の色と一致する。範囲外の色見本が出ても、窓が小さくても。"""
        for size in ((1200, 800), (420, 320)):
            for limits in ((0, 40), (10, 20)):
                s = scene_of(self.frame, slice=True)
                s.window.SetSize(*size)
                s.view.field, s.view.title, s.view.unit = "p", "圧力", "Pa"
                s.view.vmin, s.view.vmax = limits
                s.update_colors()
                s.window.Render()
                grab = vtkWindowToImageFilter()
                grab.SetInput(s.window)
                grab.ReadFrontBufferOff()
                grab.Update()
                a = vtk_to_numpy(grab.GetOutput().GetPointData().GetScalars()).reshape(size[1], size[0], 3).astype(int)
                bar = a[:, int(s.legend.left) + 14]
                for i, label in enumerate(s.legend.labels):
                    self.assertAlmostEqual(float(label.GetInput()), limits[0] + (limits[1] - limits[0]) * i / 4)
                    y = label.GetPosition()[1]
                    near = int(np.clip(round(y), s.legend.bottom + 2, s.legend.top - 3))
                    np.testing.assert_allclose(bar[near], s.table[int((near + .5 - s.legend.bottom) / (s.legend.top - s.legend.bottom) * 256)] * 255,
                                               atol=8)
                    x = int(label.GetPosition()[0])
                    rows = np.flatnonzero((a[int(y) - 14:int(y) + 15, x:x + 40].max(axis=2) < 130).any(axis=1))
                    self.assertAlmostEqual((rows.min() + rows.max()) / 2 - 14, 0, delta=3)  # 文字の中心も目盛りの高さ

    def test_every_palette(self):
        """選んだ配色が使われ、範囲外の色と紛れない。"""
        hexes = lambda c: np.array(theme.rgb(c))
        tables = {}
        for key in PALETTES:
            tables[key] = fill_lut(make_lut(), 0, 20, False, key)
            for name, color in (ABOVE, View(palette=key).below):
                self.assertGreater(np.linalg.norm(tables[key] - hexes(color), axis=1).min(), .3, (key, name))
        self.assertEqual(len({t.tobytes() for t in tables.values()}), len(PALETTES) - 1)  # autoは大小の量でviridis
        for key in ("viridis", "cividis", "gray"):
            self.assertTrue((np.diff(tables[key] @ [.2126, .7152, .0722]) > 0).all(), key)
        # 正負のある成分では、青～赤は範囲が偏っていても0が中立色
        lut = make_lut()
        fill_lut(lut, -2, 10, True, "diverging")
        color = [0, 0, 0]
        lut.GetColor(0, color)
        self.assertLess(max(color) - min(color), .05)

    def test_outline_can_be_hidden_and_stays_hidden(self):
        s = scene_of(self.frame)
        self.assertTrue(s.outline_actor.GetVisibility())
        s.view.outline = False
        s.set_frame(self.frame)  # 時刻の切り替えや、別の結果を開いたとき
        self.assertFalse(s.outline_actor.GetVisibility())

    def test_component_range_is_symmetric(self):
        s = scene_of(self.frame, component=1)
        lo, hi = s.auto_range()
        self.assertEqual(lo, -hi)
        self.assertGreater(hi, .3)

    def test_out_of_range_is_marked(self):
        s = scene_of(self.frame, slice=True, title="流速")
        s.view.vmin, s.view.vmax = s.auto_range()
        s.update_colors()
        self.assertEqual(s.is_clipped, (False, False))
        self.assertEqual(s.lut.GetTableRange(), (s.view.vmin, s.view.vmax))
        self.assertNotIn("範囲外", s.caption_text())
        s.view.vmax = .5
        s.update_colors()
        self.assertEqual(s.is_clipped, (False, True))
        self.assertIn("上限超え", s.caption_text())
        self.assertIn("単位未設定", s.legend.title.GetInput())  # 分からない単位を補わない


if __name__ == "__main__":
    unittest.main()
