"""Standalone calculators: fitting math, registry and hub wiring.

The Lorentzian app is Tkinter and cannot open a window in this environment, so
the tests cover the parts that decide the numbers: the model, the initial-guess
heuristic, the bounded/limited fit, and the diagnostics. One regression pins the
optimizer-tolerance bug found while porting: with parameter scaling in place, a
loose ``gtol`` stopped the fit at the starting values.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from calculators import lorentzian_fit_app as L  # noqa: E402


def _synth(seed=7, center=637.2, half_width=0.25):
    rng = np.random.default_rng(seed)
    x = np.linspace(635.0, 639.0, 600)
    y = (1e-7 + 3e-6 / (1 + ((x - center) / half_width) ** 2)
         + rng.normal(0, 2e-8, x.size))
    return x, y


class LorentzianModelTests(unittest.TestCase):
    def test_peak_and_baseline(self):
        self.assertAlmostEqual(L.lorentzian(637.2, 0.0, 1.0, 637.2, 0.5), 1.0)
        # 距离 HWHM 处降到一半
        self.assertAlmostEqual(
            L.lorentzian(637.7, 0.0, 1.0, 637.2, 0.5), 0.5, places=12)
        # 远处趋近背景
        self.assertAlmostEqual(
            L.lorentzian(680.0, 0.1, 1.0, 637.2, 0.5), 0.1, delta=2e-4)

    def test_negative_amplitude_is_a_dip(self):
        """A 可以为负 —— 吸收线也是同一个模型。"""
        self.assertLess(L.lorentzian(637.2, 0.0, -1.0, 637.2, 0.5), 0.0)


class InitialGuessTests(unittest.TestCase):
    def test_close_to_truth(self):
        x, y = _synth()
        p = L.initial_guess(x, y)
        self.assertAlmostEqual(p[2], 637.2, delta=0.05)
        self.assertAlmostEqual(p[3], 0.25, delta=0.15)

    def test_positive_gamma_always(self):
        x, y = _synth()
        self.assertGreater(L.initial_guess(x, y)[3], 0.0)

    def test_dip_gets_negative_amplitude(self):
        x, y = _synth()
        p = L.initial_guess(x, 2.0 - (y - y.min()))
        self.assertLess(p[1], 0.0)


class ValidationTests(unittest.TestCase):
    def test_needs_five_distinct_x(self):
        with self.assertRaises(ValueError):
            L.validate_data(np.array([0.0, 1.0, 1.0, 2.0, 2.0]),
                            np.array([0.0, 1.0, 2.0, 3.0, 4.0]))

    def test_needs_nonconstant_y(self):
        with self.assertRaises(ValueError):
            L.validate_data(np.arange(6.0), np.ones(6))

    def test_bounds_must_be_strictly_ordered(self):
        lower, upper = L.default_bounds(np.arange(10.0))
        lower[0] = 5.0
        upper[0] = 5.0
        with self.assertRaises(ValueError) as ctx:
            L.validate_bounds(lower, upper)
        self.assertIn("strictly below", str(ctx.exception))

    def test_hwhm_minimum_must_be_positive(self):
        lower, upper = L.default_bounds(np.arange(10.0))
        lower[3] = 0.0
        with self.assertRaises(ValueError):
            L.validate_bounds(lower, upper)


class StartProjectionTests(unittest.TestCase):
    def test_free_values_are_clipped(self):
        lower, upper = L.default_bounds(np.arange(10.0))
        p = np.array([0.0, 1.0, 100.0, 1.0])   # 中心远在范围外
        out, adjusted = L.prepare_start(p, np.array([False] * 4), lower, upper)
        self.assertLessEqual(out[2], upper[2])
        self.assertIn("Center x0", adjusted)

    def test_locked_outside_bounds_is_an_error(self):
        lower, upper = L.default_bounds(np.arange(10.0))
        p = np.array([0.0, 1.0, 100.0, 1.0])
        with self.assertRaises(ValueError) as ctx:
            L.prepare_start(p, np.array([False, False, True, False]),
                            lower, upper)
        self.assertIn("Locked values outside bounds", str(ctx.exception))

    def test_locked_values_are_never_modified(self):
        lower, upper = L.default_bounds(np.arange(10.0))
        p = np.array([0.0, 1.0, 5.0, 1.0])
        out, _ = L.prepare_start(p, np.array([True] * 4), lower, upper)
        np.testing.assert_array_equal(out[2], 5.0)


class FitTests(unittest.TestCase):
    def test_converges_to_the_true_peak(self):
        """回归：缩放 + 宽松 gtol 曾让拟合停在初值不动。"""
        x, y = _synth()
        start = L.initial_guess(x, y)
        result, errors, nfev, msg = L.fit_model(
            x, y, start, np.array([False] * 4, bool))
        self.assertAlmostEqual(result[2], 637.2, delta=0.01)
        self.assertAlmostEqual(result[3], 0.25, delta=0.02)
        self.assertGreater(nfev, 1,
                           "一步就返回说明 gtol 太松，参数没被优化")
        _, sse, r2 = L.metrics(x, y, result)
        self.assertGreater(r2, 0.99)
        # 四个参数都是自由的，协方差应该给每一项一个有限误差 ——
        # 包括基线。之前无条件把 errors[0] 清成 NaN，GUI 会显示 ± nan。
        self.assertTrue(np.all(np.isfinite(errors)),
                        f'自由参数的误差应全部有限: {errors}')

    def test_every_tolerance_converges(self):
        x, y = _synth()
        start = L.initial_guess(x, y)
        for tol in ("1e-8", "1e-10", "1e-12"):
            with self.subTest(tol=tol):
                result, _e, _n, _m = L.fit_model(
                    x, y, start, np.array([False] * 4, bool), float(tol))
                self.assertAlmostEqual(result[2], 637.2, delta=0.01)

    def test_locked_parameter_is_exactly_held(self):
        x, y = _synth()
        start = np.array([1e-7, 3e-6, 637.0, 0.2])
        locked = np.array([True, False, False, False])
        result, errors, _n, _m = L.fit_model(x, y, start, locked)
        self.assertEqual(result[0], 1e-7,
                         "锁定的参数必须严格不变")
        self.assertTrue(np.isnan(errors[0]), "锁定参数没有不确定度")

    def test_all_locked_is_refused(self):
        x, y = _synth()
        with self.assertRaises(ValueError):
            L.fit_model(x, y, np.array([0.0, 1.0, 637.0, 0.2]),
                        np.array([True] * 4, bool))

    def test_negative_hwhm_is_refused(self):
        x, y = _synth()
        with self.assertRaises(ValueError):
            L.fit_model(x, y, np.array([0.0, 1.0, 637.0, -1.0]),
                        np.array([False] * 4, bool))


class WarningTests(unittest.TestCase):
    def test_unresolved_width_is_flagged(self):
        x = np.arange(50.0)
        y = np.exp(-(x - 25.0) ** 2)
        p = np.array([0.0, 1.0, 25.0, 0.01])     # 远小于采样间隔
        errors = np.full(4, 0.01)
        notes = L.fit_warnings(x, p, errors, np.array([False] * 4, bool),
                               *L.default_bounds(x))
        self.assertTrue(any("sampling intervals" in n for n in notes))

    def test_center_outside_data_is_flagged(self):
        x = np.arange(50.0)
        p = np.array([0.0, 1.0, 500.0, 2.0])
        errors = np.full(4, 0.01)
        notes = L.fit_warnings(x, p, errors, np.array([False] * 4, bool),
                               *L.default_bounds(x))
        self.assertTrue(any("extrapolation" in n for n in notes))


class RegistryTests(unittest.TestCase):
    def test_registry_has_the_lorentzian_calculator(self):
        from calculators import CALCULATORS, all_calculators
        self.assertIn("lorentzian_fit", CALCULATORS)
        entry = CALCULATORS["lorentzian_fit"]
        self.assertEqual(entry.module, "calculators.lorentzian_fit_app")
        self.assertTrue(entry.implemented)
        self.assertEqual([e.key for e in all_calculators()],
                         ["error_propagation", "lorentzian_fit"])

    def test_registry_has_the_error_propagation_calculator(self):
        from calculators import CALCULATORS, all_calculators
        self.assertIn("error_propagation", CALCULATORS)
        entry = CALCULATORS["error_propagation"]
        self.assertEqual(entry.title, "Error Propagation")
        self.assertEqual(entry.module, "calculators.error_propagation_app")
        self.assertTrue(entry.implemented)
        self.assertEqual(all_calculators()[0].key, "error_propagation")

    def test_module_declares_main(self):
        self.assertTrue(callable(L.main))

    def test_page_is_registered(self):
        from ui.main_window import PAGES
        keys = [page[0] for page in PAGES]
        self.assertIn("calculators", keys)
        spec = dict((page[0], page) for page in PAGES)["calculators"]
        self.assertEqual(spec[1], "Other Calculators")
        self.assertEqual(spec[3],
                         "ui.pages.calculators_hub_page:CalculatorsHubPage")


class HubPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_hub_lists_the_registered_calculators(self):
        from ui.pages.calculators_hub_page import CalculatorsHubPage
        from calculators import CALCULATORS, all_calculators
        page = CalculatorsHubPage()
        try:
            self.assertEqual(len(page._cards), len(CALCULATORS))
            self.assertEqual(page._cards[0]._entry.key, "error_propagation")
            self.assertTrue(page._cards[0].button.isEnabled())
            self.assertEqual(
                [card._entry.key for card in page._cards],
                [entry.key for entry in all_calculators()])
        finally:
            page.deleteLater()


class CrossUnitConsistencyTests(unittest.TestCase):
    """同一条曲线换单位后必须得到同样的结果。

    回归：y 在 nW 量级时，曲线拟合的 cost 已经小到 1e-18，相对容差第一
    次评估就满足，参数停在初值上 —— 一个看不出问题的"假收敛"。
    """

    def _fit_scaled(self, factor):
        rng = np.random.default_rng(7)
        x = np.linspace(635.0, 639.0, 600)
        base = 1e-7 + 3e-6 / (1 + ((x - 637.2) / 0.25) ** 2)
        y = (base + rng.normal(0, 2e-8, x.size)) * factor
        start = L.initial_guess(x, y)
        result, errors, nfev, _msg = L.fit_model(
            x, y, start, np.array([False] * 4, bool))
        return x, y, result, errors, nfev

    def test_all_scales_reach_the_same_peak(self):
        results = {}
        for label, factor in (("W", 1.0), ("nW", 1e-3), ("pW", 1e-6)):
            with self.subTest(scale=label):
                _x, _y, result, _e, nfev = self._fit_scaled(factor)
                self.assertGreater(nfev, 1,
                                   f"{label}: 一步就停，说明没真正优化")
                self.assertAlmostEqual(result[2], 637.2, delta=0.01)
                self.assertAlmostEqual(result[3], 0.25, delta=0.02)
                results[label] = (result[2], result[3])
        centres = [v[0] for v in results.values()]
        widths = [v[1] for v in results.values()]
        self.assertLess(max(centres) - min(centres), 1e-6,
                        f"换单位改变了峰位: {results}")
        self.assertLess(max(widths) - min(widths), 1e-6,
                        f"换单位改变了线宽: {results}")

    def test_amplitudes_scale_with_the_data(self):
        """还原后的 A 必须跟着单位走，不是永远 3e-6。"""
        _x, _y, wide, _e, _n = self._fit_scaled(1.0)
        _x2, _y2, narrow, _e2, _n2 = self._fit_scaled(1e-3)
        self.assertAlmostEqual(wide[1] / narrow[1], 1e3, delta=1e-2)


class ColumnReadingTests(unittest.TestCase):
    """_read_columns 是纯函数，可以在没有 Tkinter 的情况下测。"""

    def test_rejects_identical_columns(self):
        import pandas as pd
        frame = pd.DataFrame({"a": [1, 2, 3], "b": [4, 5, 6]})
        with self.assertRaises(ValueError):
            L.App._read_columns(frame, "a", "a")

    def test_rejects_too_few_distinct_x(self):
        import pandas as pd
        frame = pd.DataFrame({"x": [1, 1, 1], "y": [2, 3, 4]})
        with self.assertRaises(ValueError):
            L.App._read_columns(frame, "x", "y")

    def test_rejects_non_numeric(self):
        import pandas as pd
        frame = pd.DataFrame({"x": list(range(10)),
                              "y": ["bad"] * 10})
        with self.assertRaises(ValueError):
            L.App._read_columns(frame, "x", "y")

    def test_sorts_and_drops_non_finite_rows(self):
        import pandas as pd
        frame = pd.DataFrame({
            "x": [6.0, 1.0, 2.0, 5.0, 4.0, 3.0, float("nan")],
            "y": [60.0, 10.0, 20.0, 50.0, 40.0, 30.0, 99.0],
        })
        array = L.App._read_columns(frame, "x", "y")
        self.assertEqual(array.shape, (6, 2))
        self.assertEqual(list(array[:, 0]), [1.0, 2.0, 3.0, 4.0, 5.0, 6.0])


class WeakPeakTests(unittest.TestCase):
    """极低对比度的峰：背景不能主导归一化尺度。

    回归：基线 1、峰高 2e-9、真值 HWHM 0.25 时，只按 ptp(y) 归一化会让
    尺度被背景吃掉，拟合线宽偏到 0.2666。先中心化再按起伏尺度归一化后
    可以回到 0.25。
    """

    def _run(self, noise=0.0, seed=3):
        rng = np.random.default_rng(seed)
        x = np.linspace(635.0, 639.0, 600)
        peak = 2e-9 / (1 + ((x - 637.2) / 0.25) ** 2)
        y = 1.0 + peak + (rng.normal(0, noise, x.size) if noise else 0.0)
        start = L.initial_guess(x, y)
        return L.fit_model(x, y, start, np.array([False] * 4, bool))

    def test_width_is_recovered_against_a_huge_baseline(self):
        result, _e, nfev, _m = self._run()
        self.assertGreater(nfev, 1, "一步就停，说明归一化没起作用")
        self.assertAlmostEqual(result[3], 0.25, delta=0.002,
                               msg=f"线宽被背景带偏: {result[3]}")
        self.assertAlmostEqual(result[2], 637.2, delta=0.002)
        self.assertAlmostEqual(result[0], 1.0, places=6,
                               msg="背景值应该还原回去")
        self.assertAlmostEqual(result[1], 2e-9, delta=1e-12)

    def test_width_survives_a_little_noise(self):
        result, _e, _n, _m = self._run(noise=2e-11)
        self.assertAlmostEqual(result[3], 0.25, delta=0.01)


class MultiColumnCsvTests(unittest.TestCase):
    """多列 CSV：只要有一对可用列就要能加载，不能强求前两列。"""

    def _frame(self):
        import pandas as pd
        import numpy as np
        x = np.linspace(635.0, 639.0, 300)
        return pd.DataFrame({
            "timestamp": np.arange(300) * 0.1,          # 单调但无意义
            "detuning": x,
            "power": 1e-7 + 3e-6 / (1 + ((x - 637.2) / 0.25) ** 2),
        })

    def test_detuning_and_power_are_usable(self):
        frame = self._frame()
        array = L.App._read_columns(frame, "detuning", "power")
        self.assertEqual(array.shape[1], 2)
        self.assertAlmostEqual(float(array[0, 0]), 635.0)

    def test_timestamp_and_detuning_is_still_a_valid_pair(self):
        """前两列也是合法的一对 —— 不能因为"默认选择"而拒绝整份文件。"""
        frame = self._frame()
        array = L.App._read_columns(frame, "timestamp", "detuning")
        self.assertEqual(array.shape[0], 300)

    def test_any_usable_pair_detects_the_good_pair(self):
        frame = self._frame()
        columns = list(frame.columns)
        self.assertTrue(L.App._any_usable_pair(frame, columns))

    def test_no_usable_pair_is_rejected(self):
        import pandas as pd
        frame = pd.DataFrame({
            "a": ["x"] * 10,
            "b": ["y"] * 10,
        })
        self.assertFalse(L.App._any_usable_pair(frame, list(frame.columns)))


if __name__ == "__main__":
    unittest.main()


class BaselineErrorTests(unittest.TestCase):
    """自由拟合时基线误差必须保留。

    回归：曾经无条件执行 errors[0] = np.nan，含噪数据拟合正常但 GUI 显示
    ± nan，CSV 那一列是空的，还误触发不确定度警告。
    """

    def _fit(self, locked):
        rng = np.random.default_rng(7)
        x = np.linspace(635.0, 639.0, 600)
        y = (1e-7 + 3e-6 / (1 + ((x - 637.2) / 0.25) ** 2)
             + rng.normal(0, 2e-8, x.size))
        start = np.array([1e-7, 3e-6, 637.0, 0.2])
        return L.fit_model(x, y, start, np.asarray(locked, bool))

    def test_free_baseline_has_a_finite_error(self):
        _result, errors, _n, _m = self._fit([False] * 4)
        self.assertTrue(np.isfinite(errors[0]),
                        f"自由基线没有误差: {errors}")
        self.assertGreater(errors[0], 0.0)
        self.assertTrue(np.all(np.isfinite(errors)))

    def test_locked_baseline_has_no_error(self):
        result, errors, _n, _m = self._fit([True, False, False, False])
        self.assertTrue(np.isnan(errors[0]),
                        "锁定的参数不应有误差")
        self.assertEqual(result[0], 1e-7)


class LargeAbsoluteXTests(unittest.TestCase):
    """大绝对频率、小扫描范围。

    回归：x 在 5e14 Hz 附近、线宽 2.5e4 Hz 时，如果模型在原始坐标上求值，
    curve_fit 的数值差分步长会被浮点舍入吞掉 —— 梯度读成 0，拟合停在初值
    上并报告"中心误差 0 Hz"。现在全程在归一化坐标上计算。
    """

    BASE = 5e14
    OFFSET = 20370.0
    WIDTH = 25000.0

    def _data(self):
        x = self.BASE + np.linspace(-2e5, 2e5, 500)
        y = 1.0 + 2.0 / (1 + ((x - (self.BASE + self.OFFSET))
                              / self.WIDTH) ** 2)
        return x, y

    def test_recovers_a_narrow_line_on_a_huge_carrier(self):
        x, y = self._data()
        start = L.initial_guess(x, y)
        result, errors, nfev, _m = L.fit_model(
            x, y, start, np.array([False] * 4, bool))
        self.assertGreater(nfev, 1, "一步就停，说明梯度被舍入吃掉了")
        self.assertAlmostEqual(result[2] - self.BASE, self.OFFSET,
                               delta=1.0)
        self.assertAlmostEqual(result[3], self.WIDTH, delta=1.0)
        # 误差必须是有意义的正数，不能是 0 或 NaN
        self.assertGreater(errors[2], 0.0)
        self.assertTrue(np.isfinite(errors[2]))

    def test_recovers_from_a_far_off_start(self):
        x, y = self._data()
        start = np.array([0.0, 1.0, self.BASE + 100000.0, 80000.0])
        result, _e, _n, _m = L.fit_model(
            x, y, start, np.array([False] * 4, bool))
        self.assertAlmostEqual(result[2] - self.BASE, self.OFFSET,
                               delta=1.0)
        self.assertAlmostEqual(result[3], self.WIDTH, delta=1.0)

    def test_matches_the_detuning_version(self):
        """先把绝对频率减掉，结果必须一致。"""
        x, y = self._data()
        direct, _e, _n, _m = L.fit_model(
            x, y, L.initial_guess(x, y), np.array([False] * 4, bool))
        detuned, _e2, _n2, _m2 = L.fit_model(
            x - self.BASE, y, L.initial_guess(x - self.BASE, y),
            np.array([False] * 4, bool))
        self.assertAlmostEqual(direct[2] - self.BASE, detuned[2], delta=1.0)
        self.assertAlmostEqual(direct[3], detuned[3], delta=1.0)

    def test_locked_centre_is_held_on_a_huge_carrier(self):
        x, y = self._data()
        start = np.array([1.0, 2.0, self.BASE + self.OFFSET, self.WIDTH / 2])
        locked = np.array([False, False, True, False])
        result, errors, _n, _m = L.fit_model(x, y, start, locked)
        self.assertEqual(result[2], self.BASE + self.OFFSET,
                         "锁定中心必须严格不变")
        self.assertTrue(np.isnan(errors[2]))
        self.assertAlmostEqual(result[3], self.WIDTH, delta=50.0)
