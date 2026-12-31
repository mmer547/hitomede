"""CLIとAPIのテスト: python -m unittest discover tests"""
import copy
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from jsonschema import Draft202012Validator, FormatChecker
from vtkmodules.util.numpy_support import vtk_to_numpy
from vtkmodules.vtkIOImage import vtkPNGReader

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(Path(__file__).resolve().parent)]
from hitomede import api  # noqa: E402
from hitomede.data import discover, outer_surface, raw_step  # noqa: E402
from hitomede.metrics import Raw, _volumes  # noqa: E402
from sample import make_grid, write, write_foam  # noqa: E402


def pixels(path):
    reader = vtkPNGReader()
    reader.SetFileName(str(path))
    reader.Update()
    w, h, _ = reader.GetOutput().GetDimensions()
    return vtk_to_numpy(reader.GetOutput().GetPointData().GetScalars()).reshape(h, w, -1).astype(int)


def codes(report, kind="errors"):
    return [(e["code"], e["path"]) for e in report[kind]]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="評価★")  # 日本語パス
        self.dir = Path(self.tmp.name).resolve()
        self.addCleanup(self.tmp.cleanup)
        write_foam(self.dir / "case")
        self.count = 0

    def request(self, operation="run", case_id="c1", **parameters):
        self.count += 1
        parameters.setdefault("case", "case")
        return {"schema_version": "1.0", "tool": "hitomede", "case_id": case_id, "run_id": f"r{self.count}",
                "operation": operation, "parameters": parameters, "output_dir": f"runs/r{self.count}"}

    def execute(self, request, **options):
        report = api.execute(copy.deepcopy(request), base=self.dir, **options)
        name = report.get("kind", "report")
        self.valid(name, report)
        if name == "report":
            self.assertFalse(report["eligible_for_ranking"])
            for a in report["artifacts"]:
                self.assertTrue((self.dir / request["output_dir"] / a["path"]).is_file(), a)
        return report

    def valid(self, name, value):
        checker = Draft202012Validator(api.schema(name), format_checker=FormatChecker())
        self.assertEqual([e.message for e in checker.iter_errors(value)], [])

    def out(self, report):
        return self.dir / "runs" / report["run_id"]


AVERAGE = {"name": "p_in", "statistic": "average", "field": "p", "region": {"patch": "inlet"}}
DROP = {**AVERAGE, "name": "dp", "minus": {"patch": "outlet"}}


def section(axis, value, unit="m"):
    return {"axis": axis, "position": {"value": value, "unit": unit}}


