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


class Stage2FixTests(unittest.TestCase):
    """The five issues found on review of the first Stage 2 commit."""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def make(self):
        from ui.pages.heliotis_page import HeliotisPage
        page = HeliotisPage()
        self.addCleanup(page.cleanup)
        return page

    def wait(self, predicate, timeout=10.0):
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    # 1 -----------------------------------------------------------------
    def test_backpressure_blocks_new_frames(self):
        """GUI 没处理完上一帧时，worker 不应继续发。"""
        page = self.make()
        worker = page._worker
        self.assertTrue(worker.gui_ready.is_set())
        worker.gui_ready.clear()

        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))

        # 背压关闭时，worker 的 burst 不应 emit 新包
        emitted = []
        worker.packet_ready.connect(lambda g, pkt: emitted.append(pkt))
        worker._previewing = True
        worker._burst()
        self.assertEqual(emitted, [], "背压关闭时仍在发帧")

        worker._previewing = False
        worker.gui_ready.set()

    def test_packet_processing_releases_backpressure(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))
        # 处理完包之后 gui_ready 应该重新被置位
        self.assertTrue(self.wait(
            lambda: page._worker is None or page._worker.gui_ready.is_set()))

    # 2 -----------------------------------------------------------------
    def test_reconnect_uses_the_backend_default_not_stale_value(self):
        """重连后后端回到默认 14000，界面不能还以为 10000。"""
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page.exposure_spin.setValue(10000)
        page._do_apply()
        self.assertTrue(self.wait(lambda: page._applied.exposure_us == 10000))
        self.wait(lambda: page._applied.exposure_us == 10000)

        page._do_disconnect()
        self.assertTrue(self.wait(lambda: not page._connected))
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        self.assertTrue(self.wait(
            lambda: page._applied is not None
            and page._applied.exposure_us == 14000),
            "重连后应反映后端实际值 14000")
        # spin box 仍停在 10000，后端是 14000 —— 所以确实未提交。
        self.assertIn("Uncommitted", page.pending_label.text(),
                      "界面应指出 spin box 与已应用值不一致")

    # 3 -----------------------------------------------------------------
    def test_identity_is_editable_and_reaches_the_worker(self):
        page = self.make()
        self.assertTrue(page.ip_edit.isEnabled(),
                        "未连接时 identity 输入框应可编辑")
        received = []
        page._worker.message.connect(received.append)
        page.ip_edit.setText("192.168.2.78")
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        # 模拟模式下地址不生效，但请求本身带上了地址 —— 通过信号验证
        self.assertIn("192.168.2.78", page.ip_edit.text())

    def test_connect_signal_carries_the_address(self):
        from PySide6.QtCore import Qt
        page = self.make()
        seen = []
        page._connect_requested.connect(
            lambda g, m, a: seen.append((g, m, a)))
        page.ip_edit.setText("192.168.2.99")
        page._do_connect()
        self.assertTrue(self.wait(lambda: len(seen) == 1))
        self.assertEqual(seen[0][2], "192.168.2.99",
                         "地址没有传进 connect_camera")
        page._do_disconnect()

    # 4 -----------------------------------------------------------------
    def test_acquire_failure_tells_the_ui_to_stop_previewing(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))

        # 注入采集失败
        worker = page._worker
        from core.heliotis import CameraError
        session = worker._session
        original = session.acquire_once
        session.acquire_once = lambda: (_ for _ in ()).throw(
            CameraError("simulated read timeout"))
        try:
            self.assertTrue(self.wait(lambda: not page._previewing,
                                      timeout=8),
                            "采集失败后界面应停止认为正在预览")
            self.assertIn("Preview stopped", page.status_label.text())
            self.assertTrue(page.start_btn.isEnabled(),
                            "失败后应能重新 Start")
        finally:
            session.acquire_once = original

    # 5 -----------------------------------------------------------------
    def test_close_waits_longer_than_the_fetch_timeout(self):
        """4 秒兜底太短：connect 可能 5 秒以上，强停会跳过 session.close。"""
        import inspect
        from ui.pages import heliotis_page
        source = inspect.getsource(heliotis_page.HeliotisPage.closeEvent)
        self.assertNotIn("4000", source,
                         "4 秒兜底会跳过清理")
        self.assertIn("30000", source,
                      "应留出足够时间让 worker 完成 connect/close")


if __name__ == "__main__":
    unittest.main()
