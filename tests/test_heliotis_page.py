"""Stage 2: the Heliotis intensity window.

Runs in-process with the simulated camera only — no SDK, no hardware. The
worker thread is real, so the tests also verify the ownership split: the page
never touches a session, and stale generations are discarded.
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402


def _app():
    return QApplication.instance() or QApplication([])


class CameraRegistrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def test_camera_is_a_real_device_entry(self):
        from devicegui.base import DEVICE_APPS
        self.assertIn("camera", DEVICE_APPS)
        self.assertTrue(DEVICE_APPS["camera"].implemented,
                        "camera 卡片应该标为已实现")
        self.assertEqual(DEVICE_APPS["camera"].module,
                         "devicegui.camera_app")

    def test_camera_draws_plots(self):
        from devicegui.base import DRAWS_PLOTS
        self.assertIn("camera", DRAWS_PLOTS,
                      "camera 用 matplotlib，启动时要先设后端")

    def test_window_factory_returns_the_page(self):
        from devicegui.base import create_device_window
        from ui.pages.heliotis_page import HeliotisPage
        window = create_device_window("camera")
        try:
            self.assertIsInstance(window, HeliotisPage)
        finally:
            window.cleanup()
            window.deleteLater()


class HeliotisPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def make(self):
        from ui.pages.heliotis_page import HeliotisPage
        page = HeliotisPage()
        self.addCleanup(page.cleanup)
        return page

    def wait(self, predicate, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    # ------------------------------------------------------------------
    def test_initial_state(self):
        page = self.make()
        self.assertEqual([page.mode_box.itemData(i)
                          for i in range(page.mode_box.count())],
                         ["simulated", "hardware"])
        self.assertEqual(page.mode_box.currentData(), "simulated",
                         "模拟应是默认，不需要 SDK")
        self.assertFalse(page.connect_btn.isEnabled() is False)
        self.assertTrue(page.disconnect_btn.isEnabled() is False)
        self.assertTrue(page.start_btn.isEnabled() is False)
        self.assertIn("not set", page.producer_label.text().lower()
                      if "DIAPHUS" in page.producer_label.text() else "")

    def test_simulated_connect_and_preview(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected),
                        "模拟连接应在超时内完成")
        self.assertEqual(page.status_label.text(),
                         "Connected — press Start preview.")

        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0),
                        "没有收到预览包")
        packet = page._packets[-1]
        self.assertEqual(packet.mode, "intensity")
        self.assertEqual(packet.image.dtype, "float64")
        self.assertEqual(page._packets.maxlen, 2,
                         "预览队列必须有界")

        page._do_stop()
        page._do_disconnect()
        self.assertTrue(self.wait(lambda: not page._connected))
        self.assertFalse(page._previewing)

    def test_preview_requires_a_connection(self):
        page = self.make()
        page._do_start()
        self.assertFalse(page._previewing,
                         "未连接时 Start 不应开始预览")
        self.assertFalse(page.start_btn.isEnabled())

    def test_stale_generation_is_ignored(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))

        before = page.status_label.text()
        # 伪造一个旧连接的包
        from types import SimpleNamespace
        import numpy as np
        fake = SimpleNamespace(
            mode="intensity", burst_id=999, shape=(54, 80),
            image=np.zeros((54, 80), np.float64))
        page._on_packet(page._generation - 1, fake)
        self.assertEqual(page.status_label.text(), before,
                         "旧 generation 的包不应改动界面")

    def test_apply_updates_the_applied_configuration(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        self.assertEqual(page._applied.exposure_us, 14000)

        page.exposure_spin.setValue(10000)
        self.assertIn("Uncommitted", page.pending_label.text())
        page._do_apply()
        self.assertTrue(self.wait(
            lambda: page._applied.exposure_us == 10000),
            "Apply 之后会话里的配置应更新")
        self.assertEqual(page.pending_label.text(),
                         "No uncommitted changes")

    def test_controls_track_the_connection_state(self):
        page = self.make()
        self.assertTrue(page.connect_btn.isEnabled())
        self.assertFalse(page.start_btn.isEnabled())

        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        self.assertFalse(page.connect_btn.isEnabled())
        self.assertTrue(page.start_btn.isEnabled())
        self.assertTrue(page.apply_btn.isEnabled())

        page._do_start()
        self.assertFalse(page.start_btn.isEnabled())
        self.assertTrue(page.stop_btn.isEnabled())

    def test_close_waits_for_the_worker(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))

        from PySide6.QtGui import QCloseEvent
        event = QCloseEvent()
        page.closeEvent(event)
        # 第一次应请求关闭并忽略事件
        self.assertTrue(page._closing)

        self.assertTrue(self.wait(lambda: page._worker is None,
                                  timeout=8),
                        "worker 应在关闭后结束")

    def test_log_is_bounded(self):
        page = self.make()
        for index in range(500):
            page._append_log(f"line {index}")
        self.assertLessEqual(len(page._logs), 200)
        self.assertLessEqual(
            len(page.log_view.toPlainText().splitlines()), 200)


if __name__ == "__main__":
    unittest.main()
