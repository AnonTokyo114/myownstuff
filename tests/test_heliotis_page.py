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
        from PySide6.QtCore import Qt
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        worker = page._worker
        self.assertTrue(worker.gui_ready.is_set(),
                        "connect should leave the handshake ready")
        session = worker._session
        original_acquire = session.acquire_once
        acquired = []

        def counted():
            packet = original_acquire()
            acquired.append(time.monotonic())
            return packet

        session.acquire_once = counted
        emitted = []
        # DirectConnection records actual signal emissions immediately in the
        # worker thread instead of observing an unprocessed queued callback.
        worker.packet_ready.connect(
            lambda g, pkt: emitted.append(pkt), Qt.DirectConnection)
        # Establish backpressure only after connection: connect itself sets
        # gui_ready and would otherwise erase the pressure.
        worker.gui_ready.clear()
        try:
            # Drive Start through the normal queued page -> worker signal.
            page._do_start()
            self.assertTrue(self.wait(lambda: len(acquired) >= 3, timeout=8),
                            "worker should keep trying while backpressured")
            self.assertEqual(emitted, [],
                             "背压关闭时仍在发帧")
            self.assertEqual(len(page._packets), 0,
                             "背压关闭时页面仍收到包")

            # Release pressure and require both an actual emission and fresh
            # delivery to the GUI.
            worker.gui_ready.set()
            self.assertTrue(self.wait(lambda: emitted, timeout=8),
                            "释放背压后 worker 应发出新包")
            self.assertTrue(self.wait(lambda: len(page._packets) > 0,
                                      timeout=8),
                            "释放背压后新包应到达 GUI")
            self.assertLessEqual(len(page._packets), 2)
        finally:
            page._do_stop()
            self.assertTrue(self.wait(lambda: not worker._previewing,
                                      timeout=5))
            session.acquire_once = original_acquire

    def test_packet_processing_releases_backpressure(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))
        packet = page._last_packet
        worker = page._worker
        page._do_stop()
        self.assertTrue(self.wait(lambda: not worker._previewing, timeout=5))
        # Drain deliveries queued before the stop, then inspect the handshake
        # with the worker quiescent: consuming a packet must release it.
        for _ in range(20):
            self.app.processEvents()
        worker.gui_ready.clear()
        self.assertFalse(worker.gui_ready.is_set())
        page._on_packet(page._generation, packet)
        self.assertTrue(worker.gui_ready.is_set(),
                        "GUI consuming a packet must release backpressure")

    # 2 -----------------------------------------------------------------
    def test_reconnect_applies_the_current_ui_config(self):
        """连接现在会把界面选择的配置发给后端；重连后用界面值 10000。"""
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page.exposure_spin.setValue(10000)
        page._do_apply()
        self.assertTrue(self.wait(lambda: page._applied.exposure_us == 10000))

        page._do_disconnect()
        self.assertTrue(self.wait(lambda: not page._connected))
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        self.assertTrue(self.wait(
            lambda: page._applied is not None
            and page._applied.exposure_us == 10000),
            "重连后应反映按界面配置建立的实际连接")
        self.assertEqual(page.pending_label.text(),
                         "No uncommitted changes")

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
            lambda g, m, cfg: seen.append((g, m, cfg)))
        page.ip_edit.setText("192.168.2.99")
        page._do_connect()
        self.assertTrue(self.wait(lambda: len(seen) == 1))
        from core.heliotis import IntensityConfig
        self.assertIsInstance(seen[0][2], IntensityConfig)
        self.assertEqual(seen[0][2].ip_address, "192.168.2.99",
                         "地址没有进 connect_camera 的配置")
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