class Values(Base):
    """write_foam の答え: U=(時刻,0,x)、p=10x (xはセルの中心)、断面積9、壁でU=0。"""

    METRICS = [
        DROP,
        {"name": "q_in", "statistic": "flow_rate", "field": "U", "region": {"patch": "inlet"}},
        {"name": "q_out", "statistic": "flow_rate", "field": "U", "region": {"patch": "outlet"}},
        {"name": "q_mid", "statistic": "flow_rate", "field": "U", "region": {"section": section("x", 2.5)}},
        {"name": "p_mid", "statistic": "average", "field": "p", "region": {"section": section("x", 2.5)}},
        {"name": "p_vol", "statistic": "average", "field": "p", "region": {"volume": True}},
        {"name": "p_min", "statistic": "minimum", "field": "p", "region": {"volume": True}},
        {"name": "u_max", "statistic": "maximum", "field": "U", "region": {"volume": True}},
        {"name": "u_x", "statistic": "average", "field": "U", "component": "x", "region": {"volume": True}},
    ]
    EXPECTED = {"dp": (-30, "m²/s²"), "q_in": (-18, "m³/s"), "q_out": (18, "m³/s"), "q_mid": (18, "m³/s"),
                "p_mid": (25, "m²/s²"), "p_vol": (20, "m²/s²"), "p_min": (5, "m²/s²"),
                "u_max": (math.hypot(2, 3.5), "m/s"), "u_x": (2, "m/s")}

    def check(self, report):
        self.assertEqual(report["exit_code"], 0, report)
        self.assertEqual({n: m["unit"] for n, m in report["metrics"].items()}, {n: u for n, (_, u) in self.EXPECTED.items()})
        for name, (value, _) in self.EXPECTED.items():
            self.assertAlmostEqual(report["metrics"][name]["value"], value, delta=1e-5 * max(1, abs(value)), msg=name)

    def test_known_values(self):
        self.check(self.execute(self.request(metrics=self.METRICS)))

    def test_split_case_gives_same_values(self):
        d = self.dir / "split"
        write_foam(d / "processor0", (1, 2), (2, 3, 3), 0, (None, "procBoundary0to1"))
        write_foam(d / "processor1", (1, 2), (2, 3, 3), 2, ("procBoundary1to0", None))
        self.check(self.execute(self.request(case="split", metrics=self.METRICS)))

    def test_volume_of_warped_and_polyhedral_cells(self):
        """面が平らでないセルを隙間なく並べた箱。体積の和は箱の体積になり、各セルはOpenFOAMの定義どおりになる。"""
        grid = make_grid(6)
        self.assertGreater(len({grid.GetCellType(i) for i in range(grid.GetNumberOfCells())}), 1)
        total = _volumes(grid).sum()
        xyz = vtk_to_numpy(grid.GetPoints().GetData())
        box = np.reshape(grid.GetBounds(), (3, 2))
        inner = ((xyz > box[:, 0] + 1e-6) & (xyz < box[:, 1] - 1e-6)).all(axis=1)
        solid = outer_surface(grid)  # 物体に接する節点は動かさない
        body = {tuple(np.round(solid.GetPoint(i), 5)) for i in range(solid.GetNumberOfPoints())}
        inner &= np.array([tuple(np.round(p, 5)) not in body for p in xyz])
        self.assertTrue(inner.any())
        xyz[inner] += np.random.default_rng(0).uniform(-.05, .05, (inner.sum(), 3))
        self.assertAlmostEqual(_volumes(grid).sum() / total, 1, places=5)

    def test_no_flow_through_slip_and_symmetry(self):
        for kind in ("slip", "symmetry"):
            for name, old in (("2/U", "type calculated;"), ("2/p", None)):
                path = self.dir / "case" / name
                text = path.read_text()
                if old:  # 出口を、値の記録がない条件にする
                    at = text.index("outlet {", text.index("boundaryField"))
                    text = text[:at] + f"outlet {{ type {kind}; }}\n" + text[text.index("}", at) + 1:]
                path.write_text(text)
            metrics = [Values.METRICS[2], {**AVERAGE, "field": "U", "component": "z", "region": {"patch": "outlet"}}]
            report = self.execute(self.request(metrics=metrics))
            self.assertAlmostEqual(report["metrics"]["q_out"]["value"], 0, places=5)
            self.assertAlmostEqual(report["metrics"]["p_in"]["value"], 3.5, places=5)  # 面に沿う成分は残る
            self.assertEqual(report["warnings"], [])
            write_foam(self.dir / "case")

    def test_last_patch_is_not_mixed_with_processor_boundary(self):
        d = self.dir / "split"
        write_foam(d / "processor0", (1, 2), (2, 3, 3), 0, (None, "procBoundary0to1"))
        write_foam(d / "processor1", (1, 2), (2, 3, 3), 2, ("procBoundary1to0", None))
        for path in d.glob("processor*/2/U"):
            path.write_text(path.read_text().replace("{ type fixedValue; value uniform (0 0 0); }", "{ type slip; }"))
        self.assertEqual(discover(d).steps[-1].foam.conditions(2, "U")["wall"], ("slip", False))

    def test_missing_boundary_value_is_pointed_out(self):
        path = self.dir / "case" / "2" / "p"
        text = path.read_text()
        at = text.index("inlet {", text.index("boundaryField"))
        path.write_text(text[:at] + "inlet { type cyclic; }\n" + text[text.index("}", at) + 1:])
        report = self.execute(self.request(metrics=[AVERAGE]))
        self.assertEqual(codes(report, "warnings"), [("metric.boundary_value_assumed", "/parameters/metrics/0")])

    def test_time_selects_result(self):
        flow = [self.METRICS[1]]
        self.assertAlmostEqual(self.execute(self.request(time=1, metrics=flow))["metrics"]["q_in"]["value"], -9, places=5)
        report = self.execute(self.request(time=1.5, metrics=flow))
        self.assertEqual((report["exit_code"], codes(report)), (1, [("time.not_found", "/parameters/time")]))

    def test_initial_condition_is_pointed_out(self):
        write_foam(self.dir / "new", (0,))
        report = self.execute(self.request(case="new", metrics=[AVERAGE]))
        self.assertEqual((report["exit_code"], codes(report, "warnings")), (0, [("time.initial_condition", "/parameters/time")]))

    def test_volume_and_section_with_polyhedra(self):
        write(make_grid(24), self.dir / "a.vtu")
        raw = Raw(*raw_step(discover(self.dir / "a.vtu").steps[0], ["p"]))
        _, weights = raw.pieces({"section": section("y", .913)})
        self.assertAlmostEqual(sum(w.sum() for w in weights), 4 * 2 - .25, places=4)
        lo, hi = raw.value("minimum", "p", None, {"volume": True}), raw.value("maximum", "p", None, {"volume": True})
        self.assertTrue(0 <= lo < raw.value("average", "p", None, {"volume": True}) < hi <= 40.01)

    def test_unknown_unit_is_left_out_unless_given(self):
        write(make_grid(6), self.dir / "a.vtu")
        metric = {"name": "p_max", "statistic": "maximum", "field": "p", "region": {"volume": True}}
        report = self.execute(self.request(case="a.vtu", metrics=[metric]))
        self.assertEqual((report["exit_code"], report["metrics"]), (0, {}))
        self.assertIn(("metric.unit_unknown", "/parameters/metrics/0"), codes(report, "warnings"))
        report = self.execute(self.request(case="a.vtu", metrics=[metric], units={"p": "Pa"}))
        self.assertEqual(report["metrics"]["p_max"]["unit"], "Pa")

    def test_diverged_result_is_not_adopted(self):
        path = self.dir / "case" / "2" / "p"
        path.write_text(path.read_text().replace("\n15.0\n", "\nnan\n", 1))
        metric = {**AVERAGE, "region": {"volume": True}}
        report = self.execute(self.request(metrics=[metric]))  # 文字の nan はVTKが読めない
        self.assertEqual((report["exit_code"], report["stop_reason"]), (3, "field.unreadable"))
        grid = make_grid(6)
        vtk_to_numpy(grid.GetPointData().GetArray("p"))[5] = math.nan
        write(grid, self.dir / "a.vtu")
        report = self.execute(self.request(case="a.vtu", metrics=[metric], units={"p": "Pa"}))
        self.assertEqual((report["exit_code"], report["quality_status"], report["metrics"]), (2, "failed", {}))
        self.assertEqual(report["stop_reason"], "metric.not_finite")
        self.valid("manifest", json.loads((self.out(report) / "manifest.json").read_text(encoding="utf-8")))


