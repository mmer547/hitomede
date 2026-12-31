"""メイン画面。"""
from __future__ import annotations

import math
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import shiboken6
import vtkmodules.qt

vtkmodules.qt.PyQtImpl = "PySide6"

from PySide6.QtCore import QEvent, QSettings, QSize, Qt, QTimer  # noqa: E402
from PySide6.QtGui import (QGuiApplication, QIcon, QImage, QKeySequence, QLinearGradient, QPainter,  # noqa: E402
                           QPixmap, QShortcut)  # noqa: E402
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox,  # noqa: E402
                               QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                               QMainWindow, QMenu, QMessageBox, QProgressDialog, QPushButton, QScrollArea, QSizePolicy, QSlider,
                               QStackedLayout, QVBoxLayout, QWidget)
from vtkmodules.qt.QVTKRenderWindowInteractor import QVTKRenderWindowInteractor  # noqa: E402
from vtkmodules.vtkInteractionStyle import vtkInteractorStyleTrackballCamera  # noqa: E402
from vtkmodules.vtkInteractionWidgets import vtkOrientationMarkerWidget  # noqa: E402
from vtkmodules.vtkRenderingAnnotation import vtkAxesActor  # noqa: E402
from vtkmodules.vtkRenderingCore import vtkCellPicker  # noqa: E402

from . import api, defaults, handover, theme  # noqa: E402
from .data import LoadCancelled, LoadError, Loader, discover, fields_of, home_of, image_path  # noqa: E402
from .defaults import DENSITY_DIVIDED, LABELS  # noqa: E402
from .render import BadImage, resolve  # noqa: E402
from .scene import ABOVE, DIVERGING, PALETTES, VIRIDIS, Scene  # noqa: E402

APP_NAME = "Hitomede"
NARROW = 900  # これより狭い窓では設定を畳む


def palette_icon(key: str) -> QIcon:
    """配色の見本。autoは、使い分ける2つを上下に並べる。"""
    stops = PALETTES[key][1]
    rows = [stops] if stops else [VIRIDIS, DIVERGING]
    image = QPixmap(72, 14)
    painter = QPainter(image)
    for i, row in enumerate(rows):
        gradient = QLinearGradient(0, 0, image.width(), 0)
        for k, color in enumerate(row):
            gradient.setColorAt(k / (len(row) - 1), "#" + color)
        height = image.height() // len(rows)
        painter.fillRect(0, i * height, image.width(), height, gradient)
    painter.end()
    return QIcon(image)


def label_of(name: str) -> str:
    return f"{LABELS[name]}  {name}" if name in LABELS else name


