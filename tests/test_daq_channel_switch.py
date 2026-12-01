"""Connected AO rebinding: zero writes, task ownership and stale Qt callbacks."""

import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_API", "pyside6")

from core.nidaq import NIError, NIDaqDevice, PlaceholderDaq
from core.transport import LocalTransport


class FakeTask:
    def __init__(self, factory):
        self.factory = factory
        self.channel = None
        self.closed = False
        self.fail_write = False
        self.fail_close = False
        self.before_write = None
        self.ao_channels = SimpleNamespace(add_ao_voltage_chan=self.add_channel)

    def add_channel(self, channel, **kwargs):
        self.channel = channel
        self.factory.events.append((channel, "add"))
        if channel == self.factory.fail_add:
            raise RuntimeError("channel unavailable")

    def write(self, value):
        if self.before_write:
            self.before_write(value)
        self.factory.events.append((self.channel, "write", value))
        if self.fail_write or self.channel == self.factory.fail_write:
            raise RuntimeError("write refused")

    def close(self):
        self.factory.events.append((self.channel, "close"))
        if self.fail_close:
            raise RuntimeError("release refused")
        self.closed = True


class FakeNI:
    def __init__(self):
        self.tasks = []
        self.events = []
        self.fail_add = None
        self.fail_write = None

    def Task(self):
        task = FakeTask(self)
        self.tasks.append(task)
        return task


class DriverChannelSwitchTest(unittest.TestCase):
    def setUp(self):
        self.ni = FakeNI()
        self.stub = patch("core.nidaq.nidaqmx", self.ni)
        self.stub.start()
        self.addCleanup(self.stub.stop)
        self.dev = NIDaqDevice(LocalTransport("Dev1"))
        self.dev._connected = True  # No installed NI driver or hardware needed.

    def test_switch_zeros_both_terminals_and_keeps_new_task(self):
        self.dev.acknowledge_warning()
        self.assertEqual(self.dev.switch_channel(" /dev1/AO0 "), "Dev1/ao0")
        self.assertEqual(self.ni.events, [
            ("Dev1/ao2", "add"), ("Dev1/ao2", "write", 0.0),
            ("Dev1/ao2", "close"), ("Dev1/ao0", "add"),
            ("Dev1/ao0", "write", 0.0)])
        self.assertTrue(self.ni.tasks[0].closed)
        self.assertIs(self.dev._task, self.ni.tasks[1])
        self.assertEqual(self.dev.last_applied, 0.0)
        self.assertFalse(self.dev.warned)
        self.dev.write_voltage(0.4)
        self.assertEqual(self.ni.events[-1], ("Dev1/ao0", "write", 0.4))

    def test_nonzero_and_unknown_rejected_without_hardware_calls(self):
        for value in (0.2, 3.0, None):
            with self.subTest(value=value):
                self.dev.last_applied = value
                with self.assertRaises(NIError):
                    self.dev.switch_channel("Dev1/ao0")
                self.assertEqual(self.dev.channel, "Dev1/ao2")
                self.assertEqual(self.ni.events, [])

    def test_rejects_ranges_lists_other_devices_and_invalid_channels(self):
        for channel in ("", "ao0", "Dev2/ao0", "Dev1/ai0", "Dev1/ao0:2",
                        "Dev1/ao0,Dev1/ao1", "Dev1/ao-1", "Dev1/ao01"):
            with self.subTest(channel=channel), self.assertRaises(ValueError):
                self.dev.switch_channel(channel)
        self.assertEqual(self.ni.events, [])

    def test_old_zero_failure_preserves_binding_and_marks_unknown(self):
        self.ni.fail_write = "Dev1/ao2"
        with self.assertRaises(NIError):
            self.dev.switch_channel("Dev1/ao0")
        self.assertEqual(self.dev.channel, "Dev1/ao2")
        self.assertIsNone(self.dev.last_applied)
        self.assertEqual(len(self.ni.tasks), 1)
        self.assertTrue(self.ni.tasks[0].closed)
        with self.assertRaises(NIError):
            self.dev.switch_channel("Dev1/ao1")

    def test_old_release_failure_does_not_touch_new_terminal(self):
        self.dev.write_voltage(0.0)
        self.ni.tasks[0].fail_close = True
        with self.assertRaisesRegex(NIError, "could not release"):
            self.dev.switch_channel("Dev1/ao0")
        self.assertEqual(self.dev.channel, "Dev1/ao2")
        self.assertIs(self.dev._task, self.ni.tasks[0])
        self.assertEqual(len(self.ni.tasks), 1)

    def test_failed_target_acquisition_or_zero_keeps_old_zero_binding(self):
        for failure in ("fail_add", "fail_write"):
            with self.subTest(failure=failure):
                setattr(self.ni, failure, "Dev1/ao0")
                with self.assertRaisesRegex(NIError, "could not initialize"):
                    self.dev.switch_channel("Dev1/ao0")
                self.assertEqual(self.dev.channel, "Dev1/ao2")
                self.assertEqual(self.dev.last_applied, 0.0)
                self.assertIsNone(self.dev._task)
                self.assertTrue(all(task.closed for task in self.ni.tasks))
                setattr(self.ni, failure, None)
        self.dev.switch_channel("Dev1/ao0")
        self.assertEqual(self.dev.last_applied, 0.0)

    def test_target_init_and_cleanup_both_failing_are_both_reported(self):
        """目标初始化失败、随后的 close 也失败：两个错误都要出现在消息里。

        原来的实现把 close 的异常直接吞掉，日志看起来像"只失败一次"，
        掩盖了可能没释放干净的资源。现在两段错误拼在同一条 NIError 里。
        """
        self.ni.fail_write = "Dev1/ao0"
        original_new = self.dev._new_task

        def new_task(channel):
            task = original_new(channel)
            # 只让**目标通道**的 task 关不掉；旧 task 不能受影响
            if channel == "Dev1/ao0":
                task.fail_close = True
            return task

        self.dev._new_task = new_task
        try:
            with self.assertRaisesRegex(NIError, "could not initialize") as ctx:
                self.dev.switch_channel("Dev1/ao0")
        finally:
            self.dev._new_task = original_new

        message = str(ctx.exception)
        self.assertIn("write refused", message)
        self.assertIn("releasing the failed task also failed", message)
        self.assertIn("release refused", message)
        # 旧通道仍然是已归零的绑定
        self.assertEqual(self.dev.channel, "Dev1/ao2")
        self.assertEqual(self.dev.last_applied, 0.0)

    def test_rechecks_voltage_under_lock_after_inflight_write(self):
        self.dev.write_voltage(0.0)
        entered, release = threading.Event(), threading.Event()
        outcomes = []

        def block_write(value):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("test timed out")

        self.ni.tasks[0].before_write = block_write
        writer = threading.Thread(target=lambda: self.dev.write_voltage(0.4))

        def switch():
            try:
                self.dev.switch_channel("Dev1/ao0")
            except NIError as exc:
                outcomes.append(str(exc))

        switcher = threading.Thread(target=switch)
        try:
            writer.start()
            self.assertTrue(entered.wait(3))
            switcher.start()
        finally:
            release.set()
            writer.join(3)
            if switcher.ident is not None:
                switcher.join(3)
        self.assertFalse(writer.is_alive() or switcher.is_alive())
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(self.dev.channel, "Dev1/ao2")
        self.assertEqual(self.dev.last_applied, 0.4)

    def test_close_serializes_with_switch_and_prevents_later_writes(self):
        entered, release = threading.Event(), threading.Event()
        original = self.ni.Task

        def make_task():
            task = original()
            if len(self.ni.tasks) == 2:
                task.before_write = lambda value: (entered.set(), release.wait(3))
            return task

        self.ni.Task = make_task
        switcher = threading.Thread(target=lambda: self.dev.switch_channel("Dev1/ao0"))
        closer = threading.Thread(target=self.dev.close)
        try:
            switcher.start()
            self.assertTrue(entered.wait(3))
            closer.start()
        finally:
            release.set()
            switcher.join(3)
            if closer.ident is not None:
                closer.join(3)
        self.assertFalse(switcher.is_alive() or closer.is_alive())
        self.assertFalse(self.dev.is_connected)
        self.assertIsNone(self.dev._task)
        self.assertTrue(all(task.closed for task in self.ni.tasks))
        for operation in (lambda: self.dev.switch_channel("Dev1/ao1"),
                          lambda: self.dev.write_voltage(0.4)):
            with self.assertRaises(NIError):
                operation()


