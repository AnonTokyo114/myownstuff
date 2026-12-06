"""拟合与决定系数的测试。

重点是**边界**：拟合最容易出错的地方不是算不对，而是在不适合的数据上
给出一个看起来很像样的 R²。
"""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from core.fitting import (  # noqa: E402
    FIT_KINDS,
    FIT_LABELS,
    FitError,
    fit,
)


class LinearTests(unittest.TestCase):
    def test_exact_line(self):
        x = np.array([0.0, 1.0, 2.0, 3.0])
        result = fit(x, 2.0 * x + 1.0, "linear")
        a, b = result.coefficients
        self.assertAlmostEqual(a, 2.0, places=9)
        self.assertAlmostEqual(b, 1.0, places=9)
        self.assertAlmostEqual(result.r_squared, 1.0, places=9)

    def test_negative_slope(self):
        x = np.array([1.0, 2.0, 3.0])
        result = fit(x, -4.0 * x + 10.0, "linear")
        self.assertAlmostEqual(result.coefficients[0], -4.0, places=9)
        # 首项可以是 -4·x；**非首项**不能出现 "+ -4" 这种写法
        self.assertNotIn("+ -", result.equation)

    def test_noise_lowers_r_squared(self):
        rng = np.random.default_rng(3)
        x = np.linspace(0.0, 10.0, 50)
        y = 2.0 * x + 1.0 + rng.normal(0.0, 0.5, x.size)
        result = fit(x, y, "linear")
        self.assertIsNotNone(result.r_squared)
        self.assertGreater(result.r_squared, 0.95)
        self.assertLess(result.r_squared, 1.0)

    def test_predict_matches_the_model(self):
        x = np.array([0.0, 1.0, 2.0])
        result = fit(x, 3.0 * x + 2.0, "linear")
        self.assertAlmostEqual(float(result.predict(5.0)), 17.0, places=6)
        grid = result.predict(np.array([0.0, 1.0]))
        self.assertEqual(grid.shape, (2,))

    def test_needs_two_points(self):
        with self.assertRaises(FitError):
            fit(np.array([1.0]), np.array([2.0]), "linear")


class QuadraticTests(unittest.TestCase):
    def test_exact_parabola(self):
        x = np.linspace(-3.0, 3.0, 21)
        y = 2.0 * x ** 2 - 3.0 * x + 1.0
        result = fit(x, y, "quadratic")
        a, b, c = result.coefficients
        self.assertAlmostEqual(a, 2.0, places=8)
        self.assertAlmostEqual(b, -3.0, places=8)
        self.assertAlmostEqual(c, 1.0, places=8)
        self.assertAlmostEqual(result.r_squared, 1.0, places=8)

    def test_needs_three_points(self):
        x = np.array([0.0, 1.0])
        with self.assertRaises(FitError) as ctx:
            fit(x, x, "quadratic")
        self.assertIn("at least 3", str(ctx.exception))

    def test_equation_has_no_plus_minus(self):
        x = np.linspace(-2.0, 2.0, 9)
        result = fit(x, -x ** 2 - 2.0 * x - 3.0, "quadratic")
        self.assertNotIn("+ -", result.equation)
        self.assertIn("−", result.equation)


class ExponentialTests(unittest.TestCase):
    def test_exact_growth(self):
        x = np.linspace(0.0, 4.0, 20)
        y = 3.0 * np.exp(0.5 * x)
        result = fit(x, y, "exponential")
        # 系数是在参考原点 x_offset 处的形式（a 是 x=x_offset 时的值），
        # 所以验证预测而不是原来的 3.0
        self.assertAlmostEqual(result.coefficients[1], 0.5, places=6)
        np.testing.assert_allclose(result.predict(x), y, rtol=1e-6)
        self.assertAlmostEqual(result.r_squared, 1.0, places=6)

    def test_negative_data_is_handled_with_a_sign(self):
        x = np.linspace(0.0, 3.0, 10)
        result = fit(x, -2.0 * np.exp(0.7 * x), "exponential")
        self.assertLess(result.coefficients[0], 0.0, "符号应该带在首项上")
        self.assertAlmostEqual(result.coefficients[1], 0.7, places=6)
        np.testing.assert_allclose(result.predict(x),
                                   -2.0 * np.exp(0.7 * x), rtol=1e-6)

    def test_refuses_data_that_crosses_zero(self):
        x = np.array([0.0, 1.0, 2.0, 3.0])
        y = np.array([1.0, -1.0, 2.0, -2.0])
        with self.assertRaises(FitError) as ctx:
            fit(x, y, "exponential")
        self.assertIn("all positive", str(ctx.exception))

    def test_r_squared_is_in_original_space(self):
        """取对数后拟合的 R² 是 log 空间的；这里报的是原空间的。"""
        x = np.linspace(0.0, 3.0, 30)
        y = 2.0 * np.exp(0.4 * x)
        y = y * (1.0 + 0.02 * np.sin(x * 10.0))     # 轻微扰动
        result = fit(x, y, "exponential")
        predicted = result.predict(x)
        ss_res = float(np.sum((y - predicted) ** 2))
        ss_tot = float(np.sum((y - y.mean()) ** 2))
        expected = 1.0 - ss_res / ss_tot
        self.assertAlmostEqual(result.r_squared, expected, places=9)