class Style(vtkInteractorStyleTrackballCamera):
    """左: 回転 / 右・中: 移動 / ホイール: 拡大。クリック(動かさず離す)は on_click へ。"""

    def __init__(self, on_click):
        self.on_click = on_click
        self.AddObserver("LeftButtonPressEvent", self._press)
        self.AddObserver("LeftButtonReleaseEvent", self._release)
        self.AddObserver("RightButtonPressEvent", lambda *_: self.OnMiddleButtonDown())
        self.AddObserver("RightButtonReleaseEvent", lambda *_: self.OnMiddleButtonUp())
        self.AddObserver("CharEvent", lambda *_: None)  # VTK標準のキー操作 (qで終了など) を無効化
        self.AddObserver("KeyPressEvent", lambda *_: None)

    def _press(self, *_):
        self._start = self.GetInteractor().GetEventPosition()
        self.OnLeftButtonDown()

    def _release(self, *_):
        self.OnLeftButtonUp()
        x, y = self.GetInteractor().GetEventPosition()
        if abs(x - self._start[0]) + abs(y - self._start[1]) <= 4:
            self.on_click(x, y)


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        QApplication.setStyle(theme.Style())
        self.setWindowTitle(APP_NAME)
        self.resize(1360, 840)
        self.setMinimumSize(720, 520)
        self.setAcceptDrops(True)
        self.settings = QSettings("hitomede", "hitomede")
        if not self.settings.contains("folder"):  # 以前の名前 (OF Viewer) で使っていた設定を引き継ぐ
            old = QSettings("ofviewer", "ofviewer")
            for key in ("folder", "palette", "outline", "perspective", "theme"):
                if old.contains(key):
                    self.settings.setValue(key, old.value(key))
        self.scene = Scene()
        self.view = self.scene.view
        self.loader: Loader | None = None
        self.step = 0
        self.fields: list[tuple[str, int]] = []
        self._section_ms = 0.0
        self._last_look = ""
        self._loading = False
        self.mode_buttons = []
        self._units: dict[str, str] = {}
        self._was_narrow = False
        self.source = Path()  # 開くときに指定された場所
        self.image_name, self.kept_metrics = "view", []  # 読み込んだ条件のうち、保存し直すときに引き継ぐもの
        self.home = Path()  # 開いた結果のある場所。画像はここに保存する
        self.icon_buttons = []  # (ボタン, 絵の名前)
        self._before_cut = None  # カットで変える前の (隠していた外枠の面, 濃さ)

        self._build_3d()
        root = QWidget()
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._build_topbar())
        body = QHBoxLayout()
        body.setSpacing(0)
        self.side = self._build_panel()
        self.side.hide()  # 設定は結果を開いてから出す
        body.addWidget(self.side)
        right = QVBoxLayout()
        right.setSpacing(0)
        self.stack_host = QWidget()
        self.stack = QStackedLayout(self.stack_host)
        self.stack.addWidget(self._build_welcome())
        self.stack.addWidget(self.vtk)
        right.addWidget(self.stack_host, 1)
        right.addWidget(self._build_timebar())
        body.addLayout(right, 1)
        outer.addLayout(body, 1)
        self.setCentralWidget(root)
        self._set_enabled(False)

        self.play_timer = QTimer(self, interval=150)
        self.play_timer.timeout.connect(self._play_next)
        self.settle_timer = QTimer(self, singleShot=True, interval=120)
        self.settle_timer.timeout.connect(self._camera_settled)
        QShortcut(QKeySequence.StandardKey.Open, self, self.open_dialog)
        QShortcut(QKeySequence.StandardKey.Copy, self, self.take_image).setAutoRepeat(False)
        for edit in (self.min_edit, self.max_edit, self.unit_edit, self.pos_spin):
            edit.installEventFilter(self)
        # 確定すると数値が選択されたまま残り、Ctrl+Cで画像を撮れなくなるため、選択を外す
        self.pos_spin.editingFinished.connect(lambda: QTimer.singleShot(0, self.pos_spin.lineEdit().deselect))
        self.notice_timer = QTimer(self, singleShot=True, interval=6000)
        self.notice_timer.timeout.connect(self._show_case_name)
        QGuiApplication.styleHints().colorSchemeChanged.connect(lambda *_: self._apply_theme())
        self._apply_theme()

    # ------------------------------------------------------------ 画面の組み立て

    def _build_3d(self):
        self.vtk = QVTKRenderWindowInteractor()
        self.window3d = self.vtk.GetRenderWindow()
        self.window3d.SetMultiSamples(4)
        self.window3d.SetAlphaBitPlanes(1)
        self.window3d.AddRenderer(self.scene.renderer)
        self.interactor = self.window3d.GetInteractor()
        self.style3d = Style(self._clicked)
        self.interactor.SetInteractorStyle(self.style3d)
        for event in ("EndInteractionEvent", "MouseWheelForwardEvent", "MouseWheelBackwardEvent"):
            self.style3d.AddObserver(event, self._camera_moved)
        axes = self.axes_actor = vtkAxesActor()
        self.axes = vtkOrientationMarkerWidget()
        self.axes.SetOrientationMarker(axes)
        self.axes.SetInteractor(self.interactor)
        self.axes.SetViewport(0, 0, 0.14, 0.2)

    def _camera_moved(self, _obj, event):
        # AddObserver すると標準のホイール動作が置き換わるため、ここで呼ぶ
        if event == "MouseWheelForwardEvent":
            self.style3d.OnMouseWheelForward()
        elif event == "MouseWheelBackwardEvent":
            self.style3d.OnMouseWheelBackward()
        self.settle_timer.start()

    def _build_topbar(self):
        bar = QWidget(objectName="topbar")
        row = QHBoxLayout(bar)
        row.setContentsMargins(16, 8, 16, 8)
        row.setSpacing(8)
        self.top_buttons = []

        def button(text, slot, tip, name="", icon=""):
            b = QPushButton(text, objectName=name)
            if icon:
                self.icon_buttons.append((b, icon))
            b.setToolTip(tip)
            b.clicked.connect(slot)
            row.addWidget(b)
            return b

        self.open_button = QPushButton("結果を開く")
        self.open_button.setToolTip("OpenFOAMのケースフォルダ、または結果ファイルを開く")
        self.icon_buttons.append((self.open_button, "open"))
        menu = QMenu(self.open_button)
        menu.addAction("フォルダを選ぶ (OpenFOAMのケース)", self.open_folder)
        menu.addAction("ファイルを選ぶ\tCtrl+O", self.open_dialog)
        menu.addAction("保存した条件を選ぶ", self.open_conditions)
        self.open_button.setMenu(menu)
        row.addWidget(self.open_button)
        self.case_label = QLabel("", objectName="casename")
        self.case_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addSpacing(4)
        row.addWidget(self.case_label, 1)

        self.reset_button = button("視点を戻す", lambda: self._look("iso"), "全体が見える最初の視点に戻す", icon="fit")
        self.top_buttons.append(self.reset_button)
        for key in "xyz":
            b = button(key.upper(), lambda _=False, k=key: self._look(k),
                       f"{key.upper()}方向から見る (もう一度押すと反対側)")
            b.setAccessibleName(f"{key.upper()}方向から見る")
            self.top_buttons.append(b)
        row.addSpacing(8)
        self.panel_button = button("設定を隠す", self._toggle_panel, "左の設定をたたんで、結果を広く表示する",
                                   icon="panel")
        self.save_button = button("名前を付けて保存", self.save_image, "場所と名前を決めて、画像をPNGファイルに保存", icon="save")
        self.shot_button = button("画像を撮る", self.take_image,
                                  "開いた結果と同じ場所に画像を保存します (Ctrl+C)。コピーもするので、そのまま報告書に貼れます",
                                  "primary", "camera")
        self.top_buttons += [self.panel_button, self.save_button, self.shot_button]
        return bar

    def _build_timebar(self):
        self.time_box = QWidget(objectName="timebar")
        row = QHBoxLayout(self.time_box)
        row.setContentsMargins(16, 8, 16, 8)
        row.setSpacing(12)
        self.play_button = QPushButton("再生", checkable=True)
        self.play_button.toggled.connect(self._play_toggled)
        self.icon_buttons.append((self.play_button, "play"))
        self.time_slider = QSlider(Qt.Orientation.Horizontal)
        self.time_slider.setAccessibleName("時刻")
        self.time_slider.setTracking(False)
        self.time_slider.valueChanged.connect(self._time_changed)
        self.time_slider.sliderMoved.connect(self._show_time)
        self.time_label = QLabel()
        self.time_label.setMinimumWidth(150)
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.play_button)
        row.addWidget(self.time_slider, 1)
        row.addWidget(self.time_label)
        self.time_box.hide()
        return self.time_box

    def _build_panel(self):
        self.panel = QWidget(objectName="panel")
        self.panel.setFixedWidth(296)
        col = QVBoxLayout(self.panel)
        col.setContentsMargins(16, 16, 16, 16)
        col.setSpacing(0)

        # --- 見る量
        box = self._section(col, "見る量", first=True)
        self.field_combo = QComboBox()
        self.field_combo.setAccessibleName("見る量")
        self.field_combo.activated.connect(self._field_changed)
        box.addWidget(self.field_combo)
        self.component_combo = QComboBox()
        self.component_combo.setAccessibleName("成分")
        self.component_combo.addItems(["大きさ", "X成分", "Y成分", "Z成分"])
        self.component_combo.activated.connect(self._field_changed)
        box.addWidget(self.component_combo)
        row = QHBoxLayout()
        self.min_edit, self.max_edit, self.unit_edit = QLineEdit(), QLineEdit(), QLineEdit()
        for e, name in ((self.min_edit, "色の下限"), (self.max_edit, "色の上限")):
            e.setAccessibleName(name)
            e.setToolTip(name)
            e.setAlignment(Qt.AlignmentFlag.AlignRight)
            e.editingFinished.connect(self._range_edited)
        self.unit_edit.setAccessibleName("単位")
        self.unit_edit.setPlaceholderText("単位")
        self.unit_edit.setFixedWidth(62)
        self.unit_edit.editingFinished.connect(self._unit_edited)
        row.addWidget(self.min_edit)
        row.addWidget(QLabel("～"))
        row.addWidget(self.max_edit)
        row.addWidget(self.unit_edit)
        box.addLayout(row)
        self.range_error = QLabel(objectName="error", wordWrap=True)
        self.clip_note = QLabel(objectName="warning", wordWrap=True)
        self.unit_note = QLabel(objectName="sub", wordWrap=True)
        for label in (self.range_error, self.clip_note, self.unit_note):
            label.hide()
            box.addWidget(label)
        row = QHBoxLayout()
        for text, visible, tip in (("全体の範囲", False, "色の範囲を、結果全体の最小～最大にする"),
                                   ("表示中の範囲", True, "色の範囲を、いま画面に出ているものの最小～最大にする")):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, v=visible: self._auto_range(v))
            row.addWidget(b)
        box.addLayout(row)
        self.palette_combo = QComboBox()
        self.palette_combo.setAccessibleName("凡例の配色")
        self.palette_combo.setToolTip("凡例の配色。自動では、大きさは紫～黄、正負のある成分は0を灰色として青～赤で表します")
        self.palette_combo.setIconSize(QSize(72, 14))
        for key, (text, _) in PALETTES.items():
            self.palette_combo.addItem(palette_icon(key), text, key)
        self.palette_combo.setCurrentIndex(max(0, self.palette_combo.findData(self.settings.value("palette", "auto"))))
        self.view.palette = self.palette_combo.currentData()
        self.palette_combo.activated.connect(self._palette_changed)
        box.addWidget(self.palette_combo)

        # --- 断面の位置
        box = self._section(col, "断面の位置")
        row = self._segments(box)
        self.axis_group = QButtonGroup(self)
        for i, text in enumerate("XYZ"):
            b = QPushButton(text, checkable=True, objectName="segment")
            b.setToolTip(f"{text}軸に垂直な断面")
            b.setAccessibleName(f"{text}軸に垂直な断面")
            self.axis_group.addButton(b, i)
            row.addWidget(b)
        self.axis_group.idClicked.connect(self._axis_changed)
        row = QHBoxLayout()
        self.pos_slider = QSlider(Qt.Orientation.Horizontal)
        self.pos_slider.setAccessibleName("断面の位置")
        self.pos_slider.setRange(0, 1000)
        self.pos_slider.valueChanged.connect(self._slider_moved)
        self.pos_slider.sliderReleased.connect(self._plane_settled)
        self.pos_spin = QDoubleSpinBox()
        self.pos_spin.setAccessibleName("断面の座標")
        self.pos_spin.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.pos_spin.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
        self.pos_spin.setKeyboardTracking(False)
        self.pos_spin.setFixedWidth(112)
        self.pos_spin.valueChanged.connect(self._spin_changed)
        row.addWidget(self.pos_slider, 1)
        row.addWidget(self.pos_spin)
        box.addLayout(row)

        # --- 表示
        col = self._section(col, "表示")
        root = self.panel.layout()
        col.setSpacing(6)
        self._mode(col, "slice", "スライス", "断面を色で表示します")
        box = self._mode(col, "cut", "カット", "断面から手前を切り取り、残った側の全体を色で表示します")
        self.flip_check = QCheckBox("反対側を残す")
        self.flip_check.toggled.connect(self._flip_changed)
        box.addWidget(self.flip_check)

        box = self._mode(col, "streams", "流線", "空気や水の流れる道すじを線で表示します")
        self.seed_combo = QComboBox()
        self.seed_combo.setAccessibleName("流線の出発点")
        self.seed_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.seed_combo.activated.connect(self._streams_changed)
        box.addWidget(self.seed_combo)
        self.seed_hint = QLabel("3D画面の見たい場所をクリックしてください", objectName="sub", wordWrap=True)
        box.addWidget(self.seed_hint)
        self.count_slider = self._slider(box, "本数", 10, 400, 80, self._streams_changed)
        self.spread_slider = self._slider(box, "範囲", 2, 100, 50, self._streams_changed)

        box = self._mode(col, "vectors", "ベクトル", "断面上の流れの向きを矢印で表示します")
        self.density_slider = self._slider(box, "細かさ", 10, 80, 30, self._vectors_changed)
        self.scale_slider = self._slider(box, "長さ", 3, 40, 10, self._vectors_changed)
        self.uniform_check = QCheckBox("長さをそろえる (向きだけ見る)")
        self.uniform_check.toggled.connect(self._vectors_changed)
        box.addWidget(self.uniform_check)

        box = self._mode(col, "lic", "SurfaceLIC", "流れの模様を面に描きます (油膜法のような表示)")
        row = self._segments(box)
        self.lic_group = QButtonGroup(self)
        for i, text in enumerate(("断面", "形状の表面")):
            b = QPushButton(text, checkable=True, checked=i == 0, objectName="segment")
            b.setAccessibleName(f"{text}に模様を描く")
            self.lic_group.addButton(b, i)
            row.addWidget(b)
        self.lic_group.idClicked.connect(self._lic_changed)

        # --- 形状
        box = self._section(root, "形状")
        self.colored_check = QCheckBox("色を付ける", checked=True)
        self.colored_check.toggled.connect(self._surface_changed)
        box.addWidget(self.colored_check)
        self.opacity_slider = self._slider(box, "濃さ", 5, 100, 100, self._surface_changed)
        self.outline_check = QCheckBox("計算領域の枠線")
        self.outline_check.setChecked(self.settings.value("outline", True, type=bool))
        self.view.outline = self.outline_check.isChecked()
        self.outline_check.toggled.connect(self._outline_toggled)
        box.addWidget(self.outline_check)
        self.parts_box = QVBoxLayout()
        self.parts_box.setSpacing(6)
        box.addLayout(self.parts_box)

        # --- 画面
        box = self._section(root, "画面")
        self.perspective_check = QCheckBox("パース (遠近感) をつける")
        self.perspective_check.setChecked(self.settings.value("perspective", False, type=bool))
        self.scene.set_perspective(self.perspective_check.isChecked())
        self.perspective_check.toggled.connect(self._perspective_toggled)
        box.addWidget(self.perspective_check)
        self.theme_combo = QComboBox()
        self.theme_combo.setAccessibleName("画面の色")
        for text, key in (("Windowsの設定に合わせる", "auto"), ("ライト", "light"), ("ダーク", "dark")):
            self.theme_combo.addItem(text, key)
        self.theme_combo.setCurrentIndex(max(0, self.theme_combo.findData(self.settings.value("theme", "auto"))))
        self.theme_combo.activated.connect(self._theme_changed)
        box.addWidget(self.theme_combo)

        # --- 条件
        box = self._section(root, "条件の受け渡し")
        self.conditions_button = QPushButton("条件を保存")
        self.conditions_button.setToolTip("いまの表示をファイルに保存し、同じ画像を作り直すコマンドをコピーします。\n"
                                          "保存したファイルをこの画面にドロップすると、同じ表示に戻ります")
        self.conditions_button.clicked.connect(self.save_conditions)
        box.addWidget(self.conditions_button)
        root.addStretch(1)
        for combo in self.panel.findChildren(QComboBox):
            combo.setMinimumHeight(32)

        scroll = QScrollArea(objectName="side")
        scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        scroll.setWidget(self.panel)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setFixedWidth(314)
        return scroll

    @staticmethod
    def _segments(box):
        """どれか1つを選ぶボタンの並び。1つの枠にまとめて見せる。"""
        frame = QFrame(objectName="segments")
        row = QHBoxLayout(frame)
        row.setContentsMargins(2, 2, 2, 2)
        row.setSpacing(2)
        box.addWidget(frame)
        return row

    @staticmethod
    def _section(col, title, first=False):
        """見出し付きの節。枠で囲まず、余白と細い罫線で区切る。"""
        if not first:
            col.addSpacing(16)
            rule = QFrame(objectName="rule")
            rule.setFixedHeight(1)
            col.addWidget(rule)
            col.addSpacing(16)
        col.addWidget(QLabel(title, objectName="heading"))
        col.addSpacing(8)
        box = QVBoxLayout()
        box.setSpacing(8)
        col.addLayout(box)
        return box

    def _mode(self, col, key, text, tip):
        """押すとONになる表示ボタン。ONの間だけ細かい設定を出す。"""
        button = QPushButton("　 " + text, checkable=True, objectName="mode")
        button.setAccessibleName(text)
        button.setToolTip(tip)
        col.addWidget(button)
        options = QWidget()
        box = QVBoxLayout(options)
        box.setContentsMargins(16, 6, 0, 10)
        box.setSpacing(8)
        options.hide()
        col.addWidget(options)
        setattr(self, f"{key}_button", button)

        def toggled(on):
            options.setVisible(on and box.count() > 0)
            setattr(self.view, key, on)
            self._mode_changed(key)
        button.toggled.connect(toggled)
        # 色だけに頼らず記号でもON/OFFを示す。_quiet で信号を止めても合うよう描画時に決める
        self.mode_buttons.append((button, options, box, text))
        return box

    def _sync_modes(self):
        for button, options, box, text in self.mode_buttons:
            on = button.isChecked()
            button.setText(("✓ " if on else "　 ") + text)
            options.setVisible(on and box.count() > 0)

    def _slider(self, box, text, lo, hi, value, slot):
        row = QHBoxLayout()
        name = QLabel(text)
        name.setFixedWidth(52)
        s = QSlider(Qt.Orientation.Horizontal)
        s.setAccessibleName(text)
        s.setRange(lo, hi)
        s.setValue(value)
        s.setTracking(False)
        s.valueChanged.connect(slot)
        row.addWidget(name)
        row.addWidget(s)
        box.addLayout(row)
        return s

    def _build_welcome(self):
        w = QWidget(objectName="welcome")
        grid = QGridLayout(w)
        col = QVBoxLayout()
        col.setSpacing(14)
        for text, name in (("解析結果を開く", "title"),
                           ("OpenFOAMのケースフォルダを、この画面にドラッグ＆ドロップしてください。", ""),
                           ("foamToVTK で変換した VTK フォルダや、.foam / .vtu / .vtm / .vtk / .series ファイルも開けます", "sub")):
            label = QLabel(text, objectName=name)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setWordWrap(True)
            label.setMinimumWidth(620)
            col.addWidget(label)
        row = QHBoxLayout()
        row.addStretch(1)
        for text, slot, name in (("フォルダを選ぶ", self.open_folder, "primary"),
                                 ("ファイルを選ぶ", self.open_dialog, "")):
            b = QPushButton(text, objectName=name)
            b.clicked.connect(slot)
            row.addWidget(b)
        row.addStretch(1)
        col.addLayout(row)
        grid.addLayout(col, 0, 0, Qt.AlignmentFlag.AlignCenter)
        return w

    def _set_enabled(self, on):
        self.panel.setEnabled(on)
        for b in self.top_buttons:
            b.setEnabled(on)

    # ------------------------------------------------------------ 共通

    @contextmanager
    def _busy(self):
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            yield
        finally:
            QApplication.restoreOverrideCursor()

    @contextmanager
    def _progress(self, name, megabytes=0):
        """読み込みの進み具合と中止ボタン。すぐ終わる場合は表示しない。"""
        dialog = QProgressDialog("", "読み込みを中止", 0, 1000, self)
        dialog.setWindowTitle(APP_NAME)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumWidth(380)
        dialog.setMinimumDuration(500)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        cancelled = []
        for signal in (dialog.canceled, dialog.rejected):  # ボタン、Esc、×のどれでも中止
            signal.connect(lambda: cancelled.append(1))
        start = time.perf_counter()
        last = 0.0
        if megabytes > 300:  # 最初の解析中は画面を更新できないので、先に出しておく
            dialog.setLabelText(f"{name} を読み込んでいます ({megabytes / 1000:.1f} GB)\nファイルの構造を確認中")
            dialog.show()

        def progress(fraction):
            nonlocal last
            now = time.perf_counter()
            if now - last > 0.05:
                last = now
                if fraction > 0:
                    dialog.setLabelText(f"{name} を読み込んでいます\n経過 {now - start:.0f} 秒")
                dialog.setValue(int(fraction * 1000))
                QApplication.processEvents()
            return not cancelled

        self._loading = True
        try:
            yield progress
        finally:
            self._loading = False
            shiboken6.delete(dialog)  # 破棄待ちで残すと、後から自動表示されて次の操作に割り込む

    def _error(self, text):
        self.play_button.setChecked(False)
        QMessageBox.warning(self, APP_NAME, str(text))

    # ------------------------------------------------------------ 見た目

    def _apply_theme(self):
        choice = self.theme_combo.currentData()
        dark = choice == "dark" or (choice == "auto" and QGuiApplication.styleHints().colorScheme()
                                    == Qt.ColorScheme.Dark)
        t = theme.DARK if dark else theme.LIGHT
        theme.Style.theme = t
        QApplication.instance().setPalette(theme.palette(t))
        self.setStyleSheet(theme.stylesheet(t))
        self._set_icons()
        self.scene.set_theme(theme.FIGURE)
        for a in (self.axes_actor.GetXAxisCaptionActor2D(), self.axes_actor.GetYAxisCaptionActor2D(),
                  self.axes_actor.GetZAxisCaptionActor2D()):
            p = a.GetCaptionTextProperty()
            p.SetColor(*theme.rgb(theme.FIGURE.text))
            p.ItalicOff()
            p.ShadowOff()
        if self.loader:
            self.render()

    def _set_icons(self):
        t = theme.Style.theme
        for button, name in self.icon_buttons:
            if name == "play" and button.isChecked():
                name = "stop"
            color = t.on_accent if button.objectName() == "primary" else t.text
            button.setIcon(theme.icon(name, color, t.subtext))
            button.setIconSize(QSize(18, 18))

    def _theme_changed(self, *_):
        self.settings.setValue("theme", self.theme_combo.currentData())
        self._apply_theme()

    def _toggle_panel(self):
        self._show_panel(self.side.isHidden())

    def _show_panel(self, on):
        self.side.setVisible(on)
        self.panel_button.setText("設定を隠す" if on else "設定を表示")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        narrow = self.width() < NARROW
        if narrow != self._was_narrow:
            self._was_narrow = narrow
            self.save_button.setVisible(not narrow)  # 「画像を撮る」は残す
            if self.loader:
                self._show_panel(not narrow)

    def render(self):
        self.window3d.Render()

    # ------------------------------------------------------------ 開く

    def open_dialog(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "解析結果を開く", self.settings.value("folder", ""),
            "解析結果 (*.foam controlDict *.series *.vtm *.vtu *.vtk);;すべてのファイル (*)")
        if path:
            self.open_path(path)

    def open_folder(self):
        path = QFileDialog.getExistingDirectory(self, "OpenFOAMのケース、またはVTKフォルダを選ぶ", self.settings.value("folder", ""))
        if path:
            self.open_path(path)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        path = event.mimeData().urls()[0].toLocalFile()
        QTimer.singleShot(0, lambda: self.open_path(path))  # エクスプローラーを待たせない

    def open_conditions(self):
        path, _ = QFileDialog.getOpenFileName(self, "保存した条件を開く", self.settings.value("folder", ""), "条件 (*.json)")
        if path:
            self.open_path(path)

    def open_path(self, path):
        if self._loading:
            return False
        if api.is_saved(path):
            return self._open_saved(path)
        return self._open_result(path)

    def _open_saved(self, path):
        """CLIの要求か実行結果を開き、同じ表示にする。"""
        try:
            params, base, record = api.read_parameters(path)
            plan = api.check(params, base)
        except api.IntakeError as e:
            self._error(f"条件を読めません。\n{e.message}\n{e.hint}")
            return False
        except api.Stop as e:
            self._error("条件を読めません。\n" + "\n".join(f"{i.message}\n　{i.hint}" for i in e.issues[:5]))
            return False
        except (OSError, LoadError) as e:
            self._error(f"条件を読めません。\n{e}")
            return False
        images = plan.params.get("images", [])
        image = images[0] if images else None
        if len(images) > 1:
            names = [i["name"] for i in images]
            name, ok = QInputDialog.getItem(self, APP_NAME, "表示する画像", names, 0, False)
            if not ok:
                return False
            image = images[names.index(name)]
        if not self._open_result(plan.params["case"], plan.step.time):
            return False
        self._units.update(plan.units)
        self.view.velocity_unit = self._units.get(self.view.velocity, "")
        self.kept_metrics = plan.params.get("metrics", [])
        self._pick_field()
        if image:
            try:
                full = resolve(image, self.loader.get(self.step), dict(self.fields)[image["field"]], self.view.length_unit)
            except BadImage as e:
                self._error(f"保存された表示にできないため、最初の表示にしました。\n{e.message}\n{e.hint}")
                return False
            self.image_name = image["name"]
            with self._busy():
                self._apply_image(full)
        self.scene.update_colors()
        self.render()
        if text := handover.summary(record):
            QMessageBox.information(self, "実行の記録", text)
        return True

    def _apply_image(self, image):
        """要求の image を、画面の部品と表示に反映する。resolve() 済みであること。"""
        v, scene = self.view, self.scene
        quiet = self._quiet
        self.field_combo.setCurrentIndex(self.field_combo.findData(image["field"]))
        self.component_combo.setCurrentIndex(("magnitude", "x", "y", "z").index(image.get("component", "magnitude")))
        self._pick_field()
        v.axis = "xyz".index(image["section"]["axis"])
        self.axis_group.button(v.axis).setChecked(True)
        v.position = image["section"]["position"]["value"]
        position = v.position
        self._sync_position()
        v.flip = image["keep_side"] == "negative"
        quiet(self.flip_check, self.flip_check.setChecked, v.flip)
        streams, vectors, seed = image["streams"], image["vectors"], image["streams"]["seed"]
        v.seed, v.seed_point = "section", None
        if isinstance(seed, dict):
            v.seed = seed.get("patch", "point")
            v.seed_point = tuple(seed["point"]) if "point" in seed else None
        self.seed_combo.setCurrentIndex(self.seed_combo.findData(v.seed))
        self.seed_hint.setVisible(v.seed == "point")
        for widget, value in ((self.count_slider, streams["count"]), (self.spread_slider, round(streams["spread"] * 100)),
                              (self.density_slider, vectors["density"]), (self.scale_slider, round(vectors["scale"] * 10)),
                              (self.opacity_slider, round(image["surface_opacity"] * 100))):
            quiet(widget, widget.setValue, value)
        for widget, on in ((self.uniform_check, vectors["uniform"]), (self.colored_check, image["surface_colored"]),
                           (self.outline_check, image["outline"]), (self.perspective_check, image["perspective"]),
                           (self.lic_group.button(int(image["lic_on"] == "surface")), True)):
            quiet(widget, widget.setChecked, on)
        self._before_cut = None
        for name, check in self.part_checks.items():
            quiet(check, check.setChecked, name in image["parts"])
            scene.part_actors[name].SetVisibility(name in image["parts"])
        for key in handover.SHOWS:
            button = getattr(self, f"{key}_button")
            quiet(button, button.setChecked, key in image["show"])
            setattr(v, key, key in image["show"])
        self._sync_modes()
        self.palette_combo.setCurrentIndex(self.palette_combo.findData(image["palette"]))
        v.palette = image["palette"]
        self._read_controls()
        # つまみの刻みで丸めず、保存された値のまま描く
        v.position, v.seed_spread, v.arrow_scale = position, streams["spread"], vectors["scale"]
        v.surface_opacity, v.outline = image["surface_opacity"], image["outline"]
        scene.outline_actor.SetVisibility(v.outline)
        camera = scene.renderer.GetActiveCamera()
        if isinstance(image["view"], str):
            scene.set_perspective(False)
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
        colors = image["color_range"]
        v.vmin, v.vmax = scene.auto_range() if colors == "auto" else (colors["min"], colors["max"])
        scene.update_all()
        self._set_range(v.vmin, v.vmax)

    def save_conditions(self):
        if not self.loader or self._loading:
            return
        folder = api.enclosing_case(self.home)
        start = (folder.parent if folder else self.home) / f"{self.loader.case.name}_{self.view.field}.json"
        path, _ = QFileDialog.getSaveFileName(self, "条件を保存", str(start), "条件 (*.json)")
        if not path:
            return
        try:
            command = handover.save(self, path)
        except OSError as e:
            self._error(f"条件を保存できませんでした。\n{e}")
            return
        QApplication.clipboard().setText(command)
        self.case_label.setText(f"✓ 条件を保存し、再実行のコマンドをコピーしました: {Path(path).name}")
        self.notice_timer.start()

    def _open_result(self, path, at=None):
        self.play_button.setChecked(False)
        try:
            case = discover(path)
            loader = Loader(case)
            step = len(case.steps) - 1  # 定常計算の答えは最後の時刻
            if at is not None:
                step = min(range(len(case.steps)), key=lambda i: abs(case.steps[i].time - at))
            with self._progress(case.name, case.steps[step].megabytes()) as progress:
                frame = loader.get(step, progress)
                fields = fields_of(frame)
                if not fields:
                    raise LoadError("表示できる結果 (圧力や流速など) が入っていません。\n"
                                    "計算結果の時刻が含まれているか確認してください。")
        except LoadCancelled:
            return False  # 直前の結果をそのまま表示し続ける
        except LoadError as e:
            self._error(e)
            return False
        except (OSError, MemoryError) as e:
            self._error(f"読み込めませんでした。\n{e}")
            return False
        folder = Path(path)
        self.settings.setValue("folder", str(folder if folder.is_dir() else folder.parent))
        self.loader, self.step, self.fields = loader, step, fields
        self._units = defaults.units_of(case)
        self.view.length_unit = defaults.length_unit_of(case)
        self.view.case = case.name
        self.home = home_of(path)
        self.source = Path(path).resolve()
        self.image_name, self.kept_metrics = "view", []
        self._show_case_name()
        self.case_label.setToolTip(str(path))
        self.setWindowTitle(f"{case.name} - {APP_NAME}")
        self._start_case(frame)
        return True

    def _start_case(self, frame):
        v, scene = self.view, self.scene
        with self._busy():
            scene.set_frame(frame)
            v.velocity = defaults.velocity_of(self.fields)
            v.velocity_unit = self._units.get(v.velocity, "")
            v.seed_point = None
            v.flip = False
            for w in (self.flip_check,):
                self._quiet(w, w.setChecked, False)

            self.field_combo.clear()
            for name, _ in self.fields:
                self.field_combo.addItem(label_of(name), name)
            if v.velocity:
                self.field_combo.setCurrentIndex(self.field_combo.findData(v.velocity))
            self.component_combo.setCurrentIndex(0)
            for b in (self.streams_button, self.vectors_button, self.lic_button):
                b.setEnabled(bool(v.velocity))

            self.seed_combo.clear()
            self.seed_combo.addItem("断面から流す", "section")
            self.seed_combo.addItem("クリックした場所から流す", "point")
            for p in frame.parts:
                self.seed_combo.addItem(f"面「{p.name}」から流す", p.name)
            v.seed = "section"
            self.seed_hint.hide()
            focus = scene.focus_bounds()
            self._quiet(self.spread_slider, self.spread_slider.setValue,
                        round(defaults.spread_of(scene.bounds, focus) * 100))

            self._fill_parts(frame)

            count = len(self.loader.case.steps)
            self.time_box.setVisible(count > 1)
            self.time_slider.blockSignals(True)
            self.time_slider.setRange(0, count - 1)
            self.time_slider.setValue(self.step)
            self.time_slider.blockSignals(False)
            self._show_time(self.step)
            self._sync_time()

            flat = defaults.is_flat(scene.bounds)
            v.axis = defaults.axis_of(scene.bounds)
            self.axis_group.button(v.axis).setChecked(True)
            v.position = float(focus[v.axis].mean())
            self._sync_position()

            for b in (self.slice_button, self.cut_button, self.streams_button,
                      self.vectors_button, self.lic_button):
                self._quiet(b, b.setChecked, False)
            self._quiet(self.opacity_slider, self.opacity_slider.setValue, 25 if scene.is_enclosed() else 100)
            self._read_controls()
            for key in ("slice", "cut", "streams", "vectors", "lic"):
                setattr(v, key, False)
            self._pick_field()
            self._set_enabled(True)
            self._show_panel(self.width() >= NARROW)
            self.stack.setCurrentWidget(self.vtk)
            if not self.axes.GetEnabled():
                self.interactor.Initialize()
                self.axes.EnabledOn()
                self.axes.InteractiveOff()
            scene.update_all()
            self._set_range(*scene.auto_range())
            self.slice_button.setChecked(True)
            self._sync_modes()
            scene.look(f"+{'xyz'[v.axis]}" if flat else "iso")
        self.render()

    @staticmethod
    def _quiet(widget, setter, value):
        widget.blockSignals(True)
        setter(value)
        widget.blockSignals(False)

    def _show_cut_faces(self, on):
        """カットの間は、残った側の外枠も出して、領域全体を色で見せる。"""
        slider = self.opacity_slider
        if on:
            hidden = [p.name for p in self.loader.get(self.step).parts
                      if p.outer and not self.part_checks[p.name].isChecked()]
            self._before_cut = hidden, slider.value()
            self._quiet(slider, slider.setValue, 100)
        elif self._before_cut:
            hidden, opacity = self._before_cut
            self._before_cut = None
            if slider.value() == 100:
                self._quiet(slider, slider.setValue, opacity)
        else:
            return
        for name in hidden:
            check = self.part_checks[name]
            self._quiet(check, check.setChecked, on)
            self.scene.part_actors[name].SetVisibility(on)
        self._read_controls()

    def _fill_parts(self, frame):
        self._before_cut = None
        self.part_checks = {}
        while item := self.parts_box.takeAt(0):
            item.widget().deleteLater()
        for p in frame.parts:
            c = QCheckBox(p.name)
            c.setChecked(p.visible)
            c.toggled.connect(lambda on, n=p.name: self._part_toggled(n, on))
            self.parts_box.addWidget(c)
            self.part_checks[p.name] = c
            self.scene.part_actors[p.name].SetVisibility(p.visible)

    def _part_toggled(self, name, on):
        self.scene.part_actors[name].SetVisibility(on)
        self.render()

    # ------------------------------------------------------------ 時刻

    def _show_time(self, index):
        steps = self.loader.case.steps
        self.time_label.setText(f"時刻 {steps[index].time:g}　({index + 1}/{len(steps)})")

    def _time_changed(self, index):
        if self._loading:
            return
        self._show_time(index)
        try:
            step = self.loader.case.steps[index]
            size = 0 if self.loader.is_cached(index) else step.megabytes()
            with self._progress(f"時刻 {step.time:g}", size) as progress:
                frame = self.loader.get(index, progress)
            missing = {self.view.field, self.view.velocity} - {""} - {n for n, _ in fields_of(frame)}
            if missing:
                raise LoadError(f"時刻 {step.time:g} には「{'、'.join(sorted(missing))}」の結果がありません。")
            with self._busy():
                self.step = index
                self._sync_time()
                # 部品の表示/非表示はユーザーの選択を引き継ぐ
                chosen = {n: bool(a.GetVisibility()) for n, a in self.scene.part_actors.items()}
                for p in frame.parts:
                    p.visible = chosen.get(p.name, p.visible)
                self.scene.set_frame(frame)
                self.scene.update_all()
        except (LoadError, OSError, MemoryError) as e:
            self._quiet(self.time_slider, self.time_slider.setValue, self.step)
            self._show_time(self.step)
            self.play_button.setChecked(False)
            if not isinstance(e, LoadCancelled):
                self._error(e)
            return
        self._show_clipping()
        self.render()

    def _sync_time(self):
        steps = self.loader.case.steps
        single = len(steps) == 1 and steps[0].time == 0  # 時刻が記録されていない単体ファイル
        self.view.time = "" if single else f"{steps[self.step].time:g}"

    def _play_toggled(self, on):
        self.play_button.setText("停止" if on else "再生")
        self._set_icons()
        self.play_timer.start() if on else self.play_timer.stop()

    def _play_next(self):
        if self._loading:
            return
        count = len(self.loader.case.steps)
        self.time_slider.setValue((self.step + 1) % count)

    # ------------------------------------------------------------ 量と色

    def _pick_field(self):
        v = self.view
        v.field = self.field_combo.currentData()
        is_vector = dict(self.fields)[v.field] == 3
        self.component_combo.setVisible(is_vector)
        v.component = self.component_combo.currentIndex() - 1 if is_vector else -1
        v.title = defaults.title_of(v.field, v.component, is_vector)
        v.unit = self._units.get(v.field, "")
        self.unit_edit.setText(v.unit)
        self._show_unit_note()

    def _show_unit_note(self):
        name = self.view.field
        note = ""
        if not self.view.unit:
            note = ("単位はファイルに記録されていません。非圧縮の計算では、密度で割った値 (m²/s²) の場合があります。"
                    if name in DENSITY_DIVIDED else "単位はファイルに記録されていません。")
        elif name in DENSITY_DIVIDED and self.view.unit == "m²/s²":
            note = "密度で割った値です。密度 (kg/m³) を掛けるとPaになります。"
        self.unit_note.setText(note)
        self.unit_note.setVisible(bool(note))

    def _unit_edited(self):
        unit = self.unit_edit.text().strip()
        if unit == self.view.unit:
            return
        self.view.unit = self._units[self.view.field] = unit
        if self.view.field == self.view.velocity:
            self.view.velocity_unit = unit
        self._show_unit_note()
        self.scene.update_colors()
        self.render()

    def _field_changed(self, *_):
        self._pick_field()
        self.scene.update_vectors()
        self._auto_range(False)

    def _palette_changed(self, *_):
        self.view.palette = self.palette_combo.currentData()
        self.settings.setValue("palette", self.view.palette)
        self.scene.update_colors()
        self._show_clipping()
        self.render()

    def _outline_toggled(self, on):
        self.view.outline = on
        self.settings.setValue("outline", on)
        self.scene.outline_actor.SetVisibility(on)
        self.render()

    def _perspective_toggled(self, on):
        self.settings.setValue("perspective", on)
        self.scene.set_perspective(on)
        self._camera_settled()
        self.render()

    def _auto_range(self, visible_only):
        self._set_range(*self.scene.auto_range(visible_only))
        self.render()

    def _set_range(self, lo, hi):
        self.view.vmin, self.view.vmax = lo, hi
        self.min_edit.setText(f"{lo:.5g}")
        self.max_edit.setText(f"{hi:.5g}")
        self._show_range_error("")
        self.scene.update_colors()
        self._show_clipping()

    def _show_clipping(self):
        below, above = self.scene.is_clipped
        parts = ([f"下限未満は{self.view.below[0]}"] if below else []) \
            + ([f"上限超えは{ABOVE[0]}"] if above else [])
        self.clip_note.setText("⚠ 範囲外の値があります (" + "、".join(parts) + ")" if parts else "")
        self.clip_note.setVisible(bool(parts))

    def _show_range_error(self, text):
        self.range_error.setText(f"✕ {text}" if text else "")
        self.range_error.setVisible(bool(text))
        for e in (self.min_edit, self.max_edit):
            e.setProperty("bad", bool(text))
            e.style().unpolish(e)
            e.style().polish(e)

    def _range_edited(self):
        try:
            lo, hi = float(self.min_edit.text()), float(self.max_edit.text())
            if not (math.isfinite(lo) and math.isfinite(hi)):
                raise ValueError
        except ValueError:
            self._show_range_error("数値で入力してください。例: 0 ～ 20、1e-3 ～ 1e-2")
            return
        if lo >= hi:
            self._show_range_error(f"下限は上限より小さくしてください。例: {min(lo, hi):.5g} ～ {max(lo, hi) or 1:.5g}")
            return
        if f"{lo:.5g}" == f"{self.view.vmin:.5g}" and f"{hi:.5g}" == f"{self.view.vmax:.5g}":
            self._show_range_error("")
            return
        self._set_range(lo, hi)
        self.render()

    # ------------------------------------------------------------ 断面

    def _sync_position(self):
        """設定値からスライダーと数値欄を合わせる。"""
        lo, hi = self.scene.bounds[self.view.axis]
        self._quiet(self.pos_slider, self.pos_slider.setValue,
                    round((self.view.position - lo) / (hi - lo) * 1000))
        self.pos_spin.blockSignals(True)
        digits = defaults.digits_of(lo, hi)
        self.view.digits = digits
        self.pos_spin.setDecimals(digits)
        self.pos_spin.setSuffix(f" {self.view.length_unit}" if self.view.length_unit else "")
        self.pos_spin.setRange(lo, hi)
        self.pos_spin.setValue(self.view.position)
        self.pos_spin.blockSignals(False)

    def _axis_changed(self, axis):
        self.view.axis = axis
        self.view.position = float(self.scene.focus_bounds()[axis].mean())
        self._sync_position()
        with self._busy():
            self.scene.update_plane()
            self._plane_settled()

    def _slider_moved(self, value):
        lo, hi = self.scene.bounds[self.view.axis]
        self.view.position = lo + (hi - lo) * value / 1000
        self._quiet(self.pos_spin, self.pos_spin.setValue, self.view.position)
        if self.pos_slider.isSliderDown() and self._section_ms > 400:
            return  # 重いデータでは、つまみを離したときだけ計算する
        self._update_plane()
        if not self.pos_slider.isSliderDown():
            self._plane_settled()

    def _spin_changed(self, value):
        self.view.position = value
        self._sync_position()
        self._update_plane()
        self._plane_settled()

    def _update_plane(self):
        start = time.perf_counter()
        self.scene.update_plane()
        self.render()
        self._section_ms = (time.perf_counter() - start) * 1000

    def _plane_settled(self):
        if self._section_ms > 400:
            self._update_plane()
        if self.view.streams and self.view.seed == "section":
            with self._busy():
                self.scene.update_streams()
        self.render()

    # ------------------------------------------------------------ 表示の切り替え

    def _mode_changed(self, key):
        self._sync_modes()
        if not self.loader:
            return
        with self._busy():
            if key == "cut":
                self._show_cut_faces(self.view.cut)
            if key == "streams":
                self.scene.update_streams()
            else:
                self.scene.update_section()
            if key in ("cut", "lic"):
                self.scene.update_surfaces()
        self.render()

    def _read_controls(self):
        v = self.view
        v.seed_count = self.count_slider.value()
        v.seed_spread = self.spread_slider.value() / 100
        v.arrow_density = self.density_slider.value()
        v.arrow_scale = self.scale_slider.value() / 10
        v.arrow_uniform = self.uniform_check.isChecked()
        v.surface_colored = self.colored_check.isChecked()
        v.surface_opacity = self.opacity_slider.value() / 100
        v.lic_on_surface = self.lic_group.checkedId() == 1

    def _flip_changed(self, on):
        self.view.flip = on
        self.scene.update_plane()
        self.render()

    def _streams_changed(self, *_):
        self._read_controls()
        self.view.seed = self.seed_combo.currentData()
        self.seed_hint.setVisible(self.view.seed == "point")
        with self._busy():
            self.scene.update_streams()
        self.render()

    def _vectors_changed(self, *_):
        self._read_controls()
        self.scene.update_vectors()
        self.render()

    def _lic_changed(self, *_):
        self._read_controls()
        self._mode_changed("lic")

    def _surface_changed(self, *_):
        self._read_controls()
        self.scene.update_surfaces()
        self.render()

    # ------------------------------------------------------------ 3D操作

    def _camera_settled(self):
        if self.view.vectors:  # 拡大すると矢印も細かくする
            self.scene.update_vectors()
            self.render()

    def _clicked(self, x, y):
        if not (self.view.streams and self.view.seed == "point"):
            return
        picker = vtkCellPicker()
        picker.SetTolerance(0.002)
        picker.PickFromListOn()
        for a in (self.scene.section_actor, *self.scene.part_actors.values()):
            if a.GetVisibility():
                picker.AddPickList(a)
        if not picker.Pick(x, y, 0, self.scene.renderer):
            return
        self.view.seed_point = picker.GetPickPosition()
        with self._busy():
            self.scene.update_streams()
        self.render()

    def _look(self, key):
        if key != "iso":
            first = "+" if key == "z" else "-"  # Yは手前(-Y)から、Zは上から見るのが自然
            other = "-" if first == "+" else "+"
            key = (other if self._last_look == first + key else first) + key
        self._last_look = key
        self.scene.look(key)
        self._camera_settled()
        self.render()

    # ------------------------------------------------------------ 画像

    def save_image(self):
        if not self.loader:
            return
        name = f"{self.loader.case.name}_{self.view.field}.png"
        start = str(self.home / name)
        path, _ = QFileDialog.getSaveFileName(self, "画像を保存", start, "PNG画像 (*.png)")
        if path:
            try:
                self.scene.save_png(path)
            except OSError as e:
                self._error(e)

    def eventFilter(self, obj, event):
        """入力欄にいても、文字を選んでいなければ、Ctrl+Cで画像を撮る。"""
        if event.type() == QEvent.Type.KeyPress and event.matches(QKeySequence.StandardKey.Copy):
            edit = obj.lineEdit() if isinstance(obj, QDoubleSpinBox) else obj
            if not edit.hasSelectedText():
                if not event.isAutoRepeat():
                    self.take_image()
                return True
        return super().eventFilter(obj, event)

    def _show_case_name(self):
        self.notice_timer.stop()
        self.case_label.setText(self.loader.case.name if self.loader else "")

    def take_image(self):
        """開いた結果と同じ場所に保存し、クリップボードにも入れる。"""
        if not self.loader or self._loading:
            return
        self.render()
        self.copy_image()
        path = image_path(self.home, self.loader.case.name, self.view.title, datetime.now())
        try:
            self.scene.save_png(path)
        except OSError:
            self._error(f"画像を保存できませんでした。この場所に書き込めるか確認してください。\n{path.parent}\n\n"
                        "コピーはできているので、報告書にそのまま貼れます。別の場所には「名前を付けて保存」で保存できます。")
            return
        self.case_label.setText(f"✓ 保存してコピーしました: {path.name}")
        self.notice_timer.start()

    def copy_image(self):
        from vtkmodules.util.numpy_support import vtk_to_numpy
        from vtkmodules.vtkRenderingCore import vtkWindowToImageFilter
        grab = vtkWindowToImageFilter()
        grab.SetInput(self.window3d)
        grab.ReadFrontBufferOff()
        grab.Update()
        image = grab.GetOutput()
        w, h, _ = image.GetDimensions()
        pixels = vtk_to_numpy(image.GetPointData().GetScalars()).reshape(h, w, 3)[::-1].tobytes()
        QApplication.clipboard().setImage(QImage(pixels, w, h, 3 * w, QImage.Format.Format_RGB888).copy())

    def closeEvent(self, event):
        self.play_timer.stop()
        self.vtk.Finalize()
        super().closeEvent(event)
