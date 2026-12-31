"""結果を開いたときの初期設定と、量の名前・単位。画面とCLIで同じものを使う。"""
from __future__ import annotations

import numpy as np

from .data import Case

LABELS = {
    "p": "圧力", "p_rgh": "圧力 (静水圧を除く)", "U": "流速", "T": "温度", "rho": "密度",
    "k": "乱流エネルギー", "epsilon": "乱流散逸率", "omega": "比散逸率", "nut": "乱流粘性",
    "nuTilda": "修正乱流粘性", "alphat": "乱流熱拡散", "wallShearStress": "壁面せん断応力",
    "yPlus": "y+", "vorticity": "渦度", "Q": "Q値", "phi": "流量", "Cp": "圧力係数",
    "UMean": "平均流速", "pMean": "平均圧力", "alpha.water": "水の割合", "total(p)": "全圧", "Ma": "マッハ数",
}
# OpenFOAMの結果はSI単位系なので、単位の記録がなくても、次元が決まっている量だけ補う。
# 圧力や壁面せん断応力はソルバーによって密度で割った値になるため、推測しない。
FOAM_UNITS = {"U": "m/s", "UMean": "m/s", "T": "K", "rho": "kg/m³", "k": "m²/s²", "epsilon": "m²/s³",
              "omega": "1/s", "nut": "m²/s", "nuTilda": "m²/s", "vorticity": "1/s", "Q": "1/s²",
              "yPlus": "-", "Cp": "-", "Ma": "-", "alpha.water": "-"}
DENSITY_DIVIDED = {"p", "p_rgh", "pMean", "total(p)", "wallShearStress"}


def units_of(case: Case) -> dict[str, str]:
    return {**FOAM_UNITS, **case.units} if case.is_foam else {}


def length_unit_of(case: Case) -> str:
    return "m" if case.is_foam else ""


def velocity_of(fields) -> str:
    """流線やベクトルに使う流速。fields は (名前, 成分数) の一覧。"""
    vectors = [n for n, c in fields if c == 3]
    return next((n for n in ("U", "UMean", "velocity", "Velocity") if n in vectors), vectors[0] if vectors else "")


def title_of(field: str, component: int, is_vector: bool) -> str:
    title = LABELS.get(field, field)
    if is_vector:
        title += "の大きさ" if component < 0 else f"の{'XYZ'[component]}成分"
    return title


def is_flat(bounds) -> bool:
    """2次元計算 (厚み方向だけが極端に薄い) か。"""
    size = bounds[:, 1] - bounds[:, 0]
    return bool(size.min() < 0.05 * sorted(size)[1])


def axis_of(bounds) -> int:
    """最初の断面の向き。2次元計算は厚み方向の断面にする。"""
    return int((bounds[:, 1] - bounds[:, 0]).argmin()) if is_flat(bounds) else 1


def spread_of(bounds, focus) -> float:
    """流線の出発点を散らす範囲 (領域に対する割合)。"""
    spread = np.max((focus[:, 1] - focus[:, 0]) / (bounds[:, 1] - bounds[:, 0])) * 1.2
    return int(max(5, min(100, spread * 100))) / 100


def digits_of(lo: float, hi: float) -> int:
    """断面位置の小数点以下の桁数。"""
    return max(0, min(8, 4 - len(str(int(max(abs(hi - lo), 1)))) + (3 if hi - lo < 1 else 0)))