class EdgeCaseTests(unittest.TestCase):
    def test_constant_y_has_undefined_r_squared(self):
        """y 全相同时 R² 分母为 0 —— 返回 None，不编一个 1.0。"""
        x = np.linspace(0.0, 5.0, 10)
        result = fit(x, np.full(10, 7.0), "linear")
        self.assertIsNone(result.r_squared)
        self.assertIn("undefined", result.summary())

    def test_identical_x_rejected(self):
        with self.assertRaises(FitError) as ctx:
            fit(np.zeros(5), np.arange(5.0), "linear")
        self.assertIn("identical", str(ctx.exception))

    def test_non_finite_rejected(self):
        x = np.array([0.0, 1.0, 2.0, 3.0])
        for bad in (np.nan, np.inf, -np.inf):
            y = np.array([1.0, 2.0, 3.0, 4.0])
            y[2] = bad
            with self.assertRaises(FitError) as ctx:
                fit(x, y, "linear")
            self.assertIn("non-finite", str(ctx.exception))

    def test_length_mismatch_rejected(self):
        with self.assertRaises(FitError) as ctx:
            fit(np.arange(5.0), np.arange(4.0), "linear")
        self.assertIn("points", str(ctx.exception))

    def test_two_dimensional_rejected(self):
        with self.assertRaises(FitError):
            fit(np.zeros((3, 2)), np.zeros((3, 2)), "linear")

    def test_unknown_kind_rejected(self):
        with self.assertRaises(FitError):
            fit(np.arange(5.0), np.arange(5.0), "cubic")

    def test_none_kind_rejected(self):
        with self.assertRaises(FitError):
            fit(np.arange(5.0), np.arange(5.0), "none")

    def test_labels_cover_all_kinds(self):
        for kind in FIT_KINDS:
            self.assertIn(kind, FIT_LABELS)


class RenderIntegrationTests(unittest.TestCase):
    """拟合曲线要真的画到图上，失败时不能把整张图弄没。"""

    def setUp(self):
        import matplotlib
        matplotlib.use("Agg")
        from matplotlib.figure import Figure
        self.Figure = Figure

    def _render(self, x, y, kind):
        from core import csvdata as cd
        fig = self.Figure()
        series = [(x, y, "y vs x", "x", "y")]
        spec = cd.PlotSpec(fit=kind)
        cd.render(fig, series, spec)
        return fig

    def test_fit_line_is_drawn(self):
        x = np.linspace(0.0, 5.0, 20)
        y = 2.0 * x + 1.0
        fig = self._render(x, y, "linear")
        ax = fig.axes[0]
        # 数据线 + 拟合线
        self.assertGreaterEqual(len(ax.lines), 2,
                                "拟合曲线没有被画出来")
        labels = [line.get_label() for line in ax.lines]
        self.assertTrue(any("fit" in text for text in labels))

    def test_bad_fit_does_not_break_the_plot(self):
        """数据不适合时，图照画，只是没有拟合线。"""
        x = np.array([0.0, 1.0, 2.0])
        y = np.array([1.0, -1.0, 2.0])       # 变号，指数拟合不适用
        fig = self._render(x, y, "exponential")
        self.assertTrue(fig.axes, "图应该照常画出来")

    def test_none_means_no_fit(self):
        x = np.linspace(0.0, 3.0, 10)
        y = x ** 2
        fig = self._render(x, y, "none")
        ax = fig.axes[0]
        labels = [line.get_label() for line in ax.lines]
        self.assertFalse(any("fit" in text for text in labels))


if __name__ == "__main__":
    unittest.main()


