"""拟合与决定系数的测试。

重点是**边界**：拟合最容易出错的地方不是算不对，而是在不适合的数据上
给出一个看起来很像样的 R²。
"""

from __future__ import annotations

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
        a, b = result.coefficients
        self.assertAlmostEqual(a, 3.0, places=6)
        self.assertAlmostEqual(b, 0.5, places=6)
        self.assertAlmostEqual(result.r_squared, 1.0, places=6)

    def test_negative_data_is_handled_with_a_sign(self):
        x = np.linspace(0.0, 3.0, 10)
        result = fit(x, -2.0 * np.exp(0.7 * x), "exponential")
        a, b = result.coefficients
        self.assertAlmostEqual(a, -2.0, places=6)
        self.assertAlmostEqual(b, 0.7, places=6)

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
