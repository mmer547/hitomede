"""画面とCLIの往復のテスト (画面を開く): python -m unittest discover tests"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox  # noqa: E402

from hitomede import api, handover  # noqa: E402
from hitomede.window import Window  # noqa: E402
from sample import make_grid, write, write_foam  # noqa: E402
from test_api import DROP, pixels  # noqa: E402


class RoundTrip(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="往復★")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name).resolve()
        write_foam(self.dir / "case")
        for patch in (mock.patch.object(QSettings, "setValue"),  # 利用者の設定を読み書きしない
                      mock.patch.object(QSettings, "value", lambda _s, _k, default=None, **_: default)):
            patch.start()
            self.addCleanup(patch.stop)
        self.shown = []
        for name in ("warning", "information"):
            patch = mock.patch.object(QMessageBox, name, lambda *a: self.shown.append(a[2]))
            patch.start()
            self.addCleanup(patch.stop)

    def window(self):
        w = Window()
        w.resize(1000, 700)
        w.show()
        self.app.processEvents()
        self.addCleanup(w.close)
        return w

    def set_up_view(self, w):
        self.assertTrue(w.open_path(self.dir / "case"))
        w.time_slider.setValue(0)
        w.axis_group.button(2).click()
        w.pos_spin.setValue(1.2)
        w.opacity_slider.setValue(20)
        w.vectors_button.setChecked(True)
        w.streams_button.setChecked(True)
        w.seed_combo.setCurrentIndex(w.seed_combo.findData("inlet"))
        w._streams_changed()
        w.component_combo.setCurrentIndex(3)
        w._field_changed()
        w.max_edit.setText("3")
        w.min_edit.setText("0.5")
        w._range_edited()
        w.part_checks["outlet"].setChecked(False)
        w.perspective_check.setChecked(True)
        w._look("x")
        self.app.processEvents()

    def test_view_survives_cli_and_comes_back(self):
        w = self.window()
        self.set_up_view(w)
        path = self.dir / "条件 1.json"
        with mock.patch.object(QFileDialog, "getSaveFileName", return_value=(str(path), "")):
            w.conditions_button.click()
        self.assertIn(f'run "{path}" --json', QApplication.clipboard().text())
        w.render()
        w.scene.save_png(self.dir / "gui.png")

        report = api.execute(path, "run")
        self.assertEqual((report["exit_code"], [x["code"] for x in report["warnings"]]), (0, ["image.values_clipped"]), report)
        out = path.parent / json.loads(path.read_text(encoding="utf-8"))["output_dir"]
        a, b = pixels(self.dir / "gui.png"), pixels(out / "view.png")
        self.assertEqual(a.shape, b.shape)
        self.assertLess((np.abs(a - b).max(axis=2) > 24).mean(), .01)

        before = handover.image_of(w)
        for source in (path, out):  # 要求のファイルと、実行結果のフォルダ
            other = self.window()
            self.assertTrue(other.open_path(source), self.shown)
            self.assertEqual(other.loader.case.steps[other.step].time, 1)
            after = handover.image_of(other)
            for key in before:
                if key == "view":
                    for k in before[key]:
                        np.testing.assert_allclose(before[key][k], after[key][k], rtol=1e-9)
                else:
                    self.assertEqual(before[key], after[key], key)
        self.assertIn("終了値 0", self.shown[-1])

    def test_agent_run_opens_with_changes_and_keeps_metrics(self):
        def request(n, time):
            image = {"field": "p", "show": ["slice"]}
            return {"schema_version": "1.0", "tool": "hitomede", "case_id": f"c{n}", "run_id": f"r{n}", "operation": "run",
                    "output_dir": f"runs/r{n}", "parameters": {"case": "case", "time": time, "metrics": [DROP],
                                                               "images": [{**image, "name": "a"}, {**image, "name": "b", "show": ["cut"]}]}}
        self.assertEqual(api.execute(request(1, 1), base=self.dir)["exit_code"], 0)
        self.assertEqual(api.execute(request(2, 2), base=self.dir, parent=self.dir / "runs/r1", reason="後の時刻")["exit_code"], 0)
        w = self.window()
        with mock.patch.object(QInputDialog, "getItem", return_value=("b", True)):
            self.assertTrue(w.open_path(self.dir / "runs/r2"))
        self.assertTrue(w.cut_button.isChecked() and not w.slice_button.isChecked())
        for text in ("dp = -30 m²/s²", "後の時刻", "time: 1.0 → 2.0"):
            self.assertIn(text, self.shown[-1])
        handover.save(w, self.dir / "again.json")
        saved = json.loads((self.dir / "again.json").read_text(encoding="utf-8"))["parameters"]
        self.assertEqual(([m["name"] for m in saved["metrics"]], [i["name"] for i in saved["images"]]), (["dp"], ["b"]))
        self.assertEqual(api.execute(self.dir / "again.json")["metrics"]["dp"]["value"], -30)

    def test_unit_entered_by_user_and_output_outside_case(self):
        write(make_grid(6), self.dir / "a.vtu")
        w = self.window()
        w.open_path(self.dir / "a.vtu")
        w.field_combo.setCurrentIndex(w.field_combo.findData("p"))
        w._field_changed()
        w.unit_edit.setText("Pa")
        w._unit_edited()
        handover.save(w, self.dir / "a.json")
        self.assertEqual(json.loads((self.dir / "a.json").read_text(encoding="utf-8"))["parameters"]["units"], {"p": "Pa"})
        self.assertEqual(api.execute(self.dir / "a.json")["exit_code"], 0)
        other = self.window()
        self.assertTrue(other.open_path(self.dir / "a.json"), self.shown)
        self.assertEqual((other.view.unit, other.unit_edit.text()), ("Pa", "Pa"))

        w.open_path(self.dir / "case")
        handover.save(w, self.dir / "case" / "b.json")  # ケースの中に保存しても、結果はケースの外に出す
        self.assertEqual(api.execute(self.dir / "case" / "b.json")["exit_code"], 0)
        self.assertTrue((self.dir / "hitomede_runs").is_dir())

    def test_bad_conditions_give_message_and_keep_view(self):
        w = self.window()
        w.open_path(self.dir / "case")
        for text, word in (("{", "JSON"), ('{"case": "none", "images": [{"name": "a", "field": "U", "show": []}]}', "見つかりません"),
                           ('{"case": "case", "images": [{"name": "a", "field": "T", "show": []}]}', "「T」がありません")):
            (self.dir / "bad.json").write_text(text, encoding="utf-8")
            self.assertFalse(w.open_path(self.dir / "bad.json"))
            self.assertIn(word, self.shown[-1])
            self.assertEqual(w.loader.case.name, "case")


if __name__ == "__main__":
    unittest.main()