class NumericalStabilityTests(unittest.TestCase):
    """x 大幅偏移、重复 x、多子图 —— 这三处最容易悄悄出错。"""

    def test_exponential_with_large_x_offset(self):
        """x 在 1000 附近时不能用 a·exp(b·x) 直接算，会溢出。"""
        x = 1000.0 + np.arange(5)
        y = np.exp(-(x - 1000.0))
        result = fit(x, y, "exponential")
        self.assertAlmostEqual(result.r_squared, 1.0, places=6)
        pred = result.predict(x)
        self.assertTrue(np.all(np.isfinite(pred)))
        np.testing.assert_allclose(pred, y, rtol=1e-9)

    def test_exponential_growth_with_offset_is_finite(self):
        x = 1000.0 + np.arange(5)
        y = np.exp(x - 1000.0)
        result = fit(x, y, "exponential")
        self.assertIsNotNone(result.r_squared)
        self.assertFalse(np.isnan(result.r_squared))
        self.assertTrue(np.all(np.isfinite(result.predict(x))))

    def test_exponential_refuses_unrepresentable_growth(self):
        """数据增长到模型无法表示时，报 FitError 而不是返回 nan。"""
        x = np.array([0.0, 1.0, 2.0, 3.0, 4.0])
        y = np.array([1.0, 1e10, 1e100, 1e200, 1e300])
        try:
            result = fit(x, y, "exponential")
        except FitError:
            return          # 明确拒绝，符合预期
        self.assertTrue(np.all(np.isfinite(result.predict(x))),
                        "如果接受了，predict 就不能给出 nan/inf")

    def test_quadratic_with_large_x_offset(self):
        """1.7e9 附近的 x：直接拟合会把 R² 拖到 0.9 左右。"""
        x = 1.7e9 + np.arange(5.0)
        y = np.array([0.0, 1.0, 4.0, 9.0, 16.0])
        result = fit(x, y, "quadratic")
        self.assertAlmostEqual(result.r_squared, 1.0, places=6)
        # 1.7e9 的 x 上，float64 本身只有约 1e-7 的相对精度，
        # 预测值的绝对误差在 1e-5 量级是可接受的
        pred = result.predict(x)
        np.testing.assert_allclose(pred, y, atol=1e-4)

    def test_linear_with_large_x_offset(self):
        x = 1.7e9 + np.arange(5.0)
        y = 3.0 * (x - 1.7e9) + 7.0
        result = fit(x, y, "linear")
        self.assertAlmostEqual(result.r_squared, 1.0, places=6)
        np.testing.assert_allclose(result.predict(x), y, rtol=1e-6)

    def test_quadratic_needs_three_distinct_x(self):
        """两个不同 x 的重复数据不能确定唯一抛物线。"""
        x = np.array([0.0, 0.0, 1.0, 1.0])
        y = np.array([1.0, 2.0, 3.0, 4.0])
        with self.assertRaises(FitError) as ctx:
            fit(x, y, "quadratic")
        self.assertIn("distinct", str(ctx.exception))

    def test_linear_needs_two_distinct_x(self):
        with self.assertRaises(FitError):
            fit(np.array([2.0, 2.0, 2.0]), np.array([1.0, 2.0, 3.0]),
                "linear")

    def test_quadratic_with_repeated_but_enough_x(self):
        """三个不同 x、有重复点 —— 这是合法的。"""
        x = np.array([0.0, 0.0, 1.0, 2.0, 2.0])
        y = x ** 2 + 1.0
        result = fit(x, y, "quadratic")
        self.assertAlmostEqual(result.r_squared, 1.0, places=6)


class SubplotAnnotationTests(unittest.TestCase):
    def setUp(self):
        import matplotlib
        matplotlib.use("Agg")
        from matplotlib.figure import Figure
        self.Figure = Figure

    def test_each_subplot_gets_its_own_note(self):
        from core import csvdata as cd
        x = np.linspace(0.0, 4.0, 15)
        series = [
            (x, 2.0 * x + 1.0, "A", "x", "y"),
            (x, 0.5 * x ** 2 - 1.0, "B", "x", "y"),
        ]
        fig = self.Figure()
        cd.render(fig, series, cd.PlotSpec(fit="linear", separate=True))
        self.assertEqual(len(fig.axes), 2)
        for index, ax in enumerate(fig.axes):
            texts = [t.get_text() for t in ax.texts]
            self.assertEqual(len(texts), 1,
                             f"子图 {index} 应该有且只有一条说明")
            self.assertIn("R²", texts[0])

    def test_combined_layout_puts_all_notes_on_one_axes(self):
        from core import csvdata as cd
        x = np.linspace(0.0, 4.0, 15)
        series = [
            (x, 2.0 * x + 1.0, "A", "x", "y"),
            (x, -1.0 * x + 3.0, "B", "x", "y"),
        ]
        fig = self.Figure()
        cd.render(fig, series, cd.PlotSpec(fit="linear", separate=False))
        texts = [t.get_text() for t in fig.axes[0].texts]
        self.assertEqual(len(texts), 1)
        self.assertIn("A:", texts[0])
        self.assertIn("B:", texts[0])


