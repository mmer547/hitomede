"""画面の色。役割名で一元管理する (解析結果の色は scene.py)。"""
from __future__ import annotations

from dataclasses import dataclass, replace

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette, QPen, QPixmap
from PySide6.QtWidgets import QProxyStyle, QStyle


@dataclass(frozen=True)
class Theme:
    background: str
    panel: str
    text: str
    subtext: str
    rule: str      # 飾りの罫線
    border: str    # 入力欄やボタンの境界 (パネルに対して3:1以上)
    accent: str
    on_accent: str
    selected: str  # 選択中の淡い塗り
    warning: str
    error: str


LIGHT = Theme("#F5F7FA", "#FFFFFF", "#17202D", "#566476", "#DCE2EA", "#7A8797",
              "#0067C5", "#FFFFFF", "#E6F0FA", "#895300", "#B42318")
DARK = Theme("#101419", "#191F27", "#E6EDF3", "#A0ADBD", "#303945", "#728195",
             "#58A6FF", "#101419", "#1B2F47", "#E3B341", "#FF6B6B")
# 3D表示は報告書に載せるので、画面の色によらず白地にする
FIGURE = replace(LIGHT, background="#FFFFFF")


def rgb(color: str) -> tuple[float, float, float]:
    return tuple(int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))


def contrast(a: str, b: str) -> float:
    def luminance(color):
        c = [x / 12.92 if x <= .04045 else ((x + .055) / 1.055) ** 2.4 for x in rgb(color)]
        return .2126 * c[0] + .7152 * c[1] + .0722 * c[2]
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + .05) / (lo + .05)


# ボタンの絵。18x18の座標に置いた折れ線
ICONS = {
    "open": [[(2, 14.5), (2, 4), (7, 4), (8.5, 6.5), (16, 6.5), (16, 14.5), (2, 14.5)]],
    "camera": [[(2, 6), (5.5, 6), (7, 3.5), (11, 3.5), (12.5, 6), (16, 6), (16, 14.5), (2, 14.5), (2, 6)]],
    "save": [[(9, 3), (9, 11)], [(5.5, 8), (9, 11.5), (12.5, 8)], [(3, 12), (3, 15), (15, 15), (15, 12)]],
    "fit": [[(3, 7), (3, 3), (7, 3)], [(11, 3), (15, 3), (15, 7)], [(15, 11), (15, 15), (11, 15)],
            [(7, 15), (3, 15), (3, 11)]],
    "panel": [[(2, 3.5), (16, 3.5), (16, 14.5), (2, 14.5), (2, 3.5)], [(7, 3.5), (7, 14.5)]],
    "play": [[(5.5, 3.5), (14, 9), (5.5, 14.5), (5.5, 3.5)]],
    "stop": [[(4.5, 4.5), (13.5, 4.5), (13.5, 13.5), (4.5, 13.5), (4.5, 4.5)]],
}


def icon(name: str, color: str, disabled: str) -> QIcon:
    result = QIcon()
    for mode, c in ((QIcon.Mode.Normal, color), (QIcon.Mode.Disabled, disabled)):
        image = QPixmap(54, 54)  # 表示倍率を上げてもぼやけないよう3倍で描く
        image.setDevicePixelRatio(3)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(c), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        for line in ICONS[name]:
            painter.drawPolyline([QPointF(*p) for p in line])
        if name == "camera":
            painter.drawEllipse(QPointF(9, 10), 2.6, 2.6)
        painter.end()
        result.addPixmap(image, mode)
    return result