class Requests(Base):
    def test_published_documents_are_valid(self):
        self.valid("capabilities", api.capabilities())
        for name in api.SCHEMA_NAMES:
            Draft202012Validator.check_schema(api.schema(name))
        for load in (False, True):
            self.valid("inspect", api.inspect(self.dir / "case", load=load))
        write(make_grid(4), self.dir / "a.vtu")
        found = api.inspect(self.dir / "a.vtu")
        self.valid("inspect", found)
        self.assertEqual({f["name"]: f["unit"] for f in found["fields"]}["p"], None)

    def test_wrong_settings_are_rejected_with_place(self):
        image = {"name": "a", "field": "U", "show": ["slice"]}
        for code, path, parameters in (
            ("field.not_found", "/images/0/field", {"images": [{**image, "field": "T"}]}),
            ("component.not_vector", "/images/0/component", {"images": [{**image, "field": "p", "component": "x"}]}),
            ("section.out_of_range", "/images/0/section/position/value", {"images": [{**image, "section": section("y", 9)}]}),
            ("patch.not_found", "/images/0/streams/seed/patch",
             {"images": [{**image, "show": ["streams"], "streams": {"seed": {"patch": "nowhere"}}}]}),
            ("patch.not_found", "/images/0/parts/0", {"images": [{**image, "parts": ["nowhere"]}]}),
            ("seed.out_of_range", "/images/0/streams/seed/point",
             {"images": [{**image, "streams": {"seed": {"point": [9, 0, 0], "unit": "m"}}}]}),
            ("unit.mismatch", "/images/0/color_range/unit",
             {"images": [{**image, "color_range": {"min": 0, "max": 1, "unit": "km/h"}}]}),
            ("range.invalid", "/images/0/color_range", {"images": [{**image, "color_range": {"min": 1, "max": 1, "unit": "m/s"}}]}),
            ("name.duplicate", "/images/1/name", {"images": [image, {**image, "name": "A"}]}),
            ("patch.not_found", "/metrics/0/region/patch", {"metrics": [{**AVERAGE, "region": {"patch": "nowhere"}}]}),
            ("section.out_of_range", "/metrics/0/region/section/position/value",
             {"metrics": [{**AVERAGE, "region": {"section": section("x", -1)}}]}),
            ("metric.not_velocity", "/metrics/0/field", {"metrics": [{**AVERAGE, "statistic": "flow_rate"}]}),
            ("region.mixed", "/metrics/0/minus", {"metrics": [{**AVERAGE, "minus": {"volume": True}}]}),
            ("unit.conflict", "/units/p", {"units": {"p": "Pa"}, "metrics": [AVERAGE]}),
            ("case.not_found", "/case", {"case": "none", "metrics": [AVERAGE]}),
            ("parameters.anyOf", "", {}),
            ("parameters.additionalProperties", "/images/0", {"images": [{**image, "colour": 1}]}),
            ("parameters.type", "/images/0/section/position/value", {"images": [{**image, "section": section("y", "1")}]}),
        ):
            with self.subTest(code=code, path=path):
                request = self.request(**parameters)
                report = self.execute(request)
                self.assertEqual((report["exit_code"], codes(report)), (1, [(code, "/parameters" + path)]))
                names = {p.name for p in (self.dir / request["output_dir"]).iterdir()}
                self.assertEqual(names, {"request.json", "report.json", "run.log"})  # 実効入力がないので manifest も作らない

    def test_empty_mesh_folder(self):
        for p in (self.dir / "case" / "constant" / "polyMesh").iterdir():
            p.unlink()
        self.assertEqual(codes(self.execute(self.request(metrics=[AVERAGE]))), [("case.no_mesh", "/parameters/case")])

    def test_file_without_length_unit(self):
        write(make_grid(4), self.dir / "a.vtu")
        image = {"name": "a", "field": "p", "show": ["slice"], "size": [300, 200]}
        report = self.execute(self.request(case="a.vtu", images=[{**image, "section": section("y", 1)}]))
        self.assertEqual(codes(report), [("unit.unknown_length", "/parameters/images/0/section/position/unit")])
        report = self.execute(self.request(case="a.vtu", images=[{**image, "section": section("y", 1, "file")}]))
        self.assertEqual(report["exit_code"], 0, report)

    def test_unidentified_request_writes_nothing(self):
        good = self.request(metrics=[AVERAGE])
        for code, change in (("request.unsupported_version", {"schema_version": "2.0"}), ("request.tool_mismatch", {"tool": "x"}),
                             ("request.bad_identifier", {"run_id": "../x"}), ("request.unsupported_operation", {"operation": "check"}),
                             ("request.not_finite", {"parameters": {"time": math.nan}})):
            with self.subTest(code=code):
                out = self.execute({**good, **change}, tracking_id="job-1")
                self.assertEqual((out["kind"], out["code"], out["tracking_id"]), ("intake_error", code, "job-1"))
        path = self.dir / "request.json"
        for code, text in (("request.invalid_json", "{"), ("request.duplicate_key", '{"a": 1, "a": 2}'),
                           ("request.not_finite", '{"a": 1e999}'), ("request.not_object", "[]")):
            path.write_text(text)
            self.assertEqual(api.execute(path)["code"], code)
        self.assertFalse((self.dir / "runs").exists())

    def test_validate_does_not_read_results(self):
        with mock.patch.object(api, "load_step", side_effect=AssertionError), \
                mock.patch.object(api, "raw_step", side_effect=AssertionError):
            report = self.execute(self.request("validate", metrics=[AVERAGE]))
        self.assertEqual((report["exit_code"], codes(report, "warnings")), (0, [("validate.not_checked", None)]))
        report = self.execute(self.request("validate", metrics=[AVERAGE]), parent=self.dir, reason="x")
        self.assertIn(("lineage.not_recorded", None), codes(report, "warnings"))

    def test_output_never_overwrites_or_enters_case(self):
        before = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in (self.dir / "case").rglob("*")}
        first = self.request(metrics=[AVERAGE])
        self.assertEqual(self.execute(first)["exit_code"], 0)
        saved = (self.dir / "runs/r1/report.json").read_bytes()
        report = api.execute(copy.deepcopy(first), base=self.dir)
        self.assertEqual((codes(report), report["artifacts"]), ([("output.exists", "/output_dir")], []))
        self.assertEqual((self.dir / "runs/r1/report.json").read_bytes(), saved)
        for where in ("case/out", "case/2/out", "case/a/b/c/out"):
            report = api.execute({**self.request(metrics=[AVERAGE]), "output_dir": where}, base=self.dir)
            self.assertEqual(codes(report), [("output.inside_case", "/output_dir")])
        self.assertEqual(before, {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in (self.dir / "case").rglob("*")})

    def test_broken_result_and_cancel_and_unexpected_error(self):
        path = self.dir / "case" / "2" / "p"
        path.write_text(path.read_text()[:400])
        report = self.execute(self.request(metrics=[AVERAGE]))
        self.assertEqual((report["exit_code"], report["execution_status"], report["stop_reason"]), (3, "failed", "field.unreadable"))
        for error, code, status in ((KeyboardInterrupt, 130, "cancelled"), (ZeroDivisionError, 3, "failed")):
            with mock.patch.object(api, "raw_step", side_effect=error):
                report = self.execute(self.request(metrics=[AVERAGE]))
            self.assertEqual((report["exit_code"], report["execution_status"]), (code, status))

    def test_lineage(self):
        first = self.execute(self.request(metrics=[DROP]))
        parent = self.out(first)
        report = self.execute(self.request(case_id="c2", time=1, metrics=[DROP]), parent=parent, reason="時刻の影響")
        manifest = json.loads((self.out(report) / "manifest.json").read_text(encoding="utf-8"))
        self.valid("manifest", manifest)
        self.assertEqual(manifest["parent_case_id"], "c1")
        self.assertIn({"path": "/parameters/time", "before": 2.0, "after": 1.0, "reason": "時刻の影響"}, manifest["changes"])
        for code, case_id, options in (("lineage.incomplete", "c3", {"parent": parent}),
                                       ("lineage.same_case", "c1", {"parent": parent, "reason": "x"}),
                                       ("lineage.no_change", "c3", {"parent": parent, "reason": "x"}),
                                       ("lineage.unreadable", "c3", {"parent": self.dir, "reason": "x"})):
            report = self.execute(self.request(case_id=case_id, metrics=[DROP]), **options)
            self.assertEqual((report["exit_code"], codes(report)), (1, [(code, None)]))


