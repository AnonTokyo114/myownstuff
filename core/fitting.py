"""对一组 (x, y) 数据做最小二乘拟合。

支持三种模型，外加决定系数 R²：

    linear       y = a·x + b
    quadratic    y = a·x² + b·x + c
    exponential  y = a·exp(b·x)        需要对 y 取对数后再线性拟合

**不含 Qt**，界面只负责选择模型和显示结果。

刻意处理的边界：

  * 点数必须多于参数个数，否则是"过拟合出一个恰好穿过所有点的曲线"，
    那不是拟合，R² 也恒为 1。
  * x 全相同时无法定义斜率，直接报错而不是返回 inf/nan。
  * exponential 要求 y 同号且非零 —— log 对负值没有定义。这里只接受
    **全正**；全负时先取反再拟合，结果系数回带符号。
  * y 全相同时 R² 的分母是 0，数学上没有定义。返回 ``None`` 并说明，
    不编一个 1.0 出来。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

#: 可选的拟合模型（界面下拉用这些 key）
FIT_KINDS = ("none", "linear", "quadratic", "exponential")

#: 显示名（含方程形状，便于用户确认自己在拟合什么）
FIT_LABELS = {
    "none": "None",
    "linear": "Linear  y = a·x + b",
    "quadratic": "Quadratic  y = a·x² + b·x + c",
    "exponential": "Exponential  y = a·exp(b·x)",
}


class FitError(RuntimeError):
    """无法拟合（数据形状不对、点数不足、模型不适用）。"""


@dataclass(frozen=True)
class FitResult:
    """一次拟合的结果。"""

    kind: str
    #: 系数，顺序按模型：linear=(a,b)、quadratic=(a,b,c)、exponential=(a,b)
    coefficients: tuple[float, ...]
    #: 决定系数；y 全相同时为 None（数学上没有定义）
    r_squared: float | None
    #: 可直接显示的方程
    equation: str
    #: 参与拟合的点数
    points: int

    def predict(self, x):
        """按拟合出的模型算 y。接受标量或 ndarray。"""
        values = np.asarray(x, dtype=float)
        if self.kind == "linear":
            a, b = self.coefficients
            return a * values + b
        if self.kind == "quadratic":
            a, b, c = self.coefficients
            return a * values ** 2 + b * values + c
        if self.kind == "exponential":
            a, b = self.coefficients
            return a * np.exp(b * values)
        raise FitError(f"Model {self.kind!r} has no prediction")

    def summary(self) -> str:
        """一行说明：方程 + R²。"""
        if self.r_squared is None:
            return f"{self.equation}    (R² undefined: y is constant)"
        return f"{self.equation}    R² = {self.r_squared:.6g}"


# ----------------------------------------------------------------------
def _clean(x, y) -> tuple[np.ndarray, np.ndarray]:
    """校验并转成等长的有限浮点数组。"""
    try:
        xs = np.asarray(x, dtype=float)
        ys = np.asarray(y, dtype=float)
    except (TypeError, ValueError) as exc:
        raise FitError(f"Data is not numeric: {exc}") from exc
    if xs.ndim != 1 or ys.ndim != 1:
        raise FitError("Fit needs one-dimensional x and y arrays.")
    if xs.size != ys.size:
        raise FitError(
            f"x has {xs.size} points but y has {ys.size}.")
    if xs.size < 2:
        raise FitError(f"Need at least 2 points to fit, got {xs.size}.")
    if not np.all(np.isfinite(xs)) or not np.all(np.isfinite(ys)):
        bad = int(np.sum(~np.isfinite(xs)) + np.sum(~np.isfinite(ys)))
        raise FitError(
            f"{bad} non-finite value(s) in the data; remove or filter them "
            f"before fitting.")
    if float(np.ptp(xs)) == 0.0:
        raise FitError(
            "All x values are identical; a fit through a vertical line is "
            "not a function of x.")
    return xs, ys


def _r_squared(ys: np.ndarray, predicted: np.ndarray) -> float | None:
    """决定系数。y 全相同时返回 None（分母为 0，没有定义）。"""
    ss_res = float(np.sum((ys - predicted) ** 2))
    ss_tot = float(np.sum((ys - np.mean(ys)) ** 2))
    if ss_tot == 0.0:
        return None
    return 1.0 - ss_res / ss_tot


def _format(value: float) -> str:
    return f"{value:.6g}"


def _term(value: float, symbol: str, *, first: bool) -> str:
    """拼一项；非首项用 +/− 连接，避免出现 "x + -3"。"""
    if first:
        body = f"{_format(value)}"
        return f"{body}·{symbol}" if symbol else body
    sign = "+" if value >= 0 else "−"
    body = f"{_format(abs(value))}"
    return f"{sign} {body}·{symbol}" if symbol else f"{sign} {body}"


# ----------------------------------------------------------------------
def fit(x, y, kind: str) -> FitResult:
    """按 ``kind`` 拟合；失败抛 :class:`FitError`。"""
    if kind == "none":
        raise FitError("No fit model selected.")
    if kind not in FIT_KINDS:
        raise FitError(
            f"Unknown fit model {kind!r}; use one of {FIT_KINDS}.")

    xs, ys = _clean(x, y)

    if kind == "linear":
        if xs.size < 2:
            raise FitError("Linear fit needs at least 2 points.")
        a, b = np.polyfit(xs, ys, 1)
        predicted = a * xs + b
        return FitResult(
            kind=kind, coefficients=(float(a), float(b)),
            r_squared=_r_squared(ys, predicted),
            equation="y = " + _term(float(a), "x", first=True)
            + " " + _term(float(b), "", first=False),
            points=int(xs.size),
        )

    if kind == "quadratic":
        if xs.size < 3:
            raise FitError(
                f"Quadratic fit needs at least 3 points, got {xs.size}.")
        a, b, c = np.polyfit(xs, ys, 2)
        predicted = a * xs ** 2 + b * xs + c
        r2 = _r_squared(ys, predicted)
        return FitResult(
            kind=kind, coefficients=(float(a), float(b), float(c)),
            r_squared=r2,
            equation=("y = " + _term(float(a), "x²", first=True) + " "
                      + _term(float(b), "x", first=False) + " "
                      + _term(float(c), "", first=False)),
            points=int(xs.size),
        )

    # exponential：y = a·exp(b·x)，先看能不能取对数
    positive = np.all(ys > 0.0)
    negative = np.all(ys < 0.0)
    if not (positive or negative):
        raise FitError(
            "Exponential fit needs y values that are all positive (or all "
            "negative); the data crosses zero, so y = a·exp(b·x) cannot "
            "represent it.")
    sign = 1.0 if positive else -1.0
    magnitudes = ys * sign
    try:
        log_y = np.log(magnitudes)
    except FloatingPointError as exc:
        raise FitError(f"Could not take the log of the data: {exc}") from exc
    b, log_a = np.polyfit(xs, log_y, 1)
    a = sign * math.exp(float(log_a))
    predicted = a * np.exp(float(b) * xs)
    result = FitResult(
        kind=kind, coefficients=(float(a), float(b)),
        r_squared=_r_squared(ys, predicted),
        equation=f"y = {_format(a)}·exp({_format(float(b))}·x)",
        points=int(xs.size),
    )
    # 取对数后线性拟合的 R² 是 log 空间的；这里报的是**原空间**的
    # R²，跟另外两个模型可比。
    return result
