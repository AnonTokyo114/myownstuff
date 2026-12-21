"""X selection without view changes; explicit zoom, fitting and lifecycle."""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402
from matplotlib.backend_bases import MouseEvent  # noqa: E402

from core import fitting as fit_mod  # noqa: E402


def _app():
    return QApplication.instance() or QApplication([])


class SelectionDataTests(unittest.TestCase):
    def test_select_x_range_is_closed_finite_and_keeps_duplicates(self):
        x = np.array([3.0, 1.0, np.nan, 2.0, 2.0, 4.0, np.inf])
        y = np.array([30.0, 10.0, 99.0, 20.0, 21.0, 40.0, 1.0])
        xs, ys, count, distinct = fit_mod.select_x_range(x, y, 2.0, 3.0)
        np.testing.assert_array_equal(xs, [3.0, 2.0, 2.0])
        np.testing.assert_array_equal(ys, [30.0, 20.0, 21.0])
        self.assertEqual((count, distinct), (3, 2))

    def test_required_distinct_x_by_model(self):
        self.assertEqual(fit_mod.required_distinct_x("linear"), 2)
        self.assertEqual(fit_mod.required_distinct_x("exponential"), 2)
        self.assertEqual(fit_mod.required_distinct_x("quadratic"), 3)
        self.assertEqual(fit_mod.required_distinct_x("lorentzian"), 5)
        self.assertEqual(fit_mod.required_distinct_x("gaussian"), 5)

    def test_select_x_range_filters_invalid_y_and_rejects_bad_ranges(self):
        xs, ys, count, distinct = fit_mod.select_x_range(
            [0.0, 1.0, 2.0], [1.0, np.nan, 3.0], 0.0, 2.0)
        np.testing.assert_array_equal(xs, [0.0, 2.0])
        np.testing.assert_array_equal(ys, [1.0, 3.0])
        self.assertEqual((count, distinct), (2, 2))
        with self.assertRaises(fit_mod.FitError):
            fit_mod.select_x_range([0, 1], [0, 1], 2, 1)
        with self.assertRaises(fit_mod.FitError):
            fit_mod.select_x_range(["a"], [1], 0, 1)


class PlotterSelectionGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def cleanup_page(self, page):
        try:
            page.cleanup()
        except Exception:                            # noqa: BLE001
            pass
        try:
            page.close()
        except Exception:                            # noqa: BLE001
            pass
        page.deleteLater()
        self.app.processEvents()

    def make_page(self, df):
        from ui.pages.plotter_page import PlotterPage
        page = PlotterPage()
        self.addCleanup(self.cleanup_page, page)
        page.df = df
        page.columns = list(df.columns)
        page._populate_columns()
        self.app.processEvents()
        return page

    def plot(self, page, fit="none"):
        page.fit_box.setCurrentIndex(page.fit_box.findData(fit))
        page.plot_data()
        self.app.processEvents()
        page.canvas.draw()
        return page.figure.axes

    def wait(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.002)
        return predicate()

    def box_pixels(self, page, x0, x1, ax_index=0, y_frac=(.2, .8)):
        page.canvas.draw()
        ax = page._data_axes[ax_index]
        ylo, yhi = ax.get_ylim()
        y0 = ylo + (yhi - ylo) * y_frac[0]
        y1 = ylo + (yhi - ylo) * y_frac[1]
        p0 = ax.transData.transform((x0, y0))
        p1 = ax.transData.transform((x1, y1))
        return ax, p0, p1

    def drag_pixels(self, page, p0, p1):
        press = MouseEvent(
            "button_press_event", page.canvas, float(p0[0]), float(p0[1]),
            button=1)
        release = MouseEvent(
            "button_release_event", page.canvas, float(p1[0]), float(p1[1]),
            button=1)
        page.toolbar._zoom_pan_handler(press)
        page.toolbar._zoom_pan_handler(release)
        self.app.processEvents()

    def motion(self, page, p, buttons=None):
        event = MouseEvent(
            "motion_notify_event", page.canvas, float(p[0]), float(p[1]),
            buttons=buttons)
        page.canvas.callbacks.process("motion_notify_event", event)
        self.app.processEvents()

    def box(self, page, x0, x1, ax_index=0, y_frac=(.2, .8)):
        ax, p0, p1 = self.box_pixels(
            page, x0, x1, ax_index=ax_index, y_frac=y_frac)
        self.drag_pixels(page, p0, p1)
        return ax

    def test_default_x_selection_preserves_view_and_invalid_drags_do_nothing(self):
        x = np.linspace(0, 10, 101)
        page = self.make_page(pd.DataFrame({"x": x, "y": 2 * x + 1}))
        self.plot(page)
        self.assertTrue(page.toolbar.selecting_x)
        self.assertTrue(page.select_x_btn.isChecked())
        self.assertEqual(
            str(getattr(page.toolbar.mode, "name", page.toolbar.mode)).lower(),
            "none")
        initial_view = (page._data_axes[0].get_xlim(), page._data_axes[0].get_ylim())
        self.assertIn("No selection", page.selection_label.text())
        self.assertFalse(page.fit_selected_btn.isEnabled())

        ax = self.box(page, 2, 5)
        selection = page._selection
        self.assertIsNotNone(selection)
        self.assertEqual(selection.axes_index, 0)
        self.assertAlmostEqual(selection.xmin, 2, places=1)
        self.assertAlmostEqual(selection.xmax, 5, places=1)
        self.assertEqual((ax.get_xlim(), ax.get_ylim()), initial_view)
        self.assertTrue(page._selection_overlay)
        self.assertIn("Selected X range:", page.selection_label.text())
        _xf, _yf, count, distinct = fit_mod.select_x_range(
            x, 2 * x + 1, selection.xmin, selection.xmax)
        self.assertIn(f"Valid points: {count}", page.selection_label.text())
        self.assertIn(f"Distinct X: {distinct}", page.selection_label.text())

        before = (page._selection, ax.get_xlim(), ax.get_ylim())
        # Click: too small, no state change.
        self.drag_pixels(page, (300, 300), (300, 300))
        self.assertEqual(page._selection, before[0])
        self.assertEqual(tuple(ax.get_xlim()), before[1])
        self.assertEqual(tuple(ax.get_ylim()), before[2])
        # Tiny drag in one dimension: no state change.
        self.drag_pixels(page, (300, 300), (302, 330))
        self.assertEqual(page._selection, before[0])
        self.assertEqual(tuple(ax.get_xlim()), before[1])
        # Release outside the axes: no state change.
        p0 = ax.transData.transform((3.0, 5.0))
        self.drag_pixels(
            page, p0, (p0[0], ax.bbox.y0 - 10))
        self.assertEqual(page._selection, before[0])
        self.assertEqual(tuple(ax.get_xlim()), before[1])

        # Navigation is explicit and must not create/replace a fit selection.
        page.toolbar.pan()
        self.assertEqual(
            str(getattr(page.toolbar.mode, "name", page.toolbar.mode)).lower(),
            "pan")
        self.assertFalse(page.select_x_btn.isChecked())
        page.toolbar.zoom()
        self.assertEqual(
            str(getattr(page.toolbar.mode, "name", page.toolbar.mode)).lower(),
            "zoom")
        self.box(page, 6, 8)
        self.assertEqual(page._selection, selection)
        self.assertNotEqual(ax.get_xlim(), initial_view[0])
        self.assertFalse(page.select_x_btn.isChecked())
        page.toolbar.home()
        self.app.processEvents()
        self.assertEqual((ax.get_xlim(), ax.get_ylim()), initial_view)
        page.select_x_btn.click()
        self.assertTrue(page.toolbar.selecting_x)
        self.box(page, 6, 8)
        self.assertAlmostEqual(page._selection.xmin, 6, places=1)
        self.assertEqual((ax.get_xlim(), ax.get_ylim()), initial_view)

    def test_fit_full_and_selected_use_different_data_and_y_is_display_only(self):
        x = np.linspace(0, 10, 101)
        y = np.where(x <= 5, x, 5 + 3 * (x - 5))
        page = self.make_page(pd.DataFrame({"x": x, "y": y}))
        self.plot(page)
        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        page.fit_full_btn.click()
        self.assertTrue(self.wait(lambda: not page._fit_busy))
        full_state = page._active_fit
        self.assertEqual(full_state["mode"], "full")
        full_result = full_state["results"][0]
        self.assertEqual(full_result.points, 101)
        self.assertGreater(abs(full_result.coefficients[0] - 1.0), 0.2)

        # Dragging at a Y level away from the data still selects only by X;
        # the view and the full set of Y values remain unchanged.
        self.box(page, 1, 4, y_frac=(.75, .95))
        selection = page._selection
        _xf, _yf, count, distinct = fit_mod.select_x_range(
            x, y, selection.xmin, selection.xmax)
        page.fit_selected_btn.click()
        self.assertTrue(self.wait(lambda: not page._fit_busy))
        state = page._active_fit
        self.assertEqual(state["mode"], "selection")
        self.assertEqual(state["n"], count)
        self.assertEqual(state["distinct"], distinct)
        self.assertEqual(state["result"].points, count)
        self.assertAlmostEqual(state["result"].coefficients[0], 1.0, places=6)
        self.assertGreater(count, 25)
        note = page.figure.axes[0].texts[0].get_text()
        self.assertIn("Series: y vs x", note)
        self.assertIn("Model: linear", note)
        self.assertIn("X range:", note)
        self.assertIn(f"N={count}", note)
        fit_lines = [line for line in page.figure.axes[0].lines
                     if line.get_gid() == "plotter-fit-line"]
        self.assertEqual(len(fit_lines), 1)
        xdata = np.asarray(fit_lines[0].get_xdata())
        self.assertAlmostEqual(float(xdata.min()), selection.xmin, places=2)
        self.assertAlmostEqual(float(xdata.max()), selection.xmax, places=2)

    def test_selection_change_marks_fit_stale_clear_and_home_keep_state(self):
        x = np.linspace(0, 10, 101)
        page = self.make_page(pd.DataFrame({"x": x, "y": 2 * x + 1}))
        self.plot(page)
        initial_xlim = page._data_axes[0].get_xlim()
        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        self.box(page, 1, 4)
        page.fit_selected_btn.click()
        self.assertTrue(self.wait(lambda: not page._fit_busy))
        self.assertEqual(page._active_fit["mode"], "selection")
        self.assertFalse(page._active_fit["stale"])

        # A second X selection invalidates the previous selected fit without
        # modifying the viewport.
        ax = self.box(page, 2, 3)
        self.assertTrue(page._active_fit["stale"])
        self.assertIn("STALE", page.fit_status_label.text())
        note = page.figure.axes[0].texts[0].get_text()
        self.assertTrue(note.startswith("[STALE]"))

        selection = page._selection
        page.toolbar.home()
        self.app.processEvents()
        self.assertAlmostEqual(ax.get_xlim()[0], initial_xlim[0], places=6)
        self.assertAlmostEqual(ax.get_xlim()[1], initial_xlim[1], places=6)
        self.assertEqual(page._selection, selection)
        self.assertTrue(page._active_fit["stale"])

        view = (tuple(ax.get_xlim()), tuple(ax.get_ylim()))
        page.clear_selection_btn.click()
        self.app.processEvents()
        self.assertIsNone(page._selection)
        self.assertIn("No selection", page.selection_label.text())
        self.assertFalse(page.fit_selected_btn.isEnabled())
        self.assertEqual((tuple(ax.get_xlim()), tuple(ax.get_ylim())), view)
        self.assertEqual(page._active_fit["mode"], "selection")
        self.assertTrue(page._active_fit["stale"])

    def test_multi_axes_selection_belongs_to_its_axes(self):
        x = np.linspace(0, 10, 101)
        page = self.make_page(pd.DataFrame({
            "x": x, "a": 2 * x, "b": -x + 5}))
        page.layout_separate.setChecked(True)
        self.plot(page)
        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        ax0, ax1 = page._data_axes[:2]
        before = (ax0.get_xlim(), ax0.get_ylim(), ax1.get_xlim(), ax1.get_ylim())
        p0 = ax0.transData.transform((1.0, sum(ax0.get_ylim()) / 2))
        p1 = ax1.transData.transform((3.0, sum(ax1.get_ylim()) / 2))
        self.drag_pixels(page, p0, p1)
        self.assertIsNone(page._selection)
        self.assertEqual(
            (ax0.get_xlim(), ax0.get_ylim(), ax1.get_xlim(), ax1.get_ylim()),
            before)
        self.box(page, 2, 4, ax_index=0)
        self.assertEqual(page._selection.axes_index, 0)
        self.assertTrue(page.figure.axes[0].patches)
        self.assertFalse(page.figure.axes[1].patches)

        page.fit_series_box.setCurrentIndex(1)
        self.app.processEvents()
        self.assertFalse(page.fit_selected_btn.isEnabled())
        self.assertIn("not on the selected axes",
                      page.selection_reason_label.text())
        with patch("ui.pages.plotter_page.QMessageBox.warning") as warning:
            page._start_fit("selection")
            warning.assert_called_once()

        page.fit_series_box.setCurrentIndex(0)
        self.app.processEvents()
        self.assertTrue(page.fit_selected_btn.isEnabled())
        page.fit_selected_btn.click()
        self.assertTrue(self.wait(lambda: not page._fit_busy))
        self.assertEqual(page._active_fit["mode"], "selection")
        self.assertEqual(page._active_fit["series_index"], 0)
        self.assertIn("Series:", page.figure.axes[0].texts[0].get_text())
        self.assertFalse(page.figure.axes[1].texts)
        self.assertEqual(page._selection.axes_index, 0)

    def test_selection_fit_checks_distinct_points_and_excludes_invalid_data(self):
        x = np.array([0.0, 1.0, 1.0, 2.0, 2.0, 3.0, 4.0])
        y = np.array([0.0, 1.0, 1.1, 2.0, np.nan, 3.0, 4.0])
        page = self.make_page(pd.DataFrame({"x": x, "y": y}))
        self.plot(page)
        page.fit_box.setCurrentIndex(page.fit_box.findData("quadratic"))
        self.box(page, 0.5, 2.5)
        with patch("ui.pages.plotter_page.QMessageBox.warning") as warning:
            page.fit_selected_btn.click()
            self.assertTrue(warning.called)
            self.assertIn("distinct X", warning.call_args.args[2])
            self.assertIn("not expanded", warning.call_args.args[2])
        self.assertIsNone(page._active_fit)

        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        page.fit_selected_btn.click()
        self.assertTrue(self.wait(lambda: not page._fit_busy))
        self.assertEqual(page._active_fit["mode"], "selection")
        self.assertEqual(page._active_fit["n"], 3)
        self.assertEqual(page._active_fit["distinct"], 2)
        self.assertEqual(page._active_fit["result"].points, 3)

    def test_log_and_reversed_axes_selection_uses_raw_data_bounds(self):
        x = np.logspace(0, 3, 401)
        page = self.make_page(pd.DataFrame({"x": x, "y": x ** 2}))
        page.logx_cb.setChecked(True)
        self.plot(page)
        self.box(page, 10, 100)
        self.assertAlmostEqual(page._selection.xmin, 10, delta=1.0)
        self.assertAlmostEqual(page._selection.xmax, 100, delta=1.0)
        page.clear_selection_btn.click()

        page2 = self.make_page(pd.DataFrame({"x": np.linspace(0, 10, 101),
                                             "y": np.linspace(0, 10, 101)}))
        page2.xmin_edit.setText("10")
        page2.xmax_edit.setText("0")
        self.plot(page2)
        self.assertGreater(page2.figure.axes[0].get_xlim()[0],
                           page2.figure.axes[0].get_xlim()[1])
        self.box(page2, 8, 2)
        self.assertAlmostEqual(page2._selection.xmin, 2, delta=0.5)
        self.assertAlmostEqual(page2._selection.xmax, 8, delta=0.5)

    def test_data_selection_changes_clear_selection_and_invalidate_fit(self):
        x = np.linspace(0, 10, 51)
        df = pd.DataFrame({"x": x, "y": x, "y2": 2 * x, "x2": x + 1})
        page = self.make_page(df)
        self.plot(page)
        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        self.box(page, 1, 4)
        page.fit_selected_btn.click()
        self.assertTrue(self.wait(lambda: not page._fit_busy))
        self.assertIsNotNone(page._selection)
        page.mode_pairs.setChecked(True)
        self.app.processEvents()
        self.assertIsNone(page._selection)
        self.assertIn("No selection", page.selection_label.text())
        self.assertTrue(page._active_fit["stale"])

        # A new selection becomes invalid when the X column changes.
        page.mode_one_x.setChecked(True)
        self.app.processEvents()
        self.plot(page, fit="none")
        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        self.box(page, 1, 4)
        self.assertIsNotNone(page._selection)
        page.x_combo.setCurrentText("x2")
        self.app.processEvents()
        self.assertIsNone(page._selection)
        self.assertIn("No selection", page.selection_label.text())

        # Removing a pairs-mode series invalidates its selection too.
        page.mode_pairs.setChecked(True)
        self.app.processEvents()
        self.plot(page, fit="none")
        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        self.box(page, 1, 4)
        self.assertIsNotNone(page._selection)
        page.remove_pair_row(page._pair_rows[-1])
        self.app.processEvents()
        self.assertIsNone(page._selection)
        self.assertIn("No selection", page.selection_label.text())

    def test_loading_a_new_file_clears_selection_and_discards_old_result(self):
        x = np.linspace(0, 10, 51)
        page = self.make_page(pd.DataFrame({"x": x, "y": x}))
        self.plot(page)
        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        self.box(page, 1, 4)
        entered, release = threading.Event(), threading.Event()
        original = fit_mod.fit
        threads = []

        def held(*args, **kwargs):
            threads.append(threading.get_ident())
            entered.set()
            if not release.wait(5):
                raise RuntimeError("fit gate timed out")
            return original(*args, **kwargs)

        try:
            with patch("core.fitting.fit", held):
                page.fit_selected_btn.click()
                self.assertTrue(self.wait(entered.is_set))
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "new.csv"
                    new_x = np.linspace(0, 3, 21)
                    pd.DataFrame({"x": new_x, "y": new_x}).to_csv(
                        path, index=False)
                    page.path_edit.setText(str(path))
                    page.load_file()
                    self.assertTrue(self.wait(
                        lambda: page.df is not None and len(page.df) == 21))
                self.assertIsNone(page._selection)
                self.assertIn("No selection", page.selection_label.text())
                release.set()
                from tests import wait_idle
                self.assertTrue(wait_idle())
        finally:
            release.set()
        self.assertNotEqual(threads[0], threading.get_ident())
        self.assertIsNone(page._active_fit)
        self.assertFalse(any(
            text.get_gid() == "plotter-fit-note"
            for ax in page.figure.axes for text in ax.texts))

    def test_selection_change_discards_in_flight_selected_fit(self):
        x = np.linspace(0, 10, 51)
        page = self.make_page(pd.DataFrame({"x": x, "y": x}))
        self.plot(page)
        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        self.box(page, 1, 4)
        entered, release = threading.Event(), threading.Event()
        original = fit_mod.fit

        def held(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("fit gate timed out")
            return original(*args, **kwargs)

        try:
            with patch("core.fitting.fit", held):
                page.fit_selected_btn.click()
                self.assertTrue(self.wait(entered.is_set))
                page._on_box_selected(page._data_axes[0], 6.0, 8.0)
                release.set()
                from tests import wait_idle
                self.assertTrue(wait_idle())
        finally:
            release.set()
        self.assertEqual(page._active_fit, None)
        self.assertFalse(any(
            text.get_gid() == "plotter-fit-note"
            for ax in page.figure.axes for text in ax.texts))

        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        page.fit_selected_btn.click()
        self.assertTrue(self.wait(lambda: not page._fit_busy))
        self.assertEqual(page._active_fit["mode"], "selection")

    def test_model_change_during_in_flight_selected_fit_discards_result(self):
        x = np.linspace(0, 10, 51)
        page = self.make_page(pd.DataFrame({"x": x, "y": x}))
        self.plot(page)
        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        self.box(page, 1, 4)
        entered, release = threading.Event(), threading.Event()
        original = fit_mod.fit

        def held(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("fit gate timed out")
            return original(*args, **kwargs)

        try:
            with patch("core.fitting.fit", held):
                page.fit_selected_btn.click()
                self.assertTrue(self.wait(entered.is_set))
                page.fit_box.setCurrentIndex(
                    page.fit_box.findData("quadratic"))
                release.set()
                from tests import wait_idle
                self.assertTrue(wait_idle())
        finally:
            release.set()
        self.assertIsNone(page._active_fit)
        self.assertFalse(any(
            text.get_gid() == "plotter-fit-note"
            for ax in page.figure.axes for text in ax.texts))

    def test_horizontal_selection_and_margin_overlay_do_not_autoscale(self):
        x = np.linspace(0, 10, 101)
        page = self.make_page(pd.DataFrame({"x": x, "y": x*x}))
        self.plot(page)
        ax = page._data_axes[0]
        initial = (tuple(ax.get_xlim()), tuple(ax.get_ylim()))
        y = sum(ax.get_ylim())/2
        # Select into the autoscale margin, beyond the actual minimum X.
        p0 = ax.transData.transform((-.3, y))
        p1 = ax.transData.transform((3., y))
        self.drag_pixels(page, p0, p1)
        self.assertIsNotNone(page._selection)
        self.assertLess(page._selection.xmin, 0)
        self.assertEqual((tuple(ax.get_xlim()), tuple(ax.get_ylim())), initial)
        self.assertIsNone(page.toolbar._selection_drag)
        self.assertFalse(page.canvas.widgetlock.locked())

    def test_explicit_zoom_keeps_selection_and_pending_selected_fit(self):
        x = np.linspace(0, 10, 101)
        page = self.make_page(pd.DataFrame({"x": x, "y": 2*x+1}))
        self.plot(page)
        page.fit_box.setCurrentIndex(page.fit_box.findData("linear"))
        self.box(page, 1, 8)
        selection = page._selection
        jobs = []
        with patch("ui.pages.plotter_page.run_async", lambda *args: jobs.append(args)):
            page._start_fit("selection")
        token = page._fit_job_token
        self.assertTrue(page._fit_busy)
        page.toolbar.zoom()
        self.box(page, 3, 6)
        view = (page._data_axes[0].get_xlim(), page._data_axes[0].get_ylim())
        self.assertEqual(page._selection, selection)
        self.assertEqual(page._fit_job_token, token)
        self.assertTrue(page._fit_busy)
        work, done, failed = jobs.pop()
        done(work())
        self.app.processEvents()
        self.assertEqual(page._active_fit["outcome"], "ok")
        self.assertEqual(page._active_fit["range"], (selection.xmin, selection.xmax))
        self.assertEqual((page._data_axes[0].get_xlim(), page._data_axes[0].get_ylim()), view)
        self.assertEqual(page._selection, selection)

    def test_mode_switch_and_replot_cancel_an_unfinished_selection(self):
        x = np.linspace(0, 10, 101)
        page = self.make_page(pd.DataFrame({"x": x, "y": x}))
        self.plot(page)
        _ax, p0, p1 = self.box_pixels(page, 1, 5)
        press = MouseEvent("button_press_event", page.canvas, *p0, button=1)
        page.toolbar._zoom_pan_handler(press)
        self.assertIsNotNone(page.toolbar._selection_drag)
        page.toolbar.zoom()
        self.assertIsNone(page.toolbar._selection_drag)
        page.select_x_btn.click()
        self.assertFalse(page.canvas.widgetlock.locked())
        page.toolbar._zoom_pan_handler(press)
        self.assertIsNotNone(page.toolbar._selection_drag)
        self.plot(page)
        self.assertIsNone(page.toolbar._selection_drag)
        self.assertFalse(page.canvas.widgetlock.locked())
        release = MouseEvent("button_release_event", page.canvas, *p1, button=1)
        page.toolbar._zoom_pan_handler(release)
        self.assertIsNone(page._selection)

    def test_pan_switch_to_select_x_finishes_native_pan_drag(self):
        x = np.linspace(0, 10, 101)
        page = self.make_page(pd.DataFrame({"x": x, "y": 2 * x}))
        self.plot(page)
        ax = page._data_axes[0]
        p0 = ax.transData.transform((4.0, 10.0))
        p1 = ax.transData.transform((6.0, 14.0))
        initial_xlim = ax.get_xlim()
        page.toolbar.pan()
        page.toolbar._zoom_pan_handler(MouseEvent(
            "button_press_event", page.canvas, *p0, button=1))
        self.assertIsNotNone(page.toolbar._pan_info)
        self.motion(page, p1, buttons={1})
        self.assertNotEqual(ax.get_xlim(), initial_xlim)

        page.select_x_btn.click()
        self.app.processEvents()
        self.assertTrue(page.toolbar.selecting_x)
        self.assertIsNone(page.toolbar._pan_info)
        self.assertFalse(page.canvas.widgetlock.locked())
        stable = (ax.get_xlim(), ax.get_ylim())

        page.toolbar._zoom_pan_handler(MouseEvent(
            "button_release_event", page.canvas, *p1, button=1))
        for buttons in ({1}, set()):
            self.motion(page, ax.transData.transform((8.0, 16.0)),
                        buttons=buttons)
        self.assertEqual((ax.get_xlim(), ax.get_ylim()), stable)

        # Selection and explicit navigation still work after the cleanup.
        self.box(page, 2, 4)
        self.assertIsNotNone(page._selection)
        self.assertEqual((ax.get_xlim(), ax.get_ylim()), stable)
        selection = page._selection
        page.toolbar.home()
        initial_view = (ax.get_xlim(), ax.get_ylim())
        page.toolbar.zoom()
        self.assertFalse(page.toolbar.selecting_x)
        self.box(page, 5, 7)
        self.assertEqual(page._selection, selection)
        self.assertNotEqual((ax.get_xlim(), ax.get_ylim()), initial_view)

    def test_pan_drag_is_cancelled_by_replot(self):
        x = np.linspace(0, 10, 101)
        page = self.make_page(pd.DataFrame({"x": x, "y": 2 * x}))
        self.plot(page)
        ax = page._data_axes[0]
        p0 = ax.transData.transform((4.0, 10.0))
        p1 = ax.transData.transform((6.0, 14.0))
        page.toolbar.pan()
        page.toolbar._zoom_pan_handler(MouseEvent(
            "button_press_event", page.canvas, *p0, button=1))
        self.assertIsNotNone(page.toolbar._pan_info)

        page.plot_data()
        self.app.processEvents()
        page.canvas.draw()
        new_ax = page._data_axes[0]
        self.assertTrue(page.toolbar.selecting_x)
        self.assertIsNone(page.toolbar._pan_info)
        self.assertFalse(page.canvas.widgetlock.locked())
        stable = (new_ax.get_xlim(), new_ax.get_ylim())

        page.toolbar._zoom_pan_handler(MouseEvent(
            "button_release_event", page.canvas, *p1, button=1))
        for buttons in ({1}, set()):
            self.motion(page, new_ax.transData.transform((8.0, 16.0)),
                        buttons=buttons)
        self.assertEqual((new_ax.get_xlim(), new_ax.get_ylim()), stable)

        # Native panning is usable again after the cancelled drag.
        page.toolbar.pan()
        q0 = new_ax.transData.transform((5.0, 10.0))
        q1 = new_ax.transData.transform((7.0, 13.0))
        page.toolbar._zoom_pan_handler(MouseEvent(
            "button_press_event", page.canvas, *q0, button=1))
        self.assertIsNotNone(page.toolbar._pan_info)
        page.toolbar._zoom_pan_handler(MouseEvent(
            "button_release_event", page.canvas, *q1, button=1))
        self.assertIsNone(page.toolbar._pan_info)

    def test_native_zoom_drag_is_cancelled_by_replot(self):
        x = np.linspace(0, 10, 101)
        page = self.make_page(pd.DataFrame({"x": x, "y": x}))
        self.plot(page)
        ax = page._data_axes[0]
        p0 = ax.transData.transform((2.0, 4.0))
        p1 = ax.transData.transform((6.0, 9.0))
        page.toolbar.zoom()
        page.toolbar._zoom_pan_handler(MouseEvent(
            "button_press_event", page.canvas, *p0, button=1))
        self.assertIsNotNone(page.toolbar._zoom_info)

        page.plot_data()
        self.app.processEvents()
        page.canvas.draw()
        new_ax = page._data_axes[0]
        self.assertTrue(page.toolbar.selecting_x)
        self.assertIsNone(page.toolbar._zoom_info)
        self.assertFalse(page.canvas.widgetlock.locked())
        stable = (new_ax.get_xlim(), new_ax.get_ylim())

        page.toolbar._zoom_pan_handler(MouseEvent(
            "button_release_event", page.canvas, *p1, button=1))
        for buttons in ({1}, set()):
            self.motion(page, new_ax.transData.transform((8.0, 8.0)),
                        buttons=buttons)
        self.assertEqual((new_ax.get_xlim(), new_ax.get_ylim()), stable)
        self.assertIsNone(page._selection)

    def test_legacy_plot_peak_fit_is_discarded_on_model_or_x_change(self):
        x = np.linspace(0, 10, 101)
        y = np.exp(-0.5 * ((x - 5.0) / 1.2) ** 2) + 0.01
        for change in ("model", "x"):
            with self.subTest(change=change):
                page = self.make_page(pd.DataFrame({
                    "x": x, "x2": x + 100.0, "y": y}))
                page.y_list.clearSelection()
                for index in range(page.y_list.count()):
                    item = page.y_list.item(index)
                    item.setSelected(item.text() == "y")
                self.app.processEvents()
                page.fit_box.setCurrentIndex(
                    page.fit_box.findData("gaussian"))
                entered, release = threading.Event(), threading.Event()
                original = fit_mod.fit

                def held(*args, **kwargs):
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("fit gate timed out")
                    return original(*args, **kwargs)

                try:
                    with patch("core.fitting.fit", held):
                        page.plot_data()
                        self.assertTrue(self.wait(entered.is_set))
                        before = page._plot_request
                        if change == "model":
                            page.fit_box.setCurrentIndex(
                                page.fit_box.findData("quadratic"))
                        else:
                            page.x_combo.setCurrentText("x2")
                        self.app.processEvents()
                        self.assertGreater(page._plot_request, before)
                        self.assertFalse(page._plot_fit_busy)
                        self.assertTrue(page.plot_btn.isEnabled())
                        self.assertEqual(page.plot_btn.text(), "Plot")
                        release.set()
                        from tests import wait_idle
                        self.assertTrue(wait_idle())
                finally:
                    release.set()
                self.assertIsNone(page._active_fit)
                self.assertFalse(any(
                    text.get_gid() == "plotter-fit-note"
                    for ax in page.figure.axes for text in ax.texts))
                self.assertFalse(any(
                    line.get_gid() == "plotter-fit-line"
                    for ax in page.figure.axes for line in ax.lines))


if __name__ == "__main__":
    unittest.main()
