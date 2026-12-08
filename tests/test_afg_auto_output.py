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


class AutoOutputSafetyTests(unittest.TestCase):
    """三个 P1：取消、回读不一致、失败时的状态报告。"""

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
        page, panel = self.make(device)
        built = _waveform()
        device.upload_calibrated(built, slot=1)
        panel._recipe = built.recipe
        panel._sync_table_from_recipe()
        panel.mark_uploaded(device, 1, built)
        return page, panel, built

    # ------------------------------------------------------------------
    def test_cancel_before_enable_keeps_the_output_off(self):
        """Cancel 的意图优先于后台任务：它不能再打开输出。"""
        page_ref = {}

        class CancelDuringApply(PlaceholderAFG3102):
            def apply_channel(self, channel, state):
                super().apply_channel(channel, state)
                # 参数写完之后、开输出之前，用户点了 Cancel
                page_ref["page"].cancel_operations()

        device = CancelDuringApply().connect()
        try:
            page, panel, built = self._prepared(device)
            page_ref["page"] = page
            page.apply_built(1, 1, built, panel, turn_on=True)
            self.wait(lambda: not page._busy)
            self.assertFalse(device.read_output(1),
                             "Cancel 之后旧任务不能再打开输出")
            self.assertIn("Cancelled", panel.status.text())
        finally:
            device.close()

    def test_readback_mismatch_blocks_enabling(self):
        """仪器回读与请求不符时不能开输出。"""
        class Stuck(PlaceholderAFG3102):
            def read_channel_state(self, channel):
                state = super().read_channel_state(channel)
                if state.waveform == "USER1":
                    # 明确不等于任何请求值（_waveform() 的列表是 1 kHz）
                    state.frequency_hz = 12345.0
                return state

        device = Stuck().connect()
        try:
            page, panel, built = self._prepared(device)
            page.apply_built(1, 1, built, panel, turn_on=True)
            self.wait(lambda: not page._busy)
            self.assertFalse(device.read_output(1),
                             "回读不一致时输出必须保持关闭")
            self.assertIn("different values", panel.status.text())
            self.assertIn("frequency", panel.status.text())
            self.assertIn("left OFF", panel.status.text())
        finally:
            device.close()

    def test_failure_reports_unknown_when_off_cannot_be_confirmed(self):
        """关断也确认不了时，不能说成 OFF。"""
        class StuckOn(PlaceholderAFG3102):
            fail_apply = True
            ignore_off = True

            def apply_channel(self, channel, state):
                if self.fail_apply:
                    raise AfgError("simulated apply failure")
                return super().apply_channel(channel, state)

            def set_output(self, channel, enabled):
                if not enabled and self.ignore_off:
                    return                    # OFF 命令被接受但状态不变
                super().set_output(channel, enabled)

        device = StuckOn().connect()
        try:
            page, panel, built = self._prepared(device)
            device._states[1].output_on = True
            page.apply_built(1, 1, built, panel, turn_on=True)
            self.wait(lambda: not page._busy)
            text = panel.status.text()
            self.assertIn("Apply failed", text)
            self.assertNotIn("output is OFF", text,
                             "无法确认关断时不能报告 OFF")
            self.assertIn("UNKNOWN", text)
        finally:
            device.close()

    def test_output_already_on_before_apply_is_turned_off_first(self):
        device = PlaceholderAFG3102().connect()
        try:
            device.set_output(1, True)
            page, panel, built = self._prepared(device)
            page.apply_built(1, 1, built, panel, turn_on=False)
            self.wait(lambda: not page._busy)
            self.assertFalse(device.read_output(1),
                             "应用参数前必须先把输出关掉")
        finally:
            device.close()