try:
    from PySide6.QtWidgets import QApplication, QMessageBox
    QT_AVAILABLE = True
except ImportError:
    QT_AVAILABLE = False


@unittest.skipUnless(QT_AVAILABLE, "PySide6 not available")
class PanelChannelSwitchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from ui.widgets.daq_panels import AnalogChannelPanel
        self.panel = AnalogChannelPanel("A", "Dev1/ao2")
        self.dev = PlaceholderDaq(LocalTransport("Dev1")).connect()
        self.panel.set_device(self.dev)
        self.messages = patch.object(QMessageBox, "critical")
        self.messages.start()
        self.addCleanup(self.messages.stop)

    def tearDown(self):
        from tests import wait_idle
        self.panel.interrupt()
        self.dev.close()
        self.assertTrue(wait_idle())
        self.panel.deleteLater()
        self.app.processEvents()

    def wait(self):
        from tests import wait_idle
        self.assertTrue(wait_idle())
        self.assertFalse(self.panel._busy)

    def test_edit_then_switch_resets_voltage_without_live_replay(self):
        p = self.panel
        p.volt_spin.setValue(0.7)  # Requested voltage, still not applied.
        p.channel_edit.setText("Dev1/ao0")
        self.assertFalse(p.apply_btn.isEnabled())
        self.assertTrue(p.switch_channel_btn.isEnabled())
        # Enabling Live with a pending channel must not write the draft voltage.
        p.live_cb.setChecked(True)
        self.assertEqual(self.dev.last_applied, 0.0)
        p.switch_channel_btn.click()
        self.wait()
        self.assertEqual(self.dev.channel, "Dev1/ao0")
        self.assertEqual(self.dev.last_applied, 0.0)
        self.assertEqual(p.volt_spin.value(), 0.0)
        self.assertIn("Dev1/ao0", p.status_label.text())
        p.volt_spin.setValue(0.4)
        self.wait()
        self.assertEqual(self.dev.last_applied, 0.4)

    def test_slider_zero_does_not_unlock_a_nonzero_output(self):
        p = self.panel
        p.volt_spin.setValue(0.5)
        p.apply_output()
        self.wait()
        p.volt_spin.setValue(0.0)
        self.assertEqual(self.dev.last_applied, 0.5)
        self.assertFalse(p.channel_edit.isEnabled())
        p.channel_edit.setText("Dev1/ao0")
        p.switch_channel()
        self.assertEqual(self.dev.channel, "Dev1/ao2")
        p.stop_output()
        self.wait()
        self.assertTrue(p.channel_edit.isEnabled())
        self.assertTrue(p.switch_channel_btn.isEnabled())
        p.switch_channel()
        self.wait()
        self.assertEqual(self.dev.channel, "Dev1/ao0")

    def test_unknown_output_locks_channel_even_with_zero_slider(self):
        self.dev.last_applied = None
        self.panel._update_controls()
        self.assertEqual(self.panel.volt_spin.value(), 0.0)
        self.assertFalse(self.panel.channel_edit.isEnabled())
        self.panel.channel_edit.setText("Dev1/ao0")
        self.panel.switch_channel()
        self.assertEqual(self.dev.channel, "Dev1/ao2")

    def test_old_zero_failure_restores_channel_and_shows_unknown(self):
        ni = FakeNI()
        ni.fail_write = "Dev1/ao2"
        dev = NIDaqDevice(LocalTransport("Dev1"))
        dev._connected = True
        self.panel.set_device(dev)
        with patch("core.nidaq.nidaqmx", ni):
            self.panel.channel_edit.setText("Dev1/ao0")
            self.panel.switch_channel()
            self.wait()
        self.assertEqual(self.panel.channel_edit.text(), "Dev1/ao2")
        self.assertIsNone(dev.last_applied)
        self.assertFalse(self.panel.channel_edit.isEnabled())
        self.assertIn("UNKNOWN", self.panel.status_label.text())
        self.assertIn("UNKNOWN", self.panel.warn_text.text())
        self.assertEqual(len(ni.tasks), 1)

    def test_pending_work_is_discarded_after_reconnect(self):
        queued = []
        with patch("ui.workers.run_async", side_effect=lambda *args: queued.append(args)):
            self.panel.channel_edit.setText("Dev1/ao0")
            self.panel.switch_channel()
        replacement = PlaceholderDaq(LocalTransport("Dev1"), channel="Dev1/ao1").connect()
        self.addCleanup(replacement.close)
        self.panel.set_device(replacement)
        work, done, failed = queued[0]
        done(work())
        failed("late failure")
        self.assertEqual(self.dev.channel, "Dev1/ao2")
        self.assertEqual(self.panel.channel_edit.text(), "Dev1/ao1")
        self.assertFalse(self.panel._busy)

    def test_late_success_does_not_overwrite_new_session(self):
        queued = []
        with patch("ui.workers.run_async", side_effect=lambda *args: queued.append(args)):
            self.panel.channel_edit.setText("Dev1/ao0")
            self.panel.switch_channel()
        work, done, failed = queued[0]
        result = work()  # Old hardware operation completed, callback still queued.
        replacement = PlaceholderDaq(LocalTransport("Dev1"), channel="Dev1/ao1").connect()
        self.addCleanup(replacement.close)
        self.panel.set_device(replacement)
        self.panel.volt_spin.setValue(0.7)
        self.panel._set_busy(True)
        done(result)
        failed("late failure")
        self.assertEqual(self.panel.channel_edit.text(), "Dev1/ao1")
        self.assertEqual(self.panel.volt_spin.value(), 0.7)
        self.assertTrue(self.panel._busy)

    def test_peer_bound_and_pending_channels_are_reserved(self):
        from ui.pages.daq_page import DaqPage
        page = DaqPage()
        second = PlaceholderDaq(LocalTransport("Dev1"), channel="Dev1/ao3").connect()
        page.analog_a.set_device(self.dev)
        page.analog_b.set_device(second)
        queued = []
        try:
            with patch("ui.workers.run_async", side_effect=lambda *args: queued.append(args)), \
                 patch.object(QMessageBox, "warning") as warning:
                page.analog_a.channel_edit.setText("Dev1/ao0")
                page.analog_a.switch_channel()
                for target in ("/dev1/AO0", "Dev1/ao2"):
                    page.analog_b.channel_edit.setText(target)
                    page.analog_b.switch_channel()
                self.assertEqual(len(queued), 1)
                self.assertEqual(warning.call_count, 2)
                self.assertEqual(second.channel, "Dev1/ao3")
                self.assertFalse(page.analog_b._busy)
        finally:
            page.cleanup()
            second.close()
            page.deleteLater()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