class Images(Base):
    def draw(self, *images, **parameters):
        size = {"size": [400, 300]}
        report = self.execute(self.request(images=[{"name": f"i{k}", "field": "U", **size, **i} for k, i in enumerate(images)],
                                           **parameters))
        self.assertEqual(report["exit_code"], 0, report)
        return report, [pixels(self.out(report) / f"i{k}.png") for k in range(len(images))]

    def test_every_display_draws_something_different(self):
        shows = [[], ["slice"], ["cut"], ["streams"], ["vectors"], ["lic"]]
        # 断面の正面からは slice と cut が重なるので、切断後の側面も見える斜めから比較する。
        report, images = self.draw(*({"show": s, "view": "iso", "section": section("y", 1.3)} for s in shows))
        self.assertEqual(report["warnings"], [])
        for i, a in enumerate(images):
            self.assertEqual(a.shape[:2], (300, 400))
            for j, b in enumerate(images[:i]):
                with self.subTest(first=shows[j], second=shows[i]):
                    self.assertGreater((np.abs(a - b).max(axis=2) > 8).sum(), 100)

    def test_resolved_input_reproduces_image(self):
        report, (first,) = self.draw({"show": ["slice", "vectors", "streams"]})
        saved = json.loads((self.out(report) / "resolved_input.json").read_text(encoding="utf-8"))
        self.valid("parameters", saved)
        again = self.execute(self.request(**saved))
        self.assertEqual(again["exit_code"], 0, again)
        np.testing.assert_array_equal(first, pixels(self.out(again) / "i0.png"))
        self.assertEqual(saved, json.loads((self.out(again) / "resolved_input.json").read_text(encoding="utf-8")))
        # 記録された視点を数値で指定しても、同じ絵になる
        used = json.loads((self.out(report) / "diagnostics.json").read_text(encoding="utf-8"))["images"]["i0"]["camera"]
        del used["perspective"]
        _, (fixed,) = self.draw({"show": ["slice", "vectors", "streams"], "view": used})
        self.assertLess((np.abs(first - fixed).max(axis=2) > 8).mean(), .002)

    def test_warnings(self):
        report, _ = self.draw({"show": ["slice"], "color_range": {"min": 1, "max": 2, "unit": "m/s"}},
                              {"show": ["slice"], "surface_opacity": 1})
        self.assertEqual(codes(report, "warnings"), [("image.values_clipped", "/parameters/images/0"),
                                                     ("image.inside_hidden", "/parameters/images/1")])