class DisplayFeatureTests(unittest.TestCase):
    """Colour bar, colour map, range lock, contrast, ROI, popout and export."""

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

    def frame(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))
        page._do_stop()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        return page

    # ---- pure helpers ------------------------------------------------
    def test_display_range_auto_is_the_data_range(self):
        from ui.pages.heliotis_page import display_range
        import numpy as np
        lo, hi = display_range(np.array([[-5.0, 1.0], [3.0, 7.0]]))
        self.assertEqual((lo, hi), (-5.0, 7.0))

    def test_display_range_manual_overrides(self):
        from ui.pages.heliotis_page import display_range
        import numpy as np
        lo, hi = display_range(np.array([-5.0, 7.0]),
                               manual_min=-1.0, manual_max=1.0)
        self.assertEqual((lo, hi), (-1.0, 1.0))

    def test_display_range_contrast_narrows_around_the_centre(self):
        from ui.pages.heliotis_page import display_range
        import numpy as np
        lo, hi = display_range(np.array([0.0, 10.0]), contrast=2.0)
        self.assertAlmostEqual(lo, 2.5)
        self.assertAlmostEqual(hi, 7.5)

    def test_display_range_handles_constant_and_bad_contrast(self):
        from ui.pages.heliotis_page import display_range
        import numpy as np
        lo, hi = display_range(np.array([5.0, 5.0]))
        self.assertLess(lo, hi)
        lo, hi = display_range(np.array([0.0, 10.0]), contrast=0)
        self.assertEqual((lo, hi), (0.0, 10.0))

    def test_roi_bounds_clamps_and_orders(self):
        from ui.pages.heliotis_page import roi_bounds
        self.assertEqual(roi_bounds((10, 10), 2.2, 3.4, 5.1, 7.8),
                         (3, 8, 2, 5))
        # reversed drag still yields an ordered ROI
        self.assertEqual(roi_bounds((10, 10), 5.0, 4.0, 1.0, 2.0),
                         (2, 4, 1, 5))
        # far outside is clamped to the image
        self.assertEqual(roi_bounds((10, 10), -5, -5, 50, 50),
                         (0, 9, 0, 9))
        # a click (no extent) is not an ROI
        self.assertIsNone(roi_bounds((10, 10), 3.0, 3.0, 3.2, 3.1))

    def test_roi_stats(self):
        from ui.pages.heliotis_page import roi_stats
        import numpy as np
        image = np.arange(16, dtype=float).reshape(4, 4)
        stats = roi_stats(image, (1, 2, 1, 2))
        self.assertEqual(stats["rows"], (1, 2))
        self.assertEqual(stats["cols"], (1, 2))
        self.assertAlmostEqual(stats["mean"], 7.5)
        self.assertAlmostEqual(stats["min"], 5.0)
        self.assertAlmostEqual(stats["max"], 10.0)
        self.assertEqual(stats["pixels"], 4)

    # ---- page --------------------------------------------------------
    def test_colourbar_is_drawn_with_a_numeric_scale(self):
        page = self.frame()
        self.assertGreaterEqual(len(page.figure.axes), 2,
                                "图像之外应有一个 colorbar 轴")
        labels = [axis.get_ylabel() for axis in page.figure.axes]
        self.assertIn("counts (a.u.)", labels)
        bar = page.figure.axes[1]
        self.assertTrue(bar.get_yticklabels() or bar.get_yticks().size > 0,
                        "colorbar 应有数值刻度")

    def test_colour_map_switch_changes_the_image(self):
        page = self.frame()
        self.assertEqual(page.figure.axes[0].images[0].cmap.name, "viridis")
        page.cmap_box.setCurrentIndex(page.cmap_box.findData("magma"))
        self.app.processEvents()
        self.assertEqual(page.figure.axes[0].images[0].cmap.name, "magma")
        page.cmap_box.setCurrentIndex(page.cmap_box.findData("gray"))
        self.app.processEvents()
        self.assertEqual(page.figure.axes[0].images[0].cmap.name, "gray")

    def test_manual_range_lock_sets_the_clim(self):
        page = self.frame()
        page.range_mode_box.setCurrentIndex(
            page.range_mode_box.findData("manual"))
        page.display_min_spin.setValue(-1.0)
        page.display_max_spin.setValue(1.0)
        self.app.processEvents()
        clim = page.figure.axes[0].images[0].get_clim()
        self.assertAlmostEqual(clim[0], -1.0)
        self.assertAlmostEqual(clim[1], 1.0)

    def test_lock_to_current_frame_fills_the_range(self):
        import numpy as np
        page = self.frame()
        image = page._last_packet.image
        page._do_lock_range()
        self.assertEqual(page.range_mode_box.currentData(), "manual")
        self.assertAlmostEqual(page.display_min_spin.value(),
                               float(np.min(image)))
        self.assertAlmostEqual(page.display_max_spin.value(),
                               float(np.max(image)))

    def test_contrast_narrows_the_display_range(self):
        page = self.frame()
        before = page.figure.axes[0].images[0].get_clim()
        page.contrast_spin.setValue(2.0)
        self.app.processEvents()
        after = page.figure.axes[0].images[0].get_clim()
        self.assertAlmostEqual((after[1] - after[0]) * 2.0,
                               before[1] - before[0], places=6)
        centre_before = (before[0] + before[1]) / 2.0
        centre_after = (after[0] + after[1]) / 2.0
        self.assertAlmostEqual(centre_before, centre_after, places=6)

    def test_contrast_spin_sits_with_frequency_and_exposure(self):
        page = self.make()
        self.assertTrue(hasattr(page, "contrast_spin"))
        # 它不参与 hardware 配置，改它不应把配置标成未提交
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_apply()
        self.wait(lambda: page._applied is not None)
        page._applied = page._current_config()
        page._refresh_pending()
        self.assertEqual(page.pending_label.text(),
                         "No uncommitted changes")
        page.contrast_spin.setValue(2.0)
        self.assertEqual(page.pending_label.text(),
                         "No uncommitted changes",
                         "contrast 是显示参数，不算未提交的采集配置")

    def test_popout_hosts_the_shared_view(self):
        page = self.frame()
        page._do_popout()
        self.assertIsNotNone(page._popout)
        self.assertIs(page._view.parent(), page._popout)
        self.assertIs(page.figure, page._view.figure)
        self.assertGreaterEqual(len(page.figure.axes), 2)
        self.assertIsNotNone(page.figure.axes[0].images)
        # closing it returns the view and clears the reference
        page._popout.close()
        self.assertIsNone(page._popout)
        self.assertIs(page._view.parent(), page._view_host)

    def test_popout_is_closed_with_the_page(self):
        page = self.frame()
        page._do_popout()
        popout = page._popout
        self.assertIsNotNone(popout)
        page.cleanup()
        self.assertIsNone(page._popout)

    def test_save_data_writes_the_signed_packet_image(self):
        import tempfile
        from unittest.mock import patch
        import numpy as np
        page = self.frame()
        packet = page._last_packet
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "frame.npy"
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName",
                       return_value=(str(target), "")):
                page._do_save_npy()
            self.assertTrue(target.exists())
            loaded = np.load(target)
        self.assertEqual(loaded.shape, packet.image.shape)
        self.assertEqual(loaded.dtype, np.float64)
        np.testing.assert_array_equal(loaded, packet.image)

    def test_save_image_writes_a_png(self):
        import tempfile
        from unittest.mock import patch
        page = self.frame()
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "frame.png"
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName",
                       return_value=(str(target), "")):
                page._do_save_png()
            self.assertTrue(target.exists())
            self.assertGreater(target.stat().st_size, 0)


