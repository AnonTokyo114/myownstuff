"""对一组 (x, y) 数据做最小二乘拟合。

支持基本回归和带常量背景的单峰模型，外加决定系数 R²：

    linear       y = a·x + b
    quadratic    y = a·x² + b·x + c
    exponential  y = a·exp(b·x)        需要对 y 取对数后再线性拟合
    lorentzian   y = y0 + A / (1 + ((x-x0)/gamma)²)
    gaussian     y = y0 + A·exp(-0.5·((x-x0)/sigma)²)

**不含 Qt**，界面只负责选择模型和显示结果。

刻意处理的边界：

  * 单峰拟合需要至少 5 个不同 x，给 4 个参数留出残差自由度。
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
PEAK_KINDS = ("lorentzian", "gaussian")
FIT_KINDS = ("none", "linear", "quadratic", "exponential", *PEAK_KINDS)

#: 显示名（含方程形状，便于用户确认自己在拟合什么）
FIT_LABELS = {
    "none": "None",
    "linear": "Linear  y = a·x + b",
    "quadratic": "Quadratic  y = a·x² + b·x + c",
    "exponential": "Exponential  y = a·exp(b·x)",
    "lorentzian": "Lorentzian  single peak + background",
    "gaussian": "Gaussian  single peak + background",
}


class FitError(RuntimeError):
    """无法拟合（数据形状不对、点数不足、模型不适用）。"""


def required_distinct_x(kind: str) -> int:
    """Minimum number of distinct X values needed by *kind*."""
    if kind in ("", "none"):
        return 0
    if kind in ("linear", "exponential"):
        return 2
    if kind == "quadratic":
        return 3
    if kind in PEAK_KINDS:
        return 5
    raise FitError(
        f"Unknown fit model {kind!r}; use one of {FIT_KINDS}.")


def select_x_range(x, y, xmin: float, xmax: float):
    """Return finite raw data inside the closed X interval.

    The selection is always expressed in original data coordinates. Invalid
    (non-finite or non-numeric) X/Y values are excluded before counting; the
    Y range of a dragged rectangle is deliberately not applied here.
    """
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
    try:
        lo = float(xmin)
        hi = float(xmax)
    except (TypeError, ValueError, OverflowError) as exc:
        raise FitError("Selected X range must be finite numbers.") from exc
    if not math.isfinite(lo) or not math.isfinite(hi) or lo > hi:
        raise FitError("Selected X range must be finite and ordered.")
    mask = (np.isfinite(xs) & np.isfinite(ys)
            & (xs >= lo) & (xs <= hi))
    selected_x = xs[mask]
    selected_y = ys[mask]
    return (selected_x, selected_y, int(selected_x.size),
            int(np.unique(selected_x).size))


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
    #: 拟合时的参考原点和半宽：``u = (x - x_offset) / x_half``
    x_offset: float = 0.0
    x_half: float = 1.0
    #: **在归一化坐标 u 下的系数**，``predict`` 用它们。
    #: ``coefficients`` 是换算回原坐标的形式，只用于显示 —— 在
    #: 1.7e9 这种 x 上直接代入会因为 1e18 量级相减而失去精度。
    scaled_coefficients: tuple[float, ...] = ()
    #: 单峰模型的物理参数顺序为 (background, amplitude, center, width)。
    #: width 是 Lorentzian 的 gamma (HWHM) 或 Gaussian 的 sigma。
    standard_errors: tuple[float, ...] | None = None
    diagnostics: tuple[str, ...] = ()

    def _u(self, x):
        values = np.asarray(x, dtype=float)
        return (values - self.x_offset) / self.x_half

    def predict(self, x):
        """按拟合出的模型算 y。接受标量或 ndarray。

        计算一律在归一化坐标里做：x 很大或很小时，直接代入原系数的
        二次式会剧烈抵消，R² 都能算成负数。
        """
        if not self.scaled_coefficients:
            raise FitError(f"Model {self.kind!r} has no prediction")
        u = self._u(x)
        if self.kind == "linear":
            a, b = self.scaled_coefficients
            return a * u + b
        if self.kind == "quadratic":
            a, b, c = self.scaled_coefficients
            return a * u ** 2 + b * u + c
        if self.kind == "exponential":
            a, b = self.scaled_coefficients
            return a * np.exp(b * u)
        if self.kind in PEAK_KINDS:
            background, amplitude, center, width = self.scaled_coefficients
            return background + amplitude * _peak_profile(u, center, width, self.kind)
        raise FitError(f"Model {self.kind!r} has no prediction")

    @property
    def fwhm(self) -> float | None:
        if self.kind not in PEAK_KINDS:
            return None
        return self.coefficients[3] * _fwhm_factor(self.kind)

    def summary(self) -> str:
        """用于图注的方程、参数和统计说明。"""
        if self.kind in PEAK_KINDS:
            def parameter(index, *, center=False):
                value = self.coefficients[index]
                text = _format_offset(value) if center else _format(value)
                if self.standard_errors is not None:
                    text += f" ± {_format(self.standard_errors[index])}"
                return text
            width_name = "gamma" if self.kind == "lorentzian" else "sigma"
            width_error = ("" if self.standard_errors is None else
                           f" ± {_format(self.standard_errors[3] * _fwhm_factor(self.kind))}")
            r2 = "undefined" if self.r_squared is None else f"{self.r_squared:.6g}"
            lines = [self.equation,
                     f"y0={parameter(0)}; A={parameter(1)}",
                     f"x0={parameter(2, center=True)}",
                     f"{width_name}={parameter(3)}; FWHM={_format(self.fwhm)}{width_error}",
                     f"R²={r2}; ± approximate 1σ (local covariance)"]
            if self.standard_errors is None:
                lines[-1] = f"R²={r2}; parameter uncertainty unavailable"
            import textwrap
            return "\n".join(textwrap.fill(line, 68, break_long_words=False)
                             for line in lines + list(self.diagnostics))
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
    """决定系数。y 全相同时返回 None（分母为 0，没有定义）。

    **先直接比较 y 是否全相同**，再看 ss_tot 是否为 0。
    用 ``sum((y - mean)**2)`` 判断是不够的：均值本身带舍入误差，
    10 个 1e-6 算出来的 ss_tot 可能正好是 0（于是报 R²=1），
    20 个 1e-6 却可能是 1e-38 这种微小正数（于是报出 -0.4 这种
    毫无意义的数值）。两种都不该有 R²。
    """
    if ys.size and bool(np.all(ys == ys[0])):
        return None
    ss_res = float(np.sum((ys - predicted) ** 2))
    ss_tot = float(np.sum((ys - np.mean(ys)) ** 2))
    if ss_tot == 0.0:
        return None
    return 1.0 - ss_res / ss_tot


def _normalise_x(xs: np.ndarray) -> tuple[np.ndarray, float, float]:
    """把 x 换成以中心为原点、按半宽缩放的坐标。

    直接拿 1.7e9 附近的 x 去拟合二次曲线，设计矩阵的条件数会大到
    把 R² 从 1 拖到 0.9 附近；中心化 + 缩放之后数值才正常。
    返回 ``(x_scaled, x_offset, scale)``。
    """
    offset = float(np.mean(xs))
    half = float(np.ptp(xs)) / 2.0
    if half == 0.0:
        raise FitError("All x values are identical; cannot fit.")
    return (xs - offset) / half, offset, half


def _finite_result(*values: float) -> None:
    """拟合结果里有非有限值时，转成 FitError 而不是让 nan 传播下去。"""
    for value in values:
        if not math.isfinite(float(value)):
            raise FitError(
                "The fit overflowed or produced a non-finite result. The "
                "data spans too many orders of magnitude for this model.")


def _format(value: float) -> str:
    return f"{value:.6g}"


def _expanded_is_faithful(coefficients: tuple[float, ...],
                          xs: np.ndarray,
                          predicted: np.ndarray) -> bool:
    """用**显示精度**的展开系数重算，看还能不能复现曲线。

    不能只按系数大小判断：``x = 1.7e9``、``y`` 以 µW 计时，斜率是
    0.0001、截距是 -170000 —— 两个系数都"不大"，可照
    ``y = 0.0001·x − 170000`` 算出来首点是 0 而不是 100。判据必须是
    "把要打印的数字代回去，结果还对不对"。
    """
    rounded = [float(f"{value:.6g}") for value in coefficients]
    if len(rounded) == 2:
        approx = rounded[0] * xs + rounded[1]
    else:
        a, b, c = rounded
        approx = a * xs ** 2 + b * xs + c
    if not np.all(np.isfinite(approx)):
        return False
    scale = max(float(np.max(np.abs(predicted))), 1e-12)
    # 允许千分之一的相对偏差 —— 比曲线肉眼可辨的差异更严
    return bool(np.all(np.abs(approx - predicted) <= 1e-3 * scale))


def _centred_definition(x_offset: float, x_half: float) -> str:
    """说明 u 是怎么来的，附在方程后面。

    只写 ``(x − x0)`` 不够：x0 是 1.7e9 时，把 u 直接当成 (x−x0) 会让
    常数项仍然是 1e18 量级，6 位有效数字照样丢掉真实信息。所以连
    缩放一起写明，u 始终落在 [-1, 1] 附近。
    """
    sign = "−" if x_offset >= 0 else "+"
    offset = _format_offset(abs(x_offset))
    if abs(x_half - 1.0) < 1e-12:
        return f"u = x {sign} {offset}"
    return f"u = (x {sign} {offset}) / {_format_offset(x_half)}"


def _linear_equation(slope: float, intercept: float,
                     scaled: tuple[float, float],
                     x_offset: float, x_half: float,
                     xs: np.ndarray, predicted: np.ndarray) -> str:
    """线性方程。

    展开式 ``y = a·x + b`` 在 x≈1.7e9 时会把有效信息丢在 6 位之外。
    能不能用展开式，由"把打印出来的数字代回去还准不准"决定，
    而不是系数大小 —— 后者会随数据单位改变。
    """
    if _expanded_is_faithful((slope, intercept), xs, predicted):
        return ("y = " + _term(slope, "x", first=True) + " "
                + _term(intercept, "", first=False))
    a_s, b_s = scaled
    return (f"y = {_format(a_s)}·u {'+' if b_s >= 0 else '−'} "
            f"{_format(abs(b_s))}    ({_centred_definition(x_offset, x_half)})")


def _quadratic_equation(a: float, b: float, c: float,
                        scaled: tuple[float, float, float],
                        x_offset: float, x_half: float,
                        xs: np.ndarray, predicted: np.ndarray) -> str:
    """二次方程。判据同线性：看展开式代入后还准不准。"""
    if _expanded_is_faithful((a, b, c), xs, predicted):
        return ("y = " + _term(a, "x²", first=True) + " "
                + _term(b, "x", first=False) + " "
                + _term(c, "", first=False))
    sa, sb, sc = scaled
    return (f"y = {_format(sa)}·u² {'+' if sb >= 0 else '−'} "
            f"{_format(abs(sb))}·u {'+' if sc >= 0 else '−'} "
            f"{_format(abs(sc))}    ({_centred_definition(x_offset, x_half)})")


def _format_offset(value: float) -> str:
    """参考原点要足够精确。

    用 6 位有效数字会把 1700000002 显示成 1.7e+09 —— 照着图注上的公式
    去算，结果和曲线差出好几个数量级。这里保留能还原原值的精度。
    """
    text = f"{value:.17g}"
    # 去掉浮点表示常见的尾随零，但不牺牲有效位
    if "." in text and "e" not in text.lower():
        text = text.rstrip("0").rstrip(".")
    return text


def _term(value: float, symbol: str, *, first: bool) -> str:
    """拼一项；非首项用 +/− 连接，避免出现 "x + -3"。"""
    if first:
        body = f"{_format(value)}"
        return f"{body}·{symbol}" if symbol else body
    sign = "+" if value >= 0 else "−"
    body = f"{_format(abs(value))}"
    return f"{sign} {body}·{symbol}" if symbol else f"{sign} {body}"


# ----------------------------------------------------------------------
def fit(x, y, kind: str, *, initial: dict[str, float] | None = None) -> FitResult:
    """按 ``kind`` 拟合；失败抛 :class:`FitError`。"""
    if kind == "none":
        raise FitError("No fit model selected.")
    if kind not in FIT_KINDS:
        raise FitError(
            f"Unknown fit model {kind!r}; use one of {FIT_KINDS}.")

    xs, ys = _clean(x, y)
    if kind in PEAK_KINDS:
        return _fit_peak(xs, ys, kind, initial)

    if kind == "linear":
        if xs.size < 2:
            raise FitError("Linear fit needs at least 2 points.")
        if len(np.unique(xs)) < 2:
            raise FitError(
                "Linear fit needs at least 2 distinct x values.")
        scaled, offset, half = _normalise_x(xs)
        slope_s, intercept_s = np.polyfit(scaled, ys, 1)
        # 换算回原坐标：y = slope_s·(x-offset)/half + intercept_s
        slope = float(slope_s) / half
        intercept = float(intercept_s) - slope * offset
        _finite_result(slope, intercept)
        probe = FitResult(
            kind=kind, coefficients=(slope, intercept), r_squared=None,
            equation="", points=int(xs.size),
            x_offset=offset, x_half=half,
            scaled_coefficients=(float(slope_s), float(intercept_s)),
        )
        predicted = probe.predict(xs)
        result = FitResult(
            kind=kind, coefficients=(slope, intercept),
            r_squared=None,
            equation=_linear_equation(
                slope, intercept,
                (float(slope_s), float(intercept_s)), offset, half,
                xs, predicted),
            points=int(xs.size),
            x_offset=offset, x_half=half,
            scaled_coefficients=(float(slope_s), float(intercept_s)),
        )
        return FitResult(
            kind=result.kind, coefficients=result.coefficients,
            r_squared=_r_squared(ys, predicted),
            equation=result.equation, points=result.points,
            x_offset=result.x_offset, x_half=result.x_half,
            scaled_coefficients=result.scaled_coefficients,
        )

    if kind == "quadratic":
        if xs.size < 3:
            raise FitError(
                f"Quadratic fit needs at least 3 points, got {xs.size}.")
        # 欠秩：只有两个不同的 x（哪怕有很多重复点）时，二次曲线不是
        # 唯一的 —— 无数条抛物线都能穿过这两列。
        distinct = len(np.unique(xs))
        if distinct < 3:
            raise FitError(
                f"Quadratic fit needs at least 3 distinct x values, got "
                f"{distinct}. With only {distinct} distinct x values the "
                f"parabola is not uniquely determined.")
        scaled, offset, half = _normalise_x(xs)
        sa, sb, sc = (float(v) for v in np.polyfit(scaled, ys, 2))
        # u = (x - offset)/half
        # y = sa·u² + sb·u + sc  ->  展开回 x（只用于显示）
        a = sa / (half ** 2)
        b = sb / half - 2.0 * a * offset
        c = sc - sb / half * offset + a * offset ** 2
        _finite_result(a, b, c)
        probe = FitResult(
            kind=kind, coefficients=(a, b, c), r_squared=None,
            equation="", points=int(xs.size),
            x_offset=offset, x_half=half,
            scaled_coefficients=(sa, sb, sc),
        )
        predicted = probe.predict(xs)
        result = FitResult(
            kind=kind, coefficients=(a, b, c),
            r_squared=None,
            equation=_quadratic_equation(
                a, b, c, (sa, sb, sc), offset, half, xs, predicted),
            points=int(xs.size),
            x_offset=offset, x_half=half,
            scaled_coefficients=(sa, sb, sc),
        )
        return FitResult(
            kind=result.kind, coefficients=result.coefficients,
            r_squared=_r_squared(ys, predicted),
            equation=result.equation, points=result.points,
            x_offset=result.x_offset, x_half=result.x_half,
            scaled_coefficients=result.scaled_coefficients,
        )

    # exponential：y = a·exp(b·x)，先看能不能取对数
    positive = np.all(ys > 0.0)
    negative = np.all(ys < 0.0)
    if not (positive or negative):
        raise FitError(
            "Exponential fit needs y values that are all positive (or all "
            "negative); the data crosses zero, so y = a·exp(b·x) cannot "
            "represent it.")
    if len(np.unique(xs)) < 2:
        raise FitError(
            "Exponential fit needs at least 2 distinct x values.")
    sign = 1.0 if positive else -1.0
    magnitudes = ys * sign
    with np.errstate(divide="raise", invalid="raise"):
        try:
            log_y = np.log(magnitudes)
        except FloatingPointError as exc:
            raise FitError(
                f"Could not take the log of the data: {exc}") from exc

    # **以 x 的中心为参考原点**：x 整体偏移很大时（例如 1000…1004），
    # 直接拟合 a·exp(b·x) 会让 exp(b·x) 立刻溢出，或者把 b 压成 0。
    scaled, offset, half = _normalise_x(xs)
    b_scaled, log_a = np.polyfit(scaled, log_y, 1)
    a = sign * math.exp(float(log_a))
    b = float(b_scaled) / half
    _finite_result(a, b)

    result = FitResult(
        kind=kind, coefficients=(a, b),
        r_squared=None,
        equation=(f"y = {_format(a)}·exp({_format(b)}·(x "
                  f"{'−' if offset >= 0 else '+'} "
                  f"{_format_offset(abs(offset))}))"),
        points=int(xs.size),
        x_offset=offset, x_half=half,
        scaled_coefficients=(a, float(b_scaled)),
    )
    with np.errstate(over="raise", invalid="raise"):
        try:
            predicted = result.predict(xs)
        except FloatingPointError as exc:
            raise FitError(
                f"Exponential fit overflowed on this data: {exc}") from exc
    if not np.all(np.isfinite(predicted)):
        raise FitError(
            "Exponential fit produced non-finite predictions; the data "
            "grows too fast for this model.")
    # 取对数后线性拟合的 R² 是 log 空间的；这里报的是**原空间**的
    # R²，跟另外两个模型可比。
    return FitResult(
        kind=result.kind, coefficients=result.coefficients,
        r_squared=_r_squared(ys, predicted),
        equation=result.equation, points=result.points,
        x_offset=result.x_offset, x_half=result.x_half,
        scaled_coefficients=result.scaled_coefficients,
    )


def _fwhm_factor(kind: str) -> float:
    return 2.0 if kind == "lorentzian" else 2.0 * math.sqrt(2.0 * math.log(2.0))


def _peak_profile(x, center, width, kind):
    z = (np.asarray(x) - center) / width
    return 1.0 / (1.0 + z*z) if kind == "lorentzian" else np.exp(-0.5*z*z)


def _peak_initial(xs, ys, kind):
    """估计常量背景、正/负峰、峰中心与半高宽；输入均为缩放坐标。"""
    order = np.argsort(xs)
    x, y = xs[order], ys[order]
    edge = max(1, len(x) // 10)
    background = float(np.median(np.r_[y[:edge], y[-edge:]]))
    index = int(np.argmax(np.abs(y - background)))
    amplitude = float(y[index] - background)
    height = (y - background) / amplitude
    left = right = index
    while left > 0 and height[left - 1] >= .5:
        left -= 1
    while right < len(x)-1 and height[right + 1] >= .5:
        right += 1
    fwhm = float(x[right] - x[left])
    width = (fwhm / _fwhm_factor(kind) if fwhm > 0 else float(np.ptp(x)) / 10.)
    return [background, amplitude, float(x[index]), max(width, 1e-6)]


def _fit_peak(xs, ys, kind, initial) -> FitResult:
    """原 y 空间的等权非线性最小二乘，横纵坐标都缩放。

    误差由局部 Jacobian 的协方差估计（残差估计噪声方差），不是置信区间。
    中心限制在数据区间内；宽度必须为正；振幅允许为负。
    """
    import warnings
    try:
        from scipy.optimize import OptimizeWarning, curve_fit
    except ImportError as exc:
        raise FitError("Peak fitting needs scipy; install the project requirements.") from exc

    if np.unique(xs).size < 5:
        raise FitError("Single-peak fitting needs at least 5 distinct x values for 4 parameters.")
    if np.all(ys == ys[0]):
        raise FitError("Constant y data cannot determine a peak center or width.")
    u, offset, half = _normalise_x(xs)
    y_ref, y_scale = float(np.median(ys)), float(np.ptp(ys))
    _finite_result(offset, half, y_ref, y_scale)
    normalized = (ys - y_ref) / y_scale
    p0 = _peak_initial(u, normalized, kind)
    supplied = initial or {}
    unknown = set(supplied) - {"background", "amplitude", "center", "width"}
    if unknown:
        raise FitError(f"Unknown initial parameter(s): {', '.join(sorted(unknown))}")
    for index, name in enumerate(("background", "amplitude", "center", "width")):
        if name not in supplied:
            continue
        try:
            value = float(supplied[name])
        except (TypeError, ValueError) as exc:
            raise FitError(f"Initial {name} must be a finite number.") from exc
        if not math.isfinite(value):
            raise FitError(f"Initial {name} must be a finite number.")
        p0[index] = ((value-y_ref)/y_scale if index == 0 else value/y_scale if index == 1
                     else (value-offset)/half if index == 2 else value/half)
    if not float(u.min()) <= p0[2] <= float(u.max()):
        raise FitError("Initial center must lie inside the selected x range.")
    if p0[3] <= 1e-12:
        raise FitError("Initial width must be positive and resolvable in the selected x range.")

    def model(values, background, amplitude, center, width):
        return background + amplitude * _peak_profile(values, center, width, kind)

    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", OptimizeWarning)
            popt, covariance = curve_fit(
                model, u, normalized, p0=p0,
                bounds=([-np.inf, -np.inf, float(u.min()), 1e-12],
                        [np.inf, np.inf, float(u.max()), np.inf]),
                method="trf", x_scale="jac", max_nfev=4000,
                ftol=1e-10, xtol=1e-10, gtol=1e-10)
    except (RuntimeError, ValueError, FloatingPointError, np.linalg.LinAlgError) as exc:
        raise FitError(f"{kind.title()} fit did not converge: {exc}") from exc

    background, amplitude, center, width = map(float, popt)
    physical = (y_ref+y_scale*background, y_scale*amplitude,
                offset+half*center, half*width)
    _finite_result(*physical)
    profile = _peak_profile(u, center, width, kind)
    z = (u-center)/width
    if kind == "lorentzian":
        dc = amplitude * 2*z*profile**2/width
        dw = amplitude * 2*z*z*profile**2/width
    else:
        dc = amplitude * profile*z/width
        dw = amplitude * profile*z*z/width
    jacobian = np.column_stack((np.ones_like(u), profile, dc, dw))
    norms = np.linalg.norm(jacobian, axis=0)
    reliable = bool(np.all(norms > 0) and np.all(np.isfinite(covariance))
                    and np.all(np.diag(covariance) >= 0))
    if reliable:
        try:
            reliable = bool(np.linalg.cond(jacobian / norms) < 1e8)
        except np.linalg.LinAlgError:
            reliable = False
    diagnostics = []
    if caught or not reliable:
        reliable = False
        diagnostics.append("Parameter covariance is not reliable; try a wider range or different initial values.")
    half_fwhm = width * _fwhm_factor(kind) / 2.
    if center-half_fwhm < u.min() or center+half_fwhm > u.max():
        diagnostics.append("Half-maximum points are outside the data; linewidth may be poorly constrained.")
    if min(center-u.min(), u.max()-center) < 1e-5:
        reliable = False
        diagnostics.append("Center reached the data boundary; select a range containing the full peak.")
    spacing = float(np.median(np.diff(np.unique(u))))
    if width*_fwhm_factor(kind) < 2*spacing:
        reliable = False
        diagnostics.append("Peak is narrower than two sample intervals; linewidth is unresolved.")
    errors = None
    if reliable:
        values = np.sqrt(np.diag(covariance)) * np.array([y_scale, y_scale, half, half])
        if np.all(np.isfinite(values)):
            errors = tuple(map(float, values))
    equation = ("y = y0 + A / (1 + ((x − x0) / gamma)²)" if kind == "lorentzian"
                else "y = y0 + A·exp(−0.5·((x − x0) / sigma)²)")
    return FitResult(
        kind=kind, coefficients=physical,
        r_squared=_r_squared(normalized, model(u, *popt)),
        equation=equation, points=int(xs.size), x_offset=offset, x_half=half,
        scaled_coefficients=(physical[0], physical[1], center, width),
        standard_errors=errors, diagnostics=tuple(diagnostics))
