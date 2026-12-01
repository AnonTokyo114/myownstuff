"""An afocal exit preview must show the outgoing rays, without inventing an image."""
from __future__ import annotations

import math
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_API", "pyside6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.optics import thin

try:
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
except ImportError:
    QApplication = None


class TestExitDirection(unittest.TestCase):
    def test_focal_object_keeps_exit_angle_but_has_no_image(self):
        system = thin.ThinSystem(4.0, [thin.LensSpec("Objective", 4.0, 12.5)])
        fans = [thin.ObjectFan(h, 0.0, 3) for h in (-0.01, 0.0, 0.01)]
        profile = thin.sample_fans(system, fans, 0.5)
        self.assertFalse(profile["has_image"])
        for group, height in zip(profile["groups"], (-0.01, 0.0, 0.01)):
            self.assertIsNone(group["rms"])
            for ray in group["rays"]:
                # At s=f, theta_out=-height/f for every launch angle.
                self.assertAlmostEqual(ray["exit_angle"], -height / 4.0, places=12)
                self.assertEqual(ray["path"][-1][0], 4.0)
                self.assertIsNone(ray["y_image"])


@unittest.skipIf(QApplication is None, "PySide6 not available")
class TestExitPreviewInPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_page(self, *, focal=4.0, distance=4.0, aperture=12.5):
        from ui.pages.ray_thin_page import ThinLensPage
        page = ThinLensPage()
        page.resize(1200, 800)
        page.show()
        page.remove_last()
        page.table.item(0, 2).setText(str(focal))
        page.table.item(0, 3).setText(str(aperture))
        page.object_distance.setText(str(distance))
        page._on_object_distance()
        page.d12.setValue(0.01)

        def dispose():
            page.close()
            page.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()

        self.addCleanup(dispose)
        return page

    def ray_lines(self, page, *, colour=None, style=None):
        page.canvas.draw()
        return [line for line in page.figure.axes[0].lines
                if line.get_color() in thin.FAN_COLOURS
                and abs(line.get_linewidth() - 0.8) < 1e-12
                and (colour is None or line.get_color() == colour)
                and (style is None or line.get_linestyle() == style)]

    def test_f4_s4_draws_horizontal_and_tilted_parallel_fans(self):
        page = self.make_page()
        self.assertTrue(page.exit_preview.isEnabled())
        self.assertEqual(page.exit_preview.value(), 40.0)
        for colour, height in zip(thin.FAN_COLOURS, (-0.01, 0.0, 0.01)):
            lines = self.ray_lines(page, colour=colour)
            self.assertEqual(len(lines), 3)
            for line in lines:
                xs, ys = line.get_xdata(), line.get_ydata()
                self.assertAlmostEqual(xs[-2], 4.0)
                self.assertAlmostEqual(xs[-1], 44.0)
                slope = (ys[-1] - ys[-2]) / (xs[-1] - xs[-2])
                self.assertAlmostEqual(slope, -height / 4.0, places=12)
        self.assertGreaterEqual(page.figure.axes[0].get_xlim()[1], 44.0)
        self.assertIn("no finite image", page.summary.text())
        self.assertIn("display only", page.summary.text())
        self.assertNotIn("RMS", page.summary.text())
        # No green image/observation-plane marker for the display-only endpoint.
        self.assertFalse(any(abs(line.get_linewidth() - 1.2) < 1e-12
                             for line in page.figure.axes[0].lines))

    def test_preview_length_changes_display_not_physical_image_status(self):
        page = self.make_page()
        page.exit_preview.setValue(80.0)
        for line in self.ray_lines(page):
            self.assertEqual(line.get_xdata()[-1], 84.0)
        self.assertGreaterEqual(page.figure.axes[0].get_xlim()[1], 84.0)
        system = page._read_system()
        fans = [thin.ObjectFan(h, 0.0, n) for _, h, _, n in page._fan_specs()]
        profile = thin.sample_fans(system, fans, page.interval.value())
        self.assertFalse(profile["has_image"])
        for group in profile["groups"]:
            self.assertIsNone(group["rms"])
            for ray in group["rays"]:
                self.assertEqual(ray["path"][-1][0], 4.0)
                self.assertIsNone(ray["y_image"])

    def test_blocked_rays_are_not_extended(self):
        page = self.make_page(aperture=0.02)
        blocked = self.ray_lines(page, style=":")
        self.assertTrue(blocked)
        for line in blocked:
            self.assertEqual(line.get_xdata()[-1], 4.0)
        reached = self.ray_lines(page, style="-")
        self.assertTrue(reached)
        for line in reached:
            self.assertEqual(line.get_xdata()[-1], 44.0)

    def test_finite_auto_image_uses_conjugate_plane(self):
        page = self.make_page(distance=8.0)
        self.assertFalse(page.exit_preview.isEnabled())
        self.assertNotIn("exit preview", page.summary.text())
        for line in self.ray_lines(page):
            self.assertEqual(line.get_xdata()[-1], 16.0)

    def test_manual_plane_overrides_exit_preview(self):
        page = self.make_page()
        page.exit_preview.setValue(80.0)
        for gap in (20.0, 0.0):
            with self.subTest(gap=gap):
                page.image_gap.setText(str(gap))
                page.image_gap.editingFinished.emit()
                self.assertFalse(page.exit_preview.isEnabled())
                self.assertIn("observation plane", page.summary.text())
                self.assertIn("RMS", page.summary.text())
                self.assertNotIn("exit preview", page.summary.text())
                for line in self.ray_lines(page):
                    self.assertEqual(line.get_xdata()[-1], 4.0 + gap)

    def test_virtual_image_keeps_backward_extensions(self):
        page = self.make_page(distance=2.0)
        self.assertFalse(page.exit_preview.isEnabled())
        extensions = self.ray_lines(page, style="--")
        self.assertEqual(len(extensions), 9)
        for line in extensions:
            self.assertEqual(line.get_xdata()[-1], -2.0)

    def test_telescope_preview_uses_angle_after_last_lens(self):
        page = self.make_page()
        page.table.setRowCount(0)
        page._append(("Objective", 25.0, 20.0, 1.0))
        page._append(("Eyepiece", 0.0, 5.0, 0.5))
        page.object_distance.setText("inf")
        page._on_object_distance()
        page.fan_table.item(0, 2).setText("0.1")
        for colour, field in zip(thin.FAN_COLOURS, (0.1, 0.0, 0.0)):
            lines = self.ray_lines(page, colour=colour)
            self.assertEqual(len(lines), 3)
            for line in lines:
                xs, ys = line.get_xdata(), line.get_ydata()
                self.assertEqual(xs[-2], 25.0)
                self.assertEqual(xs[-1], 65.0)
                # Afocal telescope has angular magnification -f1/f2=-4.
                slope = (ys[-1] - ys[-2]) / (xs[-1] - xs[-2])
                self.assertAlmostEqual(slope, -4.0 * math.radians(field), places=12)


if __name__ == "__main__":
    unittest.main()