class CommandLine(Base):
    def cli(self, *args, expect=0):
        done = subprocess.run([sys.executable, str(ROOT / "cli.py"), *map(str, args)], capture_output=True, cwd=self.dir, timeout=120)
        self.assertEqual(done.returncode, expect, done.stderr.decode("utf-8", "replace"))
        return json.loads(done.stdout.decode("utf-8"))  # 標準出力はJSON 1件だけ

    def test_agent_can_go_from_discovery_to_result(self):
        self.valid("capabilities", self.cli("capabilities", "--json"))
        self.assertEqual(self.cli("schema", "parameters"), api.schema("parameters"))
        found = self.cli("inspect", "case", "--json")
        self.assertEqual({f["name"]: f["unit"] for f in found["fields"]}, {"U": "m/s", "p": "m²/s²"})
        path = self.dir / "request.json"
        for operation in ("validate", "run"):
            request = self.request(operation, metrics=[DROP])
            path.write_text(json.dumps(request), encoding="utf-8-sig")  # PowerShellのBOM付きも読む
            report = self.cli(operation, path, "--json")
            self.assertEqual(report, json.loads((self.out(report) / "report.json").read_text(encoding="utf-8")))
        self.assertAlmostEqual(report["metrics"]["dp"]["value"], -30, places=4)
        same = api.execute({**request, "output_dir": "runs/api"}, base=self.dir)
        self.assertEqual(same, report)

    def test_failures(self):
        for args in ((), ("run",), ("schema", "x"), ("inspect", "none"), ("inspect", "case", "--time", "9"), ("run", "none.json")):
            with self.subTest(args=args):
                self.valid("intake_error", self.cli(*args, expect=1))
        (self.dir / "request.json").write_text(json.dumps(self.request("run", metrics=[AVERAGE])))
        self.assertEqual(self.cli("validate", "request.json", expect=1)["code"], "request.operation_mismatch")

    def test_parallel_runs_do_not_mix(self):
        jobs = []
        for i in range(4):
            request = {**self.request(time=1 + i % 2, metrics=[Values.METRICS[1]]), "output_dir": f"runs/{'same' if i > 1 else i}"}
            path = self.dir / f"{i}.json"
            path.write_text(json.dumps(request))
            jobs.append(subprocess.Popen([sys.executable, str(ROOT / "cli.py"), "run", str(path)],
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
        done = [(json.loads(j.communicate(timeout=120)[0].decode("utf-8")), j.returncode) for j in jobs]
        self.assertAlmostEqual(done[0][0]["metrics"]["q_in"]["value"], -9, places=5)
        self.assertAlmostEqual(done[1][0]["metrics"]["q_in"]["value"], -18, places=5)
        self.assertEqual(sorted(code for _, code in done[2:]), [0, 1])  # 同じ出力先は、片方だけが使える

    def test_no_qt(self):
        code = "import sys, hitomede.cli; sys.exit(any(m.startswith('PySide6') for m in sys.modules))"
        self.assertEqual(subprocess.run([sys.executable, "-c", code], cwd=ROOT).returncode, 0)


if __name__ == "__main__":
    unittest.main()