class Style(QProxyStyle):
    """Fusionのチェック枠と選択欄は、ダークで背景に埋もれるため、境界色を指定して描く。"""
    theme = LIGHT

    def __init__(self):
        super().__init__("Fusion")

    def drawComplexControl(self, control, option, painter, widget=None):
        if control != QStyle.ComplexControl.CC_ComboBox:
            return super().drawComplexControl(control, option, painter, widget)
        t, state = self.theme, option.state
        enabled = bool(state & QStyle.StateFlag.State_Enabled)
        focus = bool(state & QStyle.StateFlag.State_HasFocus)
        hover = enabled and bool(state & QStyle.StateFlag.State_MouseOver)
        inset = 1 if focus else .5
        r = QRectF(option.rect).adjusted(inset, inset, -inset, -inset)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(t.accent if focus else t.border if enabled else t.rule), 2 if focus else 1))
        painter.setBrush(QColor(t.background if hover else t.panel))
        painter.drawRoundedRect(r, 6, 6)
        painter.setPen(QPen(QColor(t.text if enabled else t.subtext), 1.6, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        x, y = r.right() - 13, r.center().y()
        painter.drawPolyline([QPointF(x - 4, y - 2), QPointF(x, y + 2), QPointF(x + 4, y - 2)])
        painter.restore()

    def drawPrimitive(self, element, option, painter, widget=None):
        if element != QStyle.PrimitiveElement.PE_IndicatorCheckBox:
            return super().drawPrimitive(element, option, painter, widget)
        t, state = self.theme, option.state
        on = bool(state & QStyle.StateFlag.State_On)
        enabled = bool(state & QStyle.StateFlag.State_Enabled)
        r = QRectF(option.rect).adjusted(.5, .5, -.5, -.5)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        edge = (t.accent if on or state & QStyle.StateFlag.State_HasFocus else t.border) if enabled else t.rule
        painter.setPen(QPen(QColor(edge), 1))
        painter.setBrush(QColor((t.accent if enabled else t.rule) if on else t.panel))
        painter.drawRoundedRect(r, 3, 3)
        if on:
            painter.setPen(QPen(QColor(t.on_accent), 1.8))
            p = [QPointF(r.x() + r.width() * x, r.y() + r.height() * y)
                 for x, y in ((.22, .52), (.42, .72), (.80, .28))]
            painter.drawPolyline(p)
        painter.restore()


def palette(t: Theme) -> QPalette:
    p = QPalette()
    R, G = QPalette.ColorRole, QPalette.ColorGroup
    for role, color in ((R.Window, t.panel), (R.WindowText, t.text), (R.Base, t.panel), (R.Text, t.text),
                        (R.AlternateBase, t.background), (R.Button, t.panel), (R.ButtonText, t.text),
                        (R.ToolTipBase, t.panel), (R.ToolTipText, t.text), (R.PlaceholderText, t.subtext),
                        (R.Highlight, t.accent), (R.HighlightedText, t.on_accent), (R.Accent, t.accent),
                        (R.Mid, t.border), (R.Dark, t.border), (R.Light, t.panel)):
        p.setColor(role, QColor(color))
    for role in (R.WindowText, R.Text, R.ButtonText):
        p.setColor(G.Disabled, role, QColor(t.subtext))
    return p


def stylesheet(t: Theme) -> str:
    accent = QColor(t.accent)  # 主操作に触れたとき、押したときの色。文字との明暗差が広がる向きに変える
    hover, pressed = (accent.lighter(k).name() if t is DARK else accent.darker(k).name() for k in (112, 125))
    return f"""
* {{ font-family: "Yu Gothic UI", "Meiryo UI", "Noto Sans JP", sans-serif; font-size: 10.5pt; color: {t.text}; }}
QMainWindow, #welcome {{ background: {t.background}; }}
#topbar, #timebar, #panel, QScrollArea {{ background: {t.panel}; border: none; }}
#topbar {{ border-bottom: 1px solid {t.rule}; }}
#timebar {{ border-top: 1px solid {t.rule}; }}
#side {{ background: {t.panel}; border: none; border-right: 1px solid {t.rule}; }}
#rule {{ background: {t.rule}; border: none; }}
#heading {{ font-size: 12pt; font-weight: 600; }}
#casename {{ font-size: 12pt; font-weight: 600; }}
#title {{ font-size: 18pt; font-weight: 600; }}
#sub {{ color: {t.subtext}; }}
#warning {{ color: {t.warning}; }}
#error {{ color: {t.error}; }}
QPushButton {{ background: {t.panel}; border: 1px solid {t.border}; border-radius: 6px; padding: 5px 11px;
    min-height: 20px; }}
QPushButton:hover {{ background: {t.background}; border-color: {t.accent}; }}
QPushButton:pressed {{ background: {t.selected}; border-color: {t.accent}; }}
QPushButton:checked {{ background: {t.selected}; border: 1px solid {t.accent}; color: {t.accent}; font-weight: 600; }}
QPushButton:disabled {{ color: {t.subtext}; border-color: {t.rule}; }}
QPushButton:focus {{ border: 2px solid {t.accent}; padding: 4px 10px; }}
QPushButton#mode {{ text-align: left; padding: 7px 10px; }}
QPushButton#mode:focus {{ padding: 6px 9px; }}
QPushButton#primary {{ background: {t.accent}; color: {t.on_accent}; border: 1px solid {t.accent}; font-weight: 600; }}
QPushButton#primary:hover {{ background: {hover}; border-color: {hover}; }}
QPushButton#primary:pressed {{ background: {pressed}; border-color: {pressed}; }}
QPushButton#primary:disabled {{ background: {t.rule}; color: {t.subtext}; border-color: {t.rule}; }}
QPushButton#primary:focus {{ border: 2px solid {t.text}; }}
#segments {{ background: {t.background}; border: 1px solid {t.border}; border-radius: 6px; }}
QPushButton#segment {{ background: transparent; border: 1px solid transparent; border-radius: 4px; padding: 3px 9px; }}
QPushButton#segment:hover {{ background: {t.panel}; }}
QPushButton#segment:checked {{ background: {t.selected}; border: 1px solid {t.accent}; }}
QPushButton#segment:focus {{ border: 2px solid {t.accent}; padding: 2px 8px; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {t.border}; border-radius: 3px; min-height: 32px; }}
QScrollBar::handle:vertical:hover {{ background: {t.subtext}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QMenu {{ background: {t.panel}; border: 1px solid {t.border}; padding: 4px; }}
QMenu::item {{ padding: 6px 20px 6px 12px; border-radius: 4px; }}
QMenu::item:selected {{ background: {t.selected}; }}
QLineEdit, QDoubleSpinBox {{ background: {t.panel}; border: 1px solid {t.border}; border-radius: 6px; padding: 4px 6px;
    min-height: 20px;
    selection-background-color: {t.accent}; selection-color: {t.on_accent}; }}
QComboBox QAbstractItemView {{ background: {t.panel}; selection-background-color: {t.selected}; selection-color: {t.text}; }}
QLineEdit:focus, QDoubleSpinBox:focus {{ border: 2px solid {t.accent}; padding: 3px 5px; }}
QLineEdit[bad="true"] {{ border: 2px solid {t.error}; padding: 3px 5px; }}
QSlider {{ min-height: 22px; }}
QSlider::groove:horizontal {{ height: 4px; border-radius: 2px; background: {t.border}; }}
QSlider::sub-page:horizontal {{ height: 4px; border-radius: 2px; background: {t.accent}; }}
QSlider::handle:horizontal {{ width: 14px; margin: -6px 0; border-radius: 8px; background: {t.panel}; border: 2px solid {t.accent}; }}
QSlider::handle:horizontal:hover {{ background: {t.selected}; }}
QSlider::handle:horizontal:focus {{ background: {t.accent}; }}
QSlider:disabled {{ color: {t.subtext}; }}
QCheckBox:focus {{ color: {t.accent}; }}
QToolTip {{ background: {t.panel}; color: {t.text}; border: 1px solid {t.border}; }}
"""