class ConstantDataTests(unittest.TestCase):
    """常量 y 的 R² 必须先判"是否全相同"，不能靠 ss_tot 是否为 0。

    均值本身有舍入误差：10 个 1e-6 可能算出 ss_tot == 0（报 R²=1），
    20 个 1e-6 可能算出 1e-38（报 R²=-0.4）。两者都该是 undefined。
    """

    def test_constant_small_values_are_undefined_at_every_length(self):
        for count in (4, 5, 9, 10, 11, 15, 20, 50, 101):
            for value in (1e-6, 0.1, 1.0, 1e6, -3.5):
                x = np.arange(count, dtype=float)
                y = np.full(count, value)
                result = fit(x, y, "linear")
                self.assertIsNone(
                    result.r_squared,
                    f"{count} × {value!r} 的 R² 应该是 undefined，"
                    f"却得到 {result.r_squared}")
                self.assertIn("undefined", result.summary())

    def test_constant_values_are_undefined_for_all_models(self):
        x = np.linspace(0.0, 5.0, 12)
        y = np.full(12, 2e-7)
        for kind in ("linear", "quadratic"):
            result = fit(x, y, kind)
            self.assertIsNone(result.r_squared, kind)

    def test_near_constant_but_not_identical_still_gets_r_squared(self):
        """差一个 ulp 就不是常量 —— 这时 R² 是有定义的。"""
        x = np.arange(10, dtype=float)
        y = np.full(10, 1e-6)
        y[5] = np.nextafter(1e-6, 2e-6)
        result = fit(x, y, "linear")
        self.assertIsNotNone(result.r_squared)


class OffsetPrecisionTests(unittest.TestCase):
    """指数方程的参考原点不能被舍入成 1.7e+09。"""

    def test_equation_keeps_the_full_offset(self):
        x = 1700000000.0 + np.arange(5.0)
        y = np.exp(-(x - 1700000002.0))
        result = fit(x, y, "exponential")
        self.assertEqual(result.x_offset, 1700000002.0)
        self.assertIn("1700000002", result.equation,
                      f"方程把原点舍入掉了：{result.equation}")

    def test_equation_matches_the_prediction(self):
        """照图注上的方程手算，结果要和 predict 一致。"""
        import re
        x = 1700000000.0 + np.arange(5.0)
        y = np.exp(-(x - 1700000002.0))
        result = fit(x, y, "exponential")

        text = result.equation
        a = float(re.search(r"y = ([-\d.e+]+)·exp", text).group(1))
        b = float(re.search(r"exp\(([-\d.e+]+)·", text).group(1))
        offset = abs(float(
            re.search(r"\(x [−+] ?([-\d.e+]+)\)", text).group(1)))

        for value in x:
            from_equation = a * np.exp(b * (value - offset))
            self.assertAlmostEqual(
                float(from_equation), float(result.predict(value)),
                places=6,
                msg=f"x={value}: 方程算出 {from_equation}，"
                    f"predict 给出 {result.predict(value)}")

    def test_small_offset_is_not_padded_with_noise(self):
        """普通量级下不要出现 1.9999999999999998 这种尾巴。"""
        x = np.linspace(0.0, 4.0, 20)
        y = 3.0 * np.exp(0.5 * x)
        result = fit(x, y, "exponential")
        self.assertIn("(x − 2)", result.equation,
                      f"原点应显示为 2：{result.equation}")


