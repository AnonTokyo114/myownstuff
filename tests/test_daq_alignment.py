"""DAQ alignment 按钮的验收测试。

需求要点（报告第 3 节）：
  * 单击即提交固定 0.95 V，无需再点 Apply
  * 一次单击只提交一次输出（Live update 开/关都一样）
  * 数字框同步到 0.950，状态记录实际通道
  * 未连接 / 忙碌 / 通道待切换时不写
  * 写入失败显示错误、标 UNKNOWN，不能显示成功
  * 0.95 V 后属于非零输出，换端口须先成功归零
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import os

os.environ.setdefault("QT_API", "pyside6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication, QMessageBox
    HAVE_QT = True
except ImportError:                     # pragma: no cover
    QApplication = None                 # type: ignore[assignment]
    QMessageBox = None                  # type: ignore[assignment]
    HAVE_QT = False

from core.nidaq import PlaceholderDaq  # noqa: E402
from core.transport import LocalTransport  # noqa: E402


@unittest.skipUnless(HAVE_QT, "PySide6 not available")
class AlignmentButtonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from ui.widgets.daq_panels import ALIGNMENT_VOLTAGE, AnalogChannelPanel
        self.voltage = ALIGNMENT_VOLTAGE
        self.panel = AnalogChannelPanel("A", "Dev1/ao2")
        self.dev = PlaceholderDaq(LocalTransport("Dev1")).connect()
        self.panel.set_device(self.dev)
        self.messages = patch.object(QMessageBox, "critical")
        self.critical = self.messages.start()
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

    # ------------------------------------------------------------------
    def test_alignment_writes_the_fixed_voltage(self):
        p = self.panel
        p.alignment_btn.click()
        self.wait()
        self.assertAlmostEqual(self.dev.last_applied, self.voltage, places=6)
        self.assertAlmostEqual(p.volt_spin.value(), self.voltage, places=6)
        self.assertIn(self.dev.channel, p.status_label.text())

    def test_alignment_does_not_need_apply(self):
        """单击之后不需要再点 Apply —— 电压已经写进去了。"""
        p = self.panel
        p.alignment_btn.click()
        self.wait()
        self.assertAlmostEqual(self.dev.last_applied, self.voltage, places=6)

    def test_live_update_on_submits_once(self):
        """Live update 打开时也只能写一次 —— 而且必须是 0.95 V。

        打开 Live 本身会立刻提交一次自动输出（写当前控件电压）。
        必须先等它结束：否则 alignment 按钮还处于禁用状态，click() 是
        空操作，call_count 会数到那次 live 写入，看起来"通过"，
        其实一个 0.95 V 都没输出。
        """
        p = self.panel
        p.live_cb.setChecked(True)
        self.wait()                       # 等 live 的自动写入结束
        self.assertTrue(p.alignment_btn.isEnabled())
        with patch.object(self.dev, "write_voltage",
                          wraps=self.dev.write_voltage) as writer:
            p.alignment_btn.click()
            self.wait()
            writer.assert_called_once_with(self.voltage)

    def test_live_update_off_submits_once(self):
        p = self.panel
        p.live_cb.setChecked(False)
        self.wait()
        with patch.object(self.dev, "write_voltage",
                          wraps=self.dev.write_voltage) as writer:
            p.alignment_btn.click()
            self.wait()
            writer.assert_called_once_with(self.voltage)

    def test_disabled_when_not_connected(self):
        p = self.panel
        p.set_device(None)
        self.assertFalse(p.alignment_btn.isEnabled())
        with patch.object(self.dev, "write_voltage") as writer:
            p.alignment_btn.click()
            self.wait()
            self.assertEqual(writer.call_count, 0)

    def test_disabled_when_channel_is_pending(self):
        p = self.panel
        p.channel_edit.setText("Dev1/ao0")
        self.assertFalse(p.alignment_btn.isEnabled())
        # 直接调用处理函数也不能写
        with patch.object(self.dev, "write_voltage") as writer:
            p.alignment()
            self.wait()
            self.assertEqual(writer.call_count, 0)
        self.assertEqual(self.dev.channel, "Dev1/ao2")

    def test_failure_reports_error_and_never_claims_success(self):
        """写入失败：弹错误，状态里不能出现"输出 0.95 V"。

        设备层（NIDaqDevice.write_voltage）在写失败时自己把 last_applied
        置 None；这里 mock 的是面板侧看到的行为，只验证面板不谎报成功。
        """
        p = self.panel

        def boom(_volts):
            self.dev.last_applied = None      # 真实设备失败时就是这样
            raise RuntimeError("simulated write failure")

        with patch.object(self.dev, "write_voltage", side_effect=boom):
            p.alignment_btn.click()
            self.wait()
        self.assertTrue(self.critical.called)
        self.assertNotIn(f"{self.voltage:.3f} V", p.status_label.text())
        self.assertIn("unknown", p.status_label.text().lower())

    def test_alignment_blocks_channel_switch_until_zero(self):
        """0.95 V 是非零输出，换端口要先归零。"""
        p = self.panel
        p.alignment_btn.click()
        self.wait()
        self.assertFalse(p.channel_edit.isEnabled())
        p.channel_edit.setText("Dev1/ao0")
        self.assertFalse(p.switch_channel_btn.isEnabled())

        p.stop_btn.click()
        self.wait()
        self.assertEqual(self.dev.last_applied, 0.0)
        self.assertTrue(p.channel_edit.isEnabled())

    def test_other_panel_is_untouched(self):
        """A 路 alignment 不影响 B 路。"""
        from ui.widgets.daq_panels import AnalogChannelPanel
        other = AnalogChannelPanel("B", "Dev1/ao3")
        other_dev = PlaceholderDaq(LocalTransport("Dev1")).connect()
        other.set_device(other_dev)
        try:
            other.volt_spin.setValue(0.5)
            other.apply_output()
            self.assertTrue(other._tasks is not None)
            from tests import wait_idle
            self.assertTrue(wait_idle())
            self.assertAlmostEqual(other_dev.last_applied, 0.5, places=6)

            self.panel.alignment_btn.click()
            self.wait()
            self.assertAlmostEqual(self.dev.last_applied, self.voltage,
                                   places=6)
            self.assertAlmostEqual(other_dev.last_applied, 0.5, places=6)
        finally:
            other.interrupt()
            other_dev.close()
            other.deleteLater()


if __name__ == "__main__":
    unittest.main()
