"""Use on CH 的"成功后开输出"选项。

关键契约：**只有整套参数应用成功才开输出**；任何一步失败都保持 OFF 并
给出原因。
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from core.afg3102 import PlaceholderAFG3102, AfgError  # noqa: E402
from core.afg_waveform import Recipe, Segment, build  # noqa: E402


def _app():
    return QApplication.instance() or QApplication([])


def _waveform():
    return build(Recipe(1000, [
        Segment(100e-6, 0.0, 0.0, "hold"),
        Segment(200e-6, mode="sine", low_v=0.0, high_v=1.0, cycles=2,
                phase_deg=-90.0),
        Segment(700e-6, 0.0, 0.0, "hold"),
    ]))


class AutoOutputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def make(self, device):
        from ui.pages.afg3102_page import Afg3102Page
        page = Afg3102Page()
        page.selector._device = device
        panel = page.waveform_panel
        panel.template_box.setCurrentIndex(
            panel.template_box.findData("custom"))
        self.addCleanup(page.cleanup)
        return page, panel

    def wait(self, predicate, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    def _prepared(self, device):
        """上传一份波形，返回 (page, panel, built)。"""
        page, panel = self.make(device)
        built = _waveform()
        device.upload_calibrated(built, slot=1)
        panel._recipe = built.recipe
        panel._sync_table_from_recipe()
        panel.mark_uploaded(device, 1, built)
        return page, panel, built

    # ------------------------------------------------------------------
    def test_unchecked_leaves_the_output_off(self):
        device = PlaceholderAFG3102().connect()
        try:
            page, panel, built = self._prepared(device)
            self.assertFalse(panel.auto_output_box.isChecked())
            page.apply_built(1, 1, built, panel, turn_on=False)
            self.wait(lambda: not page._busy)
            self.assertFalse(device.read_output(1))
            self.assertIn("Output OFF", panel.status.text())
        finally:
            device.close()

    def test_checked_turns_the_output_on_after_a_successful_apply(self):
        device = PlaceholderAFG3102().connect()
        try:
            page, panel, built = self._prepared(device)
            panel.auto_output_box.setChecked(True)
            page.apply_built(1, 1, built, panel, turn_on=True)
            self.wait(lambda: not page._busy)
            self.assertTrue(device.read_output(1),
                            "参数应用成功后应该开启输出")
            self.assertIn("Output ON", panel.status.text())
        finally:
            device.close()

    def test_checked_still_applies_the_parameters_before_enabling(self):
        """开输出之前，参数必须已经写入并回读正确。"""
        device = PlaceholderAFG3102().connect()
        try:
            page, panel, built = self._prepared(device)
            page.apply_built(1, 1, built, panel, turn_on=True)
            self.wait(lambda: not page._busy)
            state = device.read_channel_state(1)
            self.assertEqual(state.waveform, "USER1")
            self.assertAlmostEqual(state.frequency_hz, built.frequency_hz,
                                   places=6)
            self.assertAlmostEqual(state.amplitude_vpp, built.vpp_v, places=6)
            self.assertAlmostEqual(state.offset_v, built.offset_v, places=6)
            self.assertAlmostEqual(state.phase_deg, 0.0, places=6)
        finally:
            device.close()

    def test_a_failed_apply_never_enables_the_output(self):
        class Failing(PlaceholderAFG3102):
            def apply_channel(self, channel, state):
                raise AfgError("simulated apply failure")

        device = Failing().connect()
        try:
            page, panel, built = self._prepared(device)
            page.apply_built(1, 1, built, panel, turn_on=True)
            self.wait(lambda: not page._busy)
            self.assertFalse(device.read_output(1),
                             "应用失败时输出必须保持关闭")
            self.assertIn("Apply failed", panel.status.text())
            self.assertIn("simulated apply failure", panel.status.text())
            self.assertIn("output is OFF", panel.status.text())
        finally:
            device.close()

    def test_failure_to_turn_on_is_reported_and_does_not_claim_success(self):
        class Deaf(PlaceholderAFG3102):
            allow_on = False

            def set_output(self, channel, enabled):
                if enabled and not self.allow_on:
                    return          # 命令"成功"，状态不变
                super().set_output(channel, enabled)

        device = Deaf().connect()
        try:
            page, panel, built = self._prepared(device)
            page.apply_built(1, 1, built, panel, turn_on=True)
            self.wait(lambda: not page._busy)
            self.assertFalse(device.read_output(1))
            self.assertIn("WERE applied", panel.status.text(),
                          "要说明参数已应用、只是输出没开")
            self.assertIn("did not turn on", panel.status.text())
        finally:
            device.close()

    def test_checkbox_is_disabled_while_busy(self):
        device = PlaceholderAFG3102().connect()
        try:
            page, panel, _built = self._prepared(device)
            panel.set_busy(True)
            self.assertFalse(panel.auto_output_box.isEnabled())
            panel.set_busy(False)
            self.assertTrue(panel.auto_output_box.isEnabled())
        finally:
            device.close()

    def test_use_on_channel_uses_the_checkbox_state(self):
        device = PlaceholderAFG3102().connect()
        try:
            page, panel, built = self._prepared(device)
            panel.auto_output_box.setChecked(True)
            panel.use_on_channel()
            self.wait(lambda: not page._busy)
            self.assertTrue(device.read_output(1),
                            "勾选后 Use on CH 应该开启输出")

            device.set_output(1, False)
            panel.auto_output_box.setChecked(False)
            panel.use_on_channel()
            self.wait(lambda: not page._busy)
            self.assertFalse(device.read_output(1),
                             "不勾选时不该开输出")
        finally:
            device.close()


if __name__ == "__main__":
    unittest.main()
