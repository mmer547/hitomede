"""実際の画面を操作して画像を残す確認用スクリプト: python tests/shots.py データ 出力先"""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication
from hitomede.window import Window

app = QApplication(sys.argv)
w = Window(); w.settings.setValue = lambda *_: None
w.show(); app.processEvents()
if len(sys.argv) > 4: w.theme_combo.setCurrentIndex(w.theme_combo.findData(sys.argv[4])); w._apply_theme()
if len(sys.argv) > 5: w.resize(*map(int, sys.argv[5].split("x")))
out = Path(sys.argv[2]); out.mkdir(parents=True, exist_ok=True)

def shot(name):
    app.processEvents(); time.sleep(.15); app.processEvents(); w.render()
    img = w.grab().toImage()
    if w.stack.currentWidget() is w.vtk:
        w.scene.save_png(out / "_3d.png")
        p = QPainter(img); p.drawImage(w.vtk.mapTo(w, w.vtk.rect().topLeft()), QImage(str(out / "_3d.png"))); p.end()
    img.save(str(out / f"{name}.png"))

ONLY = {int(n) for n in (sys.argv + ['', '', ''])[3].split(',') if n.isdigit()}
def timed(name, action):
    if ONLY and int(name.split('_')[0]) not in ONLY: return
    t = time.time(); action(); app.processEvents(); print(f"{name}: {time.time()-t:.2f}s", flush=True); shot(name)

def modes(*on):
    for k in ("slice", "cut", "streams", "vectors", "lic"):
        getattr(w, k + "_button").setChecked(k in on)

shot("0_welcome")
timed("1_open_slice", lambda: w.open_path(sys.argv[1]))
timed("2_cut", lambda: modes("cut"))
timed("3_streams", lambda: modes("streams"))
timed("4_vectors", lambda: modes("vectors"))
timed("5_slice_vectors", lambda: modes("slice", "vectors"))
timed("6_lic_section", lambda: modes("lic"))
def surf(): w.lic_group.button(1).click()
timed("7_lic_surface", surf)
w.lic_group.button(0).click()
timed("8_cut_lic_streams", lambda: modes("cut", "lic", "streams"))
timed("9_look_y", lambda: (modes("slice", "vectors"), w._look("y")))
modes("slice")
timed("10_slider", lambda: w.pos_slider.setValue(300))
timed("11_axis_x", lambda: w.axis_group.button(0).click())
w.field_combo.setCurrentIndex(max(0, w.field_combo.findData("p")))
timed("12_pressure", lambda: w._field_changed())
timed("13_visible_range", lambda: w._auto_range(True))
def component():
    w.field_combo.setCurrentIndex(max(0, w.field_combo.findData("U"))); w.component_combo.setCurrentIndex(1)
    w._field_changed(); w.axis_group.button(1).click(); w._look("iso"); modes("slice", "vectors")
timed("14_component", component)
def clip(): w.component_combo.setCurrentIndex(0); w._field_changed(); w.max_edit.setText("12"); w.min_edit.setText("2"); w._range_edited()
timed("15_clipped", clip)
def bad(): w.max_edit.setText("1"); w._range_edited()
timed("16_range_error", bad)
w.close()