class EquationReproducibilityTests(unittest.TestCase):
    """图注上的公式必须能复现曲线 —— 导出给别人看的时候尤其重要。"""

    @staticmethod
    def _evaluate(equation: str, x: float) -> float:
        """按方程文本求值（支持展开式与归一化式）。"""
        text = equation.strip()

        # 归一化形式：y = 4·u + 5    (u = (x − 1700000002) / 2)
        if '    (u = ' in text:
            body, _, definition = text.partition('    (u = ')
            definition = definition.rstrip(')')
            if ' / ' in definition:
                base, _, half_text = definition.rpartition(' / ')
                half = float(half_text)
            else:
                base, half = definition, 1.0
            # 方程写的是 (x − A)，所以 u = (x - A)/h，offset = +A。
            # 之前把符号用反了：− 给出 -A，于是 u 差了 2A。
            sign = 1.0 if '−' in base else -1.0
            offset = float(base.rstrip('])').split()[-1]) * sign
            u = (x - offset) / half
            expression = body[4:]
            expression = expression.replace('u²', '({0})**2'.format(u))
            expression = expression.replace('u', '({0})'.format(u))
            expression = (expression.replace('−', '-')
                          .replace('·', '*').replace('²', '**2'))
            return float(eval(expression, {'__builtins__': {}},
                              {'exp': math.exp}))

        # 展开形式：y = a·x² − b·x + c
        body = text[4:].replace('−', '-').replace('·', '*')
        body = body.replace('²', '**2')
        return float(eval(body, {'__builtins__': {}},
                          {'x': x, 'exp': math.exp}))

    def _assert_reproduces(self, result, x_values):
        for value in x_values:
            expected = float(result.predict(value))
            actual = self._evaluate(result.equation, value)
            tolerance = max(1e-6, abs(expected) * 1e-4)
            self.assertAlmostEqual(
                actual, expected, delta=tolerance,
                msg=('x={0}: equation gives {1}, curve gives {2}'
                     + chr(10) + '{3}').format(
                         value, actual, expected, result.equation))

    def test_large_offset_linear_equation_reproduces(self):
        x = 1700000000.0 + np.arange(5.0)
        y = np.array([1.0, 3.0, 5.0, 7.0, 9.0])
        result = fit(x, y, 'linear')
        self.assertAlmostEqual(result.r_squared, 1.0, places=6)
        self.assertIn('1700000002', result.equation,
                      'origin was rounded: {0}'.format(result.equation))
        self._assert_reproduces(result, x)

    def test_large_offset_quadratic_equation_reproduces(self):
        x = 1700000000.0 + np.arange(5.0)
        y = np.array([0.0, 1.0, 4.0, 9.0, 16.0])
        result = fit(x, y, 'quadratic')
        self.assertAlmostEqual(result.r_squared, 1.0, places=6)
        self.assertIn('1700000002', result.equation)
        self._assert_reproduces(result, x)

    def test_ordinary_magnitudes_keep_the_expanded_form(self):
        x = np.linspace(0.0, 10.0, 20)
        linear = fit(x, 2.0 * x + 1.0, 'linear')
        self.assertEqual(linear.equation, 'y = 2·x + 1')
        quad = fit(x, 0.8 * x ** 2 - 2.5 * x + 5.0, 'quadratic')
        self.assertNotIn('u', quad.equation,
                         'ordinary magnitudes must not fall back to the '
                         'normalised form')
        self._assert_reproduces(quad, x[:5])



    def test_linear_with_small_slope_and_large_offset(self):
        """斜率 0.0001、截距 -170000：两个系数都"不大"，但展开式失真。"""
        x = 1700000000.0 + np.arange(5.0)
        y = np.array([100.0, 200.0, 300.0, 400.0, 500.0])
        result = fit(x, y, 'linear')
        self.assertIn('u = ', result.equation,
                      '展开式在这里算不准，应该用归一化形式：'
                      + result.equation)
        self._assert_reproduces(result, x)

    def test_quadratic_at_ten_thousand_offset(self):
        x = 10000.0 + np.arange(5.0)
        y = np.array([500.0, 200.0, 100.0, 200.0, 500.0])
        result = fit(x, y, 'quadratic')
        self.assertIn('u = ', result.equation,
                      '展开式在这里算不准：' + result.equation)
        self._assert_reproduces(result, x)

    def test_scaling_y_does_not_change_the_choice(self):
        """同一组数据换成不同单位，公式形态应该一致。"""
        x = 1700000000.0 + np.arange(5.0)
        base = np.array([100.0, 200.0, 300.0, 400.0, 500.0])
        forms = set()
        for scale in (1.0, 1e-3, 1e-6, 1e3):
            result = fit(x, base * scale, 'linear')
            forms.add('u = ' in result.equation)
        self.assertEqual(len(forms), 1,
                         f'按系数大小判断会让结果随单位变化：{forms}')

    def test_exponential_equation_reproduces_at_large_offset(self):
        x = 1700000000.0 + np.arange(5.0)
        y = np.exp(-(x - 1700000002.0))
        result = fit(x, y, 'exponential')
        self.assertIn('1700000002', result.equation)
        self._assert_reproduces(result, x)