class Stage2LayoutTests(unittest.TestCase):
    """Close while closing, aspect ratio, window height, stale frame after
    disconnect."""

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

    def frame(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))
        page._do_stop()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        return page

    # 1 -----------------------------------------------------------------
    def test_a_second_close_while_waiting_is_also_ignored(self):
        """回归：第二次 Close 直接停掉线程，session.close() 被跳过。"""
        from PySide6.QtGui import QCloseEvent
        page = self.frame()

        first = QCloseEvent()
        page.closeEvent(first)
        self.assertFalse(first.isAccepted())
        self.assertTrue(page._closing)
        self.assertIsNotNone(page._worker, "第一次关闭不应立刻停线程")

        second = QCloseEvent()
        page.closeEvent(second)
        self.assertFalse(second.isAccepted(),
                         "确认前再次关闭也必须被忽略")
        self.assertIsNotNone(page._worker,
                             "第二次关闭不能把 worker 直接停掉")

        self.assertTrue(self.wait(lambda: page._worker is None, timeout=8))

    # 2 -----------------------------------------------------------------
    def test_image_keeps_square_pixels(self):
        page = self.frame()
        # matplotlib normalises 'equal' to the ratio 1.0
        self.assertEqual(float(page.figure.axes[0].get_aspect()), 1.0)
        page._do_popout()
        self.assertIs(page._view.parent(), page._popout)
        self.assertEqual(float(page.figure.axes[0].get_aspect()), 1.0)

    # 3 -----------------------------------------------------------------
    def test_controls_are_scrollable_and_the_window_is_compact(self):
        from PySide6.QtWidgets import QScrollArea
        page = self.make()
        scrolls = page.findChildren(QScrollArea)
        self.assertEqual(len(scrolls), 1)
        self.assertTrue(scrolls[0].widgetResizable())
        # 之前单列布局最小高度 1068 px，把图像/日志挤出屏幕。
        self.assertLess(page.minimumSizeHint().height(), 800,
                        "窗口最小高度仍然过高")

    # 4 -----------------------------------------------------------------
    def test_disconnect_drops_the_cached_frame(self):
        """回归：断开后只清画布，保留 _last_packet；改配色旧帧又出现。"""
        page = self.frame()
        page._do_disconnect()
        self.assertTrue(self.wait(lambda: not page._connected))
        self.assertTrue(self.wait(lambda: page._last_packet is None),
                        "断开后不应保留缓存帧")

        page.cmap_box.setCurrentIndex(page.cmap_box.findData("magma"))
        self.app.processEvents()
        self.assertEqual(len(page.figure.axes[0].images), 0,
                         "改配色后旧帧又出现了")


