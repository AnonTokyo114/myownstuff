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
        self.assertTrue(np.all(np.isfinite(errors)))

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
        self.assertEqual([e.key for e in all_calculators()], ["lorentzian_fit"])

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
        from calculators import CALCULATORS
        page = CalculatorsHubPage()
        try:
            self.assertEqual(len(page._cards), len(CALCULATORS))
            self.assertEqual(page._cards[0]._entry.key, "lorentzian_fit")
            self.assertTrue(page._cards[0].button.isEnabled())
        finally:
            page.deleteLater()


if __name__ == "__main__":
    unittest.main()
