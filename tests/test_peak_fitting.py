"""Physical peak parameters, units, covariance, and the actual Plotter path."""
import math
import os
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("QT_API", "pyside6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import numpy as np
from core.fitting import fit, FitError


def signal(x, kind, background=1.2, amplitude=3., center=.3, width=.7):
    z = (x-center)/width
    shape = 1/(1+z*z) if kind == "lorentzian" else np.exp(-.5*z*z)
    return background + amplitude*shape


class PeakTests(unittest.TestCase):
    def test_exact_peaks_and_dips_with_background(self):
        x = np.linspace(-5, 5, 201)
        for kind in ("lorentzian", "gaussian"):
            for amplitude in (3., -3.):
                with self.subTest(kind=kind, amplitude=amplitude):
                    y = signal(x, kind, amplitude=amplitude)
                    result = fit(x, y, kind)
                    np.testing.assert_allclose(result.coefficients, (1.2, amplitude, .3, .7), atol=1e-7)
                    np.testing.assert_allclose(result.predict(x), y, atol=1e-8)
                    self.assertAlmostEqual(result.r_squared, 1.)
                    self.assertEqual(result.diagnostics, ())
                    self.assertIsNotNone(result.standard_errors)

    def test_fwhm_means_half_the_height_above_background(self):
        for kind in ("lorentzian", "gaussian"):
            result = fit(np.linspace(-5, 5, 201), signal(np.linspace(-5, 5, 201), kind), kind)
            baseline, amplitude, center, width = result.coefficients
            expected = 2*width if kind == "lorentzian" else 2*math.sqrt(2*math.log(2))*width
            self.assertAlmostEqual(result.fwhm, expected)
            np.testing.assert_allclose(result.predict(np.array([center-result.fwhm/2, center+result.fwhm/2])),
                                       baseline+amplitude/2, atol=1e-7)

    def test_noisy_parameters_have_finite_positive_uncertainties(self):
        rng = np.random.default_rng(42)
        x = np.linspace(-5, 5, 301)
        for kind in ("lorentzian", "gaussian"):
            y = signal(x, kind) + rng.normal(0, .03, len(x))
            result = fit(x, y, kind)
            self.assertIsNotNone(result.standard_errors)
            errors = np.array(result.standard_errors)
            self.assertTrue(np.all(np.isfinite(errors) & (errors > 0)))
            self.assertTrue(np.all(np.abs(np.array(result.coefficients)-[1.2, 3., .3, .7]) < 5*errors))
            self.assertGreater(result.r_squared, .99)
            self.assertIn("FWHM", result.summary())

    def test_timestamp_and_power_units_preserve_parameters_and_covariance(self):
        rng = np.random.default_rng(7)
        x = np.linspace(-5, 5, 201)
        for kind in ("lorentzian", "gaussian"):
            y = signal(x, kind) + rng.normal(0, .02, len(x))
            reference = fit(x, y, kind)
            scaled = fit(1.7e9+x, y*1e-6, kind)
            np.testing.assert_allclose(scaled.predict(1.7e9+x), reference.predict(x)*1e-6, atol=2e-12)
            self.assertAlmostEqual(scaled.coefficients[2]-1.7e9, reference.coefficients[2], delta=3e-7)
            np.testing.assert_allclose(scaled.standard_errors,
                                       np.array(reference.standard_errors)*[1e-6, 1e-6, 1., 1.], rtol=1e-4)

    def test_x_unit_conversion_and_manual_initial_values(self):
        x = np.linspace(-5, 5, 201)*1e-6
        for kind in ("lorentzian", "gaussian"):
            y = signal(x/1e-6, kind)*1e-9
            result = fit(x, y, kind, initial={"background": 1e-9, "amplitude": 2e-9,
                                             "center": 0., "width": 1e-6})
            np.testing.assert_allclose(result.coefficients, [1.2e-9, 3e-9, .3e-6, .7e-6], rtol=1e-6)

    def test_repeated_and_unsorted_samples_are_supported(self):
        x = np.repeat(np.linspace(-5, 5, 51), 2)[::-1]
        for kind in ("lorentzian", "gaussian"):
            result = fit(x, signal(x, kind), kind)
            self.assertAlmostEqual(result.coefficients[3], .7, places=6)

    def test_unidentifiable_or_invalid_inputs_are_rejected(self):
        for kind in ("lorentzian", "gaussian"):
            for x, y in [(np.arange(4.), np.arange(4.)),
                         (np.repeat(np.arange(4.), 3), np.arange(12.)),
                         (np.arange(10.), np.full(10, 1e-6))]:
                with self.subTest(kind=kind), self.assertRaises(FitError):
                    fit(x, y, kind)
            x = np.linspace(-5, 5, 51)
            for initial in ({"width": 0}, {"width": -1}, {"center": 10},
                            {"width": np.nan}, {"amplitude": np.inf}, {"typo": 1}):
                with self.subTest(kind=kind, initial=initial), self.assertRaises(FitError):
                    fit(x, signal(x, kind), kind, initial=initial)

    def test_solver_failure_becomes_a_fit_error(self):
        x = np.linspace(-5, 5, 51)
        with patch("scipy.optimize.curve_fit", side_effect=RuntimeError("evaluation limit")):
            with self.assertRaisesRegex(FitError, "did not converge"):
                fit(x, signal(x, "lorentzian"), "lorentzian")

    def test_unresolved_linewidth_does_not_report_false_precision(self):
        x = np.linspace(-5, 5, 101)
        result = fit(x, signal(x, "lorentzian", center=0, width=.005), "lorentzian")
        self.assertIsNone(result.standard_errors)
        self.assertIn("unresolved", result.summary())


class PeakRenderTests(unittest.TestCase):
    def test_narrow_resolved_peak_is_not_missed_by_preview_grid(self):
        from matplotlib.figure import Figure
        from core.csvdata import render, PlotSpec
        x = np.linspace(-1, 1, 10001)
        y = signal(x, "gaussian", center=.12345, width=.001)
        fig = Figure()
        render(fig, [(x, y, "narrow", "x", "y")], PlotSpec(fit="gaussian"))
        peak_line = fig.axes[0].lines[1]
        self.assertAlmostEqual(float(np.max(peak_line.get_ydata())), 4.2, places=5)

    def test_parameters_and_residuals_survive_render_and_export(self):
        from matplotlib.figure import Figure
        from core.csvdata import render, PlotSpec
        import io
        x = np.linspace(-5, 5, 101)
        y = signal(x, "gaussian") + .01*np.sin(x*7)
        fig = Figure()
        render(fig, [(x, y, "spectrum", "frequency", "power")],
               PlotSpec(fit="gaussian", fit_residuals=True, legend=False, grid=False))
        self.assertEqual(len(fig.axes), 2)
        self.assertIn("FWHM", fig.axes[0].texts[0].get_text())
        self.assertEqual(fig.axes[1].get_ylabel(), "Residual")
        expected = y-fit(x, y, "gaussian").predict(x)
        np.testing.assert_allclose(fig.axes[1].lines[1].get_ydata(), expected, atol=1e-12)
        output = io.BytesIO()
        fig.savefig(output, format="png")
        self.assertTrue(output.getvalue().startswith(b"\x89PNG"))

    def test_each_separate_series_keeps_its_own_residual_and_note(self):
        from matplotlib.figure import Figure
        from core.csvdata import render, PlotSpec
        x = np.linspace(-5, 5, 101)
        fig = Figure()
        render(fig, [(x, signal(x, "lorentzian"), "A", "x", "y"),
                     (x, signal(x, "lorentzian", amplitude=-3), "B", "x", "y")],
               PlotSpec(fit="lorentzian", separate=True, fit_residuals=True))
        self.assertEqual(len(fig.axes), 4)
        self.assertIn("A:", fig.axes[0].texts[0].get_text())
        self.assertIn("B:", fig.axes[2].texts[0].get_text())
        self.assertLess(np.max(np.abs(fig.axes[3].lines[1].get_ydata())), 1e-8)

    def test_failed_fit_keeps_the_data_and_prepared_fit_is_not_recomputed(self):
        from matplotlib.figure import Figure
        from core.csvdata import render, PlotSpec
        x = np.linspace(-5, 5, 101)
        y = signal(x, "gaussian")
        result = fit(x, y, "gaussian")
        fig = Figure()
        with patch("core.fitting.fit", side_effect=AssertionError("must not refit on GUI thread")):
            render(fig, [(x, y, "A", "x", "y")], PlotSpec(fit="gaussian"), fit_results=[result])
        render(fig, [(x, np.ones_like(x), "constant", "x", "y")], PlotSpec(fit="gaussian"))
        self.assertEqual(len(fig.axes[0].lines), 1)
        self.assertIn("Constant", fig.axes[0].texts[0].get_text())


try:
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, "PySide6 not available")
class PeakGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_page(self):
        import pandas as pd
        from ui.pages.plotter_page import PlotterPage
        page = PlotterPage()
        x = np.linspace(-5, 5, 101)
        page.df = pd.DataFrame({"x": x, "power": signal(x, "lorentzian")})
        page.columns = list(page.df.columns)
        page._populate_columns()
        page.fit_box.setCurrentIndex(page.fit_box.findData("lorentzian"))
        def cleanup():
            from tests import wait_idle
            self.assertTrue(wait_idle())
            page.close()
            page.deleteLater()
        self.addCleanup(cleanup)
        return page

    def spin(self, predicate):
        deadline = time.monotonic()+5
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.002)
        self.assertTrue(predicate())

    def test_actual_plot_button_and_manual_width_validation(self):
        page = self.make_page()
        page.fit_initial_edits["width"].setText("0.5")
        page.plot_btn.click()
        self.spin(lambda: page.plot_btn.isEnabled())
        self.assertEqual(len(page.figure.axes), 2)
        self.assertIn("gamma", page.figure.axes[0].texts[0].get_text())
        page.fit_box.setCurrentIndex(page.fit_box.findData("gaussian"))
        self.assertEqual(page.fit_width_label.text(), "sigma:")
        page.fit_initial_edits["width"].setText("-1")
        with patch("ui.pages.plotter_page.QMessageBox.warning") as warning:
            page.plot_btn.click()
            warning.assert_called_once()

    def test_clear_and_close_discard_slow_results_and_fit_runs_in_worker(self):
        for action in ("clear", "close"):
            page = self.make_page()
            entered, release = threading.Event(), threading.Event()
            threads = []
            original = fit
            def held(*args, **kwargs):
                threads.append(threading.get_ident())
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("review gate timed out")
                return original(*args, **kwargs)
            try:
                with patch("core.fitting.fit", held):
                    page.plot_btn.click()
                    self.spin(entered.is_set)
                    page.clear_btn.click() if action == "clear" else page.close()
                    release.set()
                    from tests import wait_idle
                    self.assertTrue(wait_idle())
            finally:
                release.set()
            self.assertNotEqual(threads[0], threading.get_ident())
            self.assertFalse(page.figure.axes)