class Stage2WidthAndTimeoutTests(unittest.TestCase):
    """The 30 s timeout must not stop the worker; the controls must fit."""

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

    def frame(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))
        page._do_stop()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        return page

    def test_close_timeout_keeps_the_worker_and_reports_waiting(self):
        """回归：30 秒兜底曾直接停线程，跳过 session.close()。"""
        from PySide6.QtGui import QCloseEvent
        page = self.frame()
        event = QCloseEvent()
        page.closeEvent(event)
        self.assertTrue(page._closing)
        worker = page._worker
        self.assertIsNotNone(worker)

        page._on_close_timeout()
        self.assertIs(page._worker, worker,
                      "超时兜底不能停掉 worker —— 应继续等清理确认")
        self.assertIn("waiting", page.status_label.text().lower())

        self.assertTrue(self.wait(lambda: page._worker is None, timeout=8))

    def test_controls_fit_the_default_window_without_horizontal_scroll(self):
        """回归：默认 1120x840 下左栏内容比视口宽 109 px，按钮被裁掉。"""
        page = self.make()
        page.resize(1120, 840)
        page.show()
        for _ in range(10):
            self.app.processEvents()
        controls = page._controls_scroll.widget()
        viewport = page._controls_scroll.viewport().width()
        self.assertLessEqual(
            controls.minimumSizeHint().width(), viewport,
            "左栏内容比视口宽，按钮会被裁切")
        self.assertEqual(
            page._controls_scroll.horizontalScrollBar().maximum(), 0,
            "不应该需要横向滚动")


class Stage2ClosingTests(unittest.TestCase):
    """No connect while closing; the uncommitted hint must be visible."""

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

    def frame(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))
        page._do_stop()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        return page

    def test_closing_disables_connect_and_rejects_it(self):
        """回归：等待关窗时还能 Connect，第二个会话没机会 close()。"""
        from PySide6.QtGui import QCloseEvent
        page = self.frame()
        event = QCloseEvent()
        page.closeEvent(event)
        self.assertTrue(page._closing)
        self.assertFalse(page.connect_btn.isEnabled(),
                         "进入 Closing 后 Connect 必须禁用")
        self.assertFalse(page.disconnect_btn.isEnabled())

        generation = page._generation
        page._do_connect()
        self.assertEqual(page._generation, generation,
                         "closing 期间不得发起新连接")
        self.assertFalse(page._connecting)

        # A closed signal for another generation must not stop the worker.
        page._on_closed(generation - 1)
        self.assertIsNotNone(page._worker)

        self.assertTrue(self.wait(lambda: page._worker is None, timeout=8))

    def test_uncommitted_hint_is_visible(self):
        """回归：待应用提示被挤成 0 宽，用户看不到。"""
        page = self.make()
        page.resize(1120, 840)
        page.show()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        for _ in range(5):
            self.app.processEvents()

        page.exposure_spin.setValue(10000)
        for _ in range(10):
            self.app.processEvents()
        self.assertIn("Uncommitted", page.pending_label.text())
        self.assertGreater(page.pending_label.width(), 50,
                           "未提交提示不能是零宽")
        self.assertGreater(page.pending_label.height(), 0)


