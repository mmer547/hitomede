"""画面と図の色の定義。Qtに依存しない (画面なしのCLIでも使う)。"""
from __future__ import annotations

from dataclasses import dataclass, replace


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