class AutoOutputConsistencyTests(unittest.TestCase):
    """通道区显示、取消后的回滚、模板路径的自动 ON。"""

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
        page, panel = self.make(device)
        built = _waveform()
        device.upload_calibrated(built, slot=1)
        panel._recipe = built.recipe
        panel._sync_table_from_recipe()
        panel.mark_uploaded(device, 1, built)
        return page, panel, built

    # ------------------------------------------------------------------
    def test_channel_panel_does_not_keep_showing_off_after_a_failed_rollback(
            self):
        """ON 后报错、回滚又失败：通道区必须显示 UNKNOWN，不能是 OFF。"""
        class StuckOn(PlaceholderAFG3102):
            def check_error(self):
                if self.read_output(1):
                    return ["simulated error after ON"]
                return []

            def set_output(self, channel, enabled):
                if not enabled:
                    return              # OFF 命令被接受但状态不变
                super().set_output(channel, enabled)

        device = StuckOn().connect()
        try:
            page, panel, built = self._prepared(device)
            page.apply_built(1, 1, built, panel, turn_on=True)
            self.wait(lambda: not page._busy)
            self.assertTrue(device.read_output(1), "输出确实还开着")
            label = page.panels[1].output_label.text()
            # 回读成功时显示真实的 ON；回读失败才显示 UNKNOWN。
            # 关键是不能停在旧的 OFF 上。
            self.assertNotIn("Output OFF", label,
                             f"通道区仍显示 {label!r}，实际是 ON")
            self.assertIn("ON", label)
            self.assertIn("UNKNOWN", panel.status.text())
        finally:
            device.close()

    def test_cancelled_task_does_not_roll_back_a_newer_manual_output(self):
        """Cancel 之后手动开的输出，不能被旧任务的回滚关掉。"""
        holder = {}

        class FailAfterCancel(PlaceholderAFG3102):
            def apply_channel(self, channel, state):
                holder["device"].set_output(channel, True)   # 手动开
                holder["page"].cancel_operations()
                raise AfgError("simulated failure after cancel")

        device = FailAfterCancel().connect()
        try:
            page, panel, built = self._prepared(device)
            holder["page"] = page
            holder["device"] = device
            page.apply_built(1, 1, built, panel, turn_on=True)
            self.wait(lambda: not page._busy)
            self.assertTrue(device.read_output(1),
                            "旧任务的回滚把用户手动开的输出关掉了")
        finally:
            device.close()

    def test_template_path_honours_the_checkbox(self):
        """模板 / 导入路径也必须遵守同一个勾选项。"""
        device = PlaceholderAFG3102().connect()
        try:
            page, panel = self.make(device)
            panel.template_box.setCurrentIndex(
                panel.template_box.findData("sine"))
            panel.build_preview()
            panel.upload()
            self.wait(lambda: not page._busy)
            panel._draft_dirty = False

            panel.auto_output_box.setChecked(True)
            panel.use_on_channel()
            self.wait(lambda: not page._busy)
            self.assertTrue(device.read_output(1),
                            "模板路径勾选后应该开输出")

            device.set_output(1, False)
            panel.auto_output_box.setChecked(False)
            panel.use_on_channel()
            self.wait(lambda: not page._busy)
            self.assertFalse(device.read_output(1),
                             "模板路径不勾选时不该开输出")
        finally:
            device.close()

    def test_template_path_cancel_keeps_the_output_off(self):
        holder = {}

        class CancelDuringSelect(PlaceholderAFG3102):
            def select_user_waveform(self, channel, slot):
                super().select_user_waveform(channel, slot)
                holder["page"].cancel_operations()

        device = CancelDuringSelect().connect()
        try:
            page, panel = self.make(device)
            panel.template_box.setCurrentIndex(
                panel.template_box.findData("sine"))
            panel.build_preview()
            holder["page"] = page
            page.select_user_waveform(1, 1, panel, turn_on=True)
            self.wait(lambda: not page._busy)
            self.assertFalse(device.read_output(1),
                             "取消后模板路径也不能开输出")
        finally:
            device.close()


class TemplateAutoOutputTests(unittest.TestCase):
    """模板路径：选槽确认、回读状态提示、以及回调不在主线程查 VISA。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def make(self, device):
        from ui.pages.afg3102_page import Afg3102Page
        page = Afg3102Page()
        page.selector._device = device
        panel = page.waveform_panel
        panel.template_box.setCurrentIndex(
            panel.template_box.findData("sine"))
        panel.build_preview()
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

    def _uploaded(self, device):
        page, panel = self.make(device)
        page.waveform_panel.upload()
        self.wait(lambda: not page._busy)
        return page, panel

    # ------------------------------------------------------------------
    def test_slot_selection_mismatch_blocks_enabling(self):
        """请求 USER1，仪器回读 SIN —— 不能开输出。"""
        class WrongSlot(PlaceholderAFG3102):
            def select_user_waveform(self, channel, slot):
                # 假装命令被接受，但实际仍是 SIN
                self._states[channel].waveform = "SIN"

        device = WrongSlot().connect()
        try:
            page, panel = self._uploaded(device)
            panel.auto_output_box.setChecked(True)
            panel.use_on_channel()
            self.wait(lambda: not page._busy)
            self.assertFalse(device.read_output(1),
                             "回读波形不是目标槽时不能开输出")
            self.assertIn("instead of USER1", panel.status.text())
        finally:
            device.close()

    def test_already_on_report_is_based_on_readback_not_on_the_action(self):
        """已开着时取消勾选再 Use，提示必须说 ON。"""
        device = PlaceholderAFG3102().connect()
        try:
            page, panel = self._uploaded(device)
            panel.auto_output_box.setChecked(True)
            panel.use_on_channel()
            self.wait(lambda: not page._busy)
            self.assertTrue(device.read_output(1))

            panel.auto_output_box.setChecked(False)
            panel.use_on_channel()
            self.wait(lambda: not page._busy)
            self.assertTrue(device.read_output(1),
                            "取消勾选不该关掉已经开着的输出")
            self.assertIn("Output is ON", panel.status.text(),
                          "提示应该根据回读状态，而不是本次是否开启")
        finally:
            device.close()

    def test_failure_callbacks_do_not_query_visa_on_the_main_thread(self):
        """失败回调里不能有主线程 VISA 调用 —— 会卡住界面。"""
        import threading

        class Spy(PlaceholderAFG3102):
            threads: list[str] = []

            def read_channel_state(self, channel):
                type(self).threads.append(threading.current_thread().name)
                return super().read_channel_state(channel)

            def apply_channel(self, channel, state):
                raise AfgError("simulated apply failure")

        device = Spy().connect()
        try:
            page, panel = self._uploaded(device)
            Spy.threads.clear()
            page.apply_built(1, 1, _waveform(), panel, turn_on=True)
            self.wait(lambda: not page._busy)
            self.assertNotIn("MainThread", Spy.threads,
                             "失败路径在主线程里调了 VISA 查询")
            self.assertIn("Apply failed", panel.status.text())
        finally:
            device.close()