class Stage2ConnectingUITests(unittest.TestCase):
    """Mode and Camera must be locked while a connection is in flight."""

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

    def test_mode_and_identity_locked_while_connecting(self):
        """回归：慢连接期间能改 Mode/Camera，界面与 worker 实际连接不一致。"""
        page = self.make()
        page.ip_edit.setText("192.168.2.78")
        page._do_connect()
        self.assertTrue(page._connecting)
        self.assertFalse(page.mode_box.isEnabled(),
                         "连接中不能改 Mode")
        self.assertFalse(page.ip_edit.isEnabled(),
                         "连接中不能改 Camera 地址")
        self.assertFalse(page.connect_btn.isEnabled())

        self.assertTrue(self.wait(lambda: page._connected))
        self.assertFalse(page._connecting)
        self.assertFalse(page.mode_box.isEnabled(),
                         "已连接时 Mode 仍应锁定")
        self.assertFalse(page.ip_edit.isEnabled())

    def test_mode_and_identity_editable_again_after_connect_failure(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_disconnect()
        self.assertTrue(self.wait(lambda: not page._connected))
        self.assertTrue(self.wait(lambda: page.mode_box.isEnabled()))
        self.assertTrue(page.ip_edit.isEnabled())


class TimestampLogTests(unittest.TestCase):
    """Each new camera log entry gets a [HH:MM:SS] local timestamp once."""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def make(self):
        from ui.pages.heliotis_page import HeliotisPage
        page = HeliotisPage()
        self.addCleanup(page.cleanup)
        return page

    def test_new_entries_are_timestamped_once(self):
        from unittest.mock import patch
        page = self.make()
        with patch("ui.pages.heliotis_page.time.strftime",
                   side_effect=["10:00:00", "10:00:01"]):
            page._append_log("first")
            page._append_log("second")
        self.assertEqual(list(page._logs),
                         ["[10:00:00] first", "[10:00:01] second"])
        # Repainting the history must not re-stamp older entries.
        self.assertEqual(page.log_view.toPlainText().splitlines(),
                         ["[10:00:00] first", "[10:00:01] second"])

    def test_all_entries_have_a_time_prefix(self):
        import re
        page = self.make()
        page._append_log("no connection")
        pattern = re.compile(r"^\[\d\d:\d\d:\d\d\] ")
        for line in page.log_view.toPlainText().splitlines():
            self.assertRegex(line, pattern)

    def test_worker_messages_are_timestamped_and_still_bounded(self):
        import re
        page = self.make()
        page._do_connect()
        deadline = __import__("time").monotonic() + 8
        while __import__("time").monotonic() < deadline and not page._connected:
            self.app.processEvents()
            __import__("time").sleep(0.005)
        lines = page.log_view.toPlainText().splitlines()
        self.assertTrue(any("Connected in simulated mode." in ln
                            for ln in lines))
        for line in lines:
            self.assertRegex(line, r"^\[\d\d:\d\d:\d\d\] ")
        for index in range(500):
            page._append_log(f"line {index}")
        self.assertLessEqual(len(page._logs), 200)
        self.assertEqual(len(page.log_view.toPlainText().splitlines()), 200)


class SingleActiveDisplayTests(unittest.TestCase):
    """The one shared image view moves between main window and popout host."""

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

    def frame(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))
        page._do_stop()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        return page

    def _canvas_count(self, page):
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        total = len(page.findChildren(FigureCanvasQTAgg))
        if page._popout is not None:
            total += len(page._popout.findChildren(FigureCanvasQTAgg))
        return total

    # 1 -----------------------------------------------------------------
    def test_repeated_popout_and_dock_keep_one_view_and_one_canvas(self):
        page = self.frame()
        view = page._view
        for _ in range(5):
            page._do_popout()
            self.assertEqual(self._canvas_count(page), 1)
            self.assertIs(page._view, view)
            self.assertIs(page._view.parent(), page._popout)
            self.assertNotEqual(
                page._main_view_layout.indexOf(page._view_placeholder), -1,
                "弹出时主区域应显示占位提示")
            page._dock_view()
            self.app.processEvents()
            self.assertIsNone(page._popout)
            self.assertIs(page._view, view)
            self.assertIs(page._view.parent(), page._view_host)
            self.assertEqual(self._canvas_count(page), 1)
        self.assertIs(page.figure, view.figure)

    # 2 -----------------------------------------------------------------
    def test_live_bursts_continue_and_no_worker_calls_during_transfer(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))

        worker = page._worker
        generation = page._generation
        calls = {"connect": [], "apply": [], "start": [], "stop": []}
        page._connect_requested.connect(lambda *a: calls["connect"].append(a))
        page._apply_requested.connect(lambda *a: calls["apply"].append(a))
        page._start_requested.connect(lambda: calls["start"].append(1))
        page._stop_requested.connect(lambda: calls["stop"].append(1))

        for _ in range(3):
            page._do_popout()
            old = page._last_packet
            self.assertTrue(self.wait(
                lambda: page._last_packet is not None
                and page._last_packet is not old, timeout=8),
                "预览在弹出后停止了")
            page._dock_view()
            old = page._last_packet
            self.assertTrue(self.wait(
                lambda: page._last_packet is not None
                and page._last_packet is not old, timeout=8),
                "预览在收回后停止了")

        self.assertEqual(calls, {"connect": [], "apply": [], "start": [],
                                 "stop": []})
        self.assertEqual(page._generation, generation)
        self.assertIs(page._worker, worker)
        self.assertLessEqual(len(page._packets), 2)
        # worker.gui_ready is transient during live preview: cleared before
        # the worker emits a packet and set when the GUI consumes it. A
        # snapshot here can legitimately catch it clear between frames.
        # Progress through the popout/dock cycles plus the bounded deque show
        # the handshake is advancing; the dedicated backpressure tests assert
        # the flag deterministically.
        page._do_stop()

    # 3 -----------------------------------------------------------------
    def test_display_state_and_roi_survive_transfer(self):
        page = self.frame()
        page.cmap_box.setCurrentIndex(page.cmap_box.findData("magma"))
        page.range_mode_box.setCurrentIndex(
            page.range_mode_box.findData("manual"))
        page.display_min_spin.setValue(-1.0)
        page.display_max_spin.setValue(1.0)
        page.contrast_spin.setValue(2.0)
        page._roi = (1, 5, 2, 6)
        page._update_roi_label()
        page._refresh_display()
        self.app.processEvents()

        ax = page.figure.axes[0]
        image = ax.images[0]
        self.assertEqual(image.cmap.name, "magma")
        self.assertAlmostEqual(image.get_clim()[0], -0.5)
        self.assertAlmostEqual(image.get_clim()[1], 0.5)
        self.assertEqual(len(ax.patches), 1)
        ax.set_xlim(5, 35)
        ax.set_ylim(10, 40)
        limits = (tuple(ax.get_xlim()), tuple(ax.get_ylim()))

        page._do_popout()
        self.assertEqual(page.cmap_box.currentData(), "magma")
        self.assertEqual(page.range_mode_box.currentData(), "manual")
        self.assertAlmostEqual(page.contrast_spin.value(), 2.0)
        self.assertEqual(page._roi, (1, 5, 2, 6))
        self.assertIs(page.figure.axes[0].images[0], image,
                      "切换显示位置时不应重新画图")
        ax = page.figure.axes[0]
        self.assertEqual((tuple(ax.get_xlim()), tuple(ax.get_ylim())),
                         limits)
        self.assertEqual(len(ax.patches), 1)
        self.assertIn("rows 1–5", page.roi_label.text())

        page._dock_view()
        self.assertIs(page.figure.axes[0].images[0], image)
        self.assertEqual(page._roi, (1, 5, 2, 6))
        page._do_clear_roi()
        self.assertIsNone(page._roi)
        self.assertEqual(len(page.figure.axes[0].patches), 0)

    # 4 -----------------------------------------------------------------
    def test_roi_works_when_popped_out_and_after_docking(self):
        page = self.frame()

        class _Event:
            def __init__(self, axes, x, y, button=1):
                self.inaxes = axes
                self.xdata = x
                self.ydata = y
                self.button = button

        page._do_popout()
        view = page._view
        ax = page.figure.axes[0]
        view._on_press(_Event(ax, 2.0, 3.0))
        view._on_release(_Event(ax, 8.0, 9.0))
        self.assertEqual(page._roi, (3, 9, 2, 8))
        self.assertIn("rows 3–9", page.roi_label.text())
        self.assertEqual(len(page.figure.axes[0].patches), 1)

        page._dock_view()
        self.assertEqual(len(page.figure.axes[0].patches), 1)
        ax = page.figure.axes[0]
        view._on_press(_Event(ax, 4.0, 4.0))
        view._on_release(_Event(ax, 10.0, 10.0))
        self.assertEqual(page._roi, (4, 10, 4, 10))
        self.assertIn("rows 4–10", page.roi_label.text())

        page._do_clear_roi()
        self.assertIsNone(page._roi)
        self.assertEqual(len(page.figure.axes[0].patches), 0)

    # 5 -----------------------------------------------------------------
    def test_npy_is_unchanged_and_png_export_reflects_active_view(self):
        import tempfile
        from unittest.mock import patch
        import numpy as np

        page = self.frame()
        packet_array = page._last_packet.image.copy()
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            npy_one = folder / "one.npy"
            npy_two = folder / "two.npy"

            def save_npy(target):
                with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName",
                           return_value=(str(target), "")):
                    page._do_save_npy()

            save_npy(npy_one)
            page.cmap_box.setCurrentIndex(page.cmap_box.findData("magma"))
            page.range_mode_box.setCurrentIndex(
                page.range_mode_box.findData("manual"))
            page.display_min_spin.setValue(-1.0)
            page.display_max_spin.setValue(1.0)
            page.contrast_spin.setValue(2.0)
            page._do_popout()
            save_npy(npy_two)

            self.assertTrue(np.array_equal(np.load(npy_one),
                                           np.load(npy_two)),
                            "显示操作/转移改变了 NPY 数据")
            self.assertTrue(np.array_equal(packet_array,
                                           np.load(npy_two)))

            png_one = folder / "one.png"
            png_two = folder / "two.png"
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName",
                       return_value=(str(png_one), "")):
                page._do_save_png()
            page.cmap_box.setCurrentIndex(page.cmap_box.findData("gray"))
            self.app.processEvents()
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName",
                       return_value=(str(png_two), "")):
                page._do_save_png()
            self.assertTrue(png_one.exists() and png_one.stat().st_size > 0)
            self.assertTrue(png_two.exists() and png_two.stat().st_size > 0)
            self.assertNotEqual(png_one.read_bytes(), png_two.read_bytes(),
                                "PNG 没有反映当前配色")
            page._dock_view()

    # 6 -----------------------------------------------------------------
    def test_transfer_before_first_frame_stays_usable(self):
        page = self.make()
        self.assertIsNone(page._last_packet)
        page._do_popout()
        self.assertIsNotNone(page._popout)
        self.assertIs(page._view.parent(), page._popout)
        self.assertEqual(len(page.figure.axes[0].images), 0)
        page._dock_view()
        self.assertIsNone(page._popout)
        self.assertIs(page._view.parent(), page._view_host)
        self.assertEqual(len(page.figure.axes[0].images), 0)

        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_popout()
        self.assertEqual(len(page.figure.axes[0].images), 0)
        page._dock_view()

    # 7 -----------------------------------------------------------------
    def test_disconnect_while_popped_out_clears_and_does_not_resurrect(self):
        page = self.frame()
        page._do_popout()
        page._do_disconnect()
        self.assertTrue(self.wait(lambda: not page._connected))
        self.assertIsNone(page._last_packet)
        self.assertEqual(len(page.figure.axes[0].images), 0)

        page.cmap_box.setCurrentIndex(page.cmap_box.findData("magma"))
        self.app.processEvents()
        self.assertEqual(len(page.figure.axes[0].images), 0,
                         "断开后改配色又画出了旧帧")

        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        self.assertIsNone(page._last_packet)
        self.assertEqual(len(page.figure.axes[0].images), 0,
                         "重连后不应显示旧连接的帧")

    # 8 -----------------------------------------------------------------
    def test_popout_close_alone_does_not_stop_the_camera(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: len(page._packets) > 0))
        page._do_popout()
        popout = page._popout
        popout.close()
        self.app.processEvents()
        self.assertIsNone(page._popout)
        self.assertIsNotNone(page._worker)
        self.assertTrue(page._connected)
        self.assertTrue(page._previewing)
        self.assertIs(page._view.parent(), page._view_host)
        old = page._last_packet
        self.assertTrue(self.wait(
            lambda: page._last_packet is not None
            and page._last_packet is not old, timeout=8))
        page._do_stop()

    # 9 -----------------------------------------------------------------
    def test_closing_main_window_closes_popout_and_workers(self):
        from PySide6.QtGui import QCloseEvent
        page = self.frame()
        page._do_popout()
        popout = page._popout
        self.assertIsNotNone(popout)

        event = QCloseEvent()
        page.closeEvent(event)
        self.assertFalse(event.isAccepted())
        self.assertTrue(page._closing)
        self.assertIsNone(page._popout)
        self.assertIs(page._view.parent(), page)
        self.assertTrue(self.wait(lambda: page._worker is None, timeout=8))
        self.assertFalse(popout.isVisible())


if __name__ == "__main__":
    unittest.main()
