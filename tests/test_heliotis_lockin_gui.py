"""Milestone 2 lock-in GUI tests (simulator only)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from PySide6.QtWidgets import QApplication  # noqa: E402

from core.heliotis import (  # noqa: E402
    AcquisitionPacket,
    CameraError,
    IntensityConfig,
    LockInConfig,
    LockInOffsetMap,
    LockInPacket,
)


def _app():
    return QApplication.instance() or QApplication([])


class LockInGuiTests(unittest.TestCase):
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

    def connect(self, page, mode="lockin"):
        page.acq_mode_box.setCurrentIndex(
            page.acq_mode_box.findData(mode))
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        return page

    def synthetic_packet(self, *, frames=4, rows=4, cols=5):
        iq = np.zeros((2, frames, rows, cols), dtype=np.float64)
        for frame in range(frames):
            iq[0, frame] = float(frame + 1)
            iq[1, frame] = -float(frame + 1)
        iq[0, :, 0, 1] = 0.0
        iq[1, :, 0, 1] = 0.0
        return LockInPacket(
            mode="lockin",
            config=LockInConfig(burst_frames=4, crop_pixels=0),
            session_revision=1, burst_id=7, shape=(frames, rows, cols),
            iq=iq, host_time_s=1.0, raw_planes=2 * frames,
            leading_frames_discarded=0)

    def offset_map(self, rows=4, cols=5, value_i=1.0, value_q=2.0):
        return LockInOffsetMap(
            map_id="testmap", offset_i=np.full((rows, cols), value_i),
            offset_q=np.full((rows, cols), value_q), created_at_s=1.0,
            attempted_captures=10, successful_captures=10,
            selected_frame_policy="last_retained_frame_per_capture",
            camera_identity="cam", applied_config={})

    # ---- selector / config -------------------------------------------
    def test_acquisition_selector_is_independent_of_connection_mode(self):
        page = self.make()
        self.assertEqual(
            [page.acq_mode_box.itemData(i)
             for i in range(page.acq_mode_box.count())],
            ["intensity", "lockin"])
        self.assertEqual(
            [page.mode_box.itemData(i)
             for i in range(page.mode_box.count())],
            ["simulated", "hardware"])
        self.assertEqual(page._acq_mode, "intensity")
        self.assertFalse(page._lockin_settings.isVisibleTo(page))
        self.assertTrue(page._intensity_settings.isVisibleTo(page))
        page.acq_mode_box.setCurrentIndex(
            page.acq_mode_box.findData("lockin"))
        self.app.processEvents()
        self.assertEqual(page._acq_mode, "lockin")
        self.assertFalse(page._intensity_settings.isVisibleTo(page))
        self.assertTrue(page._lockin_settings.isVisibleTo(page))
        self.assertTrue(page._offset_frame.isVisibleTo(page))

    def test_lockin_config_is_built_separately_and_validated(self):
        page = self.make()
        page.acq_mode_box.setCurrentIndex(
            page.acq_mode_box.findData("lockin"))
        page.lockin_freq_spin.setValue(12345)
        page.lockin_sensitivity_spin.setValue(0.25)
        page.lockin_time_constant_spin.setValue(7)
        page.lockin_burst_frames_spin.setValue(8)
        config = page._current_config()
        self.assertIsInstance(config, LockInConfig)
        self.assertEqual(config.ref_frequency_hz, 12345)
        self.assertAlmostEqual(config.sensitivity, 0.25)
        self.assertEqual(config.time_constant_periods, 7)
        self.assertEqual(config.burst_frames, 8)
        self.assertEqual(config.crop_pixels, 5)

        page.lockin_ref_source_box.setCurrentIndex(
            page.lockin_ref_source_box.findData("External"))
        with self.assertRaises(CameraError):
            page._current_config()
        page.lockin_ref_signal_edit.setText("FI2")
        config = page._current_config()
        self.assertEqual(config.reference_source_type, "External")
        self.assertEqual(config.reference_source_signal, "FI2")

    def test_intensity_config_and_lockin_settings_stay_distinct(self):
        page = self.make()
        page.freq_spin.setValue(7100)
        page.acq_mode_box.setCurrentIndex(
            page.acq_mode_box.findData("lockin"))
        page.lockin_freq_spin.setValue(12345)
        page.acq_mode_box.setCurrentIndex(
            page.acq_mode_box.findData("intensity"))
        self.assertEqual(page._current_config().ref_frequency_hz, 7100)
        page.acq_mode_box.setCurrentIndex(
            page.acq_mode_box.findData("lockin"))
        self.assertEqual(page._current_config().ref_frequency_hz, 12345)

    # ---- connect / preview / view mapping ----------------------------
    def test_lockin_connect_preview_and_channel_mapping(self):
        page = self.connect(self.make(), "lockin")
        self.assertIsInstance(page._applied, LockInConfig)
        self.assertEqual(page._connected_mode, "lockin")
        page._do_start()
        self.assertTrue(self.wait(
            lambda: isinstance(page._last_packet, LockInPacket)))
        packet = page._last_packet
        self.assertEqual(packet.iq.shape, (2, 20, 54, 80))
        self.assertEqual(page.lockin_frame_spin.value(), 19)
        self.assertEqual(page.lockin_frame_spin.maximum(), 19)
        self.assertIn("I raw", page.figure.axes[0].get_title())
        self.assertIn("frame 19/19", page.figure.axes[0].get_title())
        image = page.figure.axes[0].images[0].get_array()
        self.assertEqual(image.shape, (54, 80))
        self.assertEqual(float(page.figure.axes[0].get_aspect()), 1.0)
        page._do_stop()

    def test_synthetic_lockin_frame_channel_amplitude_phase_and_mask(self):
        page = self.make()
        page._acq_mode = "lockin"
        packet = self.synthetic_packet()
        page._on_packet(0, packet)
        self.assertEqual(page.lockin_frame_spin.value(), 3)
        np.testing.assert_array_equal(
            page._last_display_image, packet.iq[0, 3])
        self.assertIn("I raw", page.figure.axes[0].get_title())
        self.assertIn("burst 7", page.figure.axes[0].get_title())
        self.assertIn("4×5", page.figure.axes[0].get_title())

        page.lockin_frame_spin.setValue(1)
        self.app.processEvents()
        np.testing.assert_array_equal(
            page._last_display_image, packet.iq[0, 1])
        self.assertIn("frame 1/3", page.figure.axes[0].get_title())

        page.view_channel_box.setCurrentIndex(
            page.view_channel_box.findData("Q"))
        self.app.processEvents()
        np.testing.assert_array_equal(
            page._last_display_image, packet.iq[1, 1])

        page.view_channel_box.setCurrentIndex(
            page.view_channel_box.findData("amplitude"))
        self.app.processEvents()
        # frame 1: I=2, Q=-2 except the (0,1) pixel which is 0/0
        self.assertAlmostEqual(float(page._last_display_image[0, 0]),
                               np.hypot(2.0, 2.0))
        self.assertAlmostEqual(float(page._last_display_image[0, 1]), 0.0)
        self.assertIn("amplitude", page.figure.axes[0].get_title())

        page.view_channel_box.setCurrentIndex(
            page.view_channel_box.findData("phase"))
        self.app.processEvents()
        self.assertTrue(np.isnan(page._last_display_image[0, 1]))
        self.assertAlmostEqual(
            float(page._last_display_image[0, 0]),
            np.arctan2(-2.0, 2.0))
        self.assertIn("phase", page.figure.axes[0].get_title())

        page._on_roi_selected((0, 0, 0, 1))
        self.assertIn("masked 1", page.roi_label.text())
        self.assertEqual(len(page.figure.axes[0].patches), 1)

        page.phase_mask_spin.setValue(5.0)
        self.app.processEvents()
        self.assertTrue(np.all(np.isnan(page._last_display_image)))
        page._on_roi_selected((0, 0, 0, 1))
        self.assertIn("all", page.roi_label.text())
        self.assertIn("masked", page.roi_label.text())

    def test_corrected_view_uses_per_channel_maps_without_mutating_raw(self):
        page = self.make()
        page._acq_mode = "lockin"
        packet = self.synthetic_packet()
        raw_before = packet.iq.copy()
        page._on_packet(0, packet)
        from dataclasses import asdict
        page._offset_map = LockInOffsetMap(
            map_id="testmap",
            offset_i=np.full((4, 5), 1.0),
            offset_q=np.full((4, 5), 2.0),
            created_at_s=1.0, attempted_captures=10,
            successful_captures=10,
            selected_frame_policy="last_retained_frame_per_capture",
            camera_identity=None, applied_config=asdict(packet.config),
            readback=dict(packet.readback), raw_shape=None)
        page._offset_status = {"effective": True, "enabled": True,
                               "compatible": True, "map_present": True,
                               "map": page._offset_map.metadata()}
        page.lockin_frame_spin.setValue(1)
        page._refresh_display()
        self.assertIn("I corrected", page.figure.axes[0].get_title())
        np.testing.assert_allclose(page._last_display_image,
                                   packet.iq[0, 1] - 1.0)
        page.view_channel_box.setCurrentIndex(
            page.view_channel_box.findData("Q"))
        self.app.processEvents()
        np.testing.assert_allclose(page._last_display_image,
                                   packet.iq[1, 1] - 2.0)
        page.view_channel_box.setCurrentIndex(
            page.view_channel_box.findData("amplitude"))
        self.app.processEvents()
        expected_amp = np.hypot(packet.iq[0, 1] - 1.0,
                                packet.iq[1, 1] - 2.0)
        np.testing.assert_allclose(page._last_display_image, expected_amp)
        np.testing.assert_array_equal(packet.iq, raw_before)
        page._offset_status = {"effective": False, "enabled": False,
                               "compatible": True, "map_present": True,
                               "map": page._offset_map.metadata()}
        page._refresh_display()
        self.assertIn("amplitude", page.figure.axes[0].get_title())

    def test_both_geometries_render_without_transpose_or_extra_crop(self):
        page = self.make()
        intensity = AcquisitionPacket(
            mode="intensity", config=IntensityConfig(), session_revision=1,
            burst_id=3, shape=(502, 542),
            image=np.zeros((502, 542), dtype=np.float64), host_time_s=1.0)
        page._on_packet(0, intensity)
        self.assertEqual(page._last_display_image.shape, (502, 542))
        self.assertEqual(
            page.figure.axes[0].images[0].get_array().shape, (502, 542))
        self.assertEqual(float(page.figure.axes[0].get_aspect()), 1.0)

        page._acq_mode = "lockin"
        iq = np.zeros((2, 2, 532, 512), dtype=np.float64)
        lockin = LockInPacket(
            mode="lockin",
            config=LockInConfig(burst_frames=4, crop_pixels=5),
            session_revision=1, burst_id=4, shape=(2, 532, 512), iq=iq,
            host_time_s=1.0, raw_planes=8, leading_frames_discarded=0)
        page._on_packet(0, lockin)
        self.assertEqual(page._last_display_image.shape, (532, 512))
        self.assertEqual(
            page.figure.axes[0].images[0].get_array().shape, (532, 512))
        self.assertIn("532×512", page.status_label.text())
        self.assertEqual(float(page.figure.axes[0].get_aspect()), 1.0)

    def test_popout_and_roi_work_for_lockin_packets(self):
        page = self.make()
        page._acq_mode = "lockin"
        page._on_packet(0, self.synthetic_packet())
        page._do_popout()
        self.assertIs(page._view.parent(), page._popout)
        page._on_roi_selected((0, 1, 1, 2))
        self.assertIn("rows 0–1", page.roi_label.text())
        page._dock_view()
        self.assertIs(page._view.parent(), page._view_host)
        self.assertIn("rows 0–1", page.roi_label.text())

    def test_applied_setting_change_clears_cached_burst(self):
        page = self.connect(self.make(), "lockin")
        page._do_start()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        page._do_stop()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        page.lockin_freq_spin.setValue(12000)
        page._do_apply()
        self.assertTrue(self.wait(
            lambda: page._applied is not None
            and page._applied.ref_frequency_hz == 12000))
        # The old 10000 Hz burst must not stay visible/exportable as if it
        # belonged to the new settings.
        self.assertIsNone(page._last_packet)
        self.assertEqual(len(page.figure.axes[0].images), 0)
        self.assertIn("cached burst cleared", page.log_view.toPlainText())

    def test_packet_level_compatibility_blocks_correction_and_export(self):
        import json as json_module
        from dataclasses import asdict
        page = self.make()
        page._acq_mode = "lockin"
        old_config = LockInConfig(ref_frequency_hz=10000,
                                  burst_frames=4, crop_pixels=0)
        iq = np.zeros((2, 4, 4, 5), dtype=np.float64)
        iq[0] = 5.0
        iq[1] = 7.0
        packet = LockInPacket(
            mode="lockin", config=old_config, session_revision=1,
            burst_id=9, shape=(4, 4, 5), iq=iq, host_time_s=1.0,
            readback={})
        map_config = LockInConfig(ref_frequency_hz=12000,
                                  burst_frames=4, crop_pixels=0)
        page._offset_map = LockInOffsetMap(
            map_id="newmap",
            offset_i=np.ones((4, 5), dtype=np.float64),
            offset_q=np.ones((4, 5), dtype=np.float64),
            created_at_s=1.0, attempted_captures=10,
            successful_captures=10,
            selected_frame_policy="last_retained_frame_per_capture",
            camera_identity=None, applied_config=asdict(map_config),
            readback={}, raw_shape=None)
        page._offset_status = {
            "map_present": True, "compatible": True, "enabled": True,
            "effective": True, "differences": {},
            "map": page._offset_map.metadata()}
        page._on_packet(0, packet)
        self.assertIn("I raw", page.figure.axes[0].get_title())
        self.assertIn("incompatible", page.figure.axes[0].get_title())
        np.testing.assert_array_equal(page._last_display_image, iq[0, -1])
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "old.npz"
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName",
                       return_value=(str(target), "")):
                page._do_save_npy()
            with np.load(target, allow_pickle=False) as data:
                self.assertNotIn("i_corrected", data.files)
                metadata = json_module.loads(str(data["metadata_json"]))
            self.assertFalse(metadata["correction"]["effective"])
            self.assertIn("ref_frequency_hz",
                          metadata["correction"]["differences"])
            self.assertEqual(metadata["offset_map"]["map_id"], "newmap")

    # ---- mode switching ----------------------------------------------
    def test_mode_switch_while_connected_releases_and_reconnects(self):
        page = self.connect(self.make(), "intensity")
        self.assertIsInstance(page._applied, IntensityConfig)
        page._do_start()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        generation = page._generation
        worker = page._worker
        page.acq_mode_box.setCurrentIndex(
            page.acq_mode_box.findData("lockin"))
        self.assertTrue(self.wait(
            lambda: page._connected
            and page._connected_mode == "lockin"
            and not page._switching, timeout=12),
            f"switch failed: {page.status_label.text()}")
        self.assertIs(page._worker, worker)
        self.assertGreater(page._generation, generation)
        self.assertIsInstance(page._applied, LockInConfig)
        self.assertFalse(page._previewing, "switch must stop preview")
        self.assertIsNone(page._last_packet)
        self.assertIn("lockin", worker._session.mode)

        page.acq_mode_box.setCurrentIndex(
            page.acq_mode_box.findData("intensity"))
        self.assertTrue(self.wait(
            lambda: page._connected
            and page._connected_mode == "intensity"
            and not page._switching, timeout=12),
            f"switch back failed: {page.status_label.text()}")
        self.assertIsInstance(page._applied, IntensityConfig)
        self.assertFalse(page._previewing)

    def test_invalid_external_pin_cannot_desync_mode_switch(self):
        page = self.connect(self.make(), "lockin")
        page.lockin_ref_source_box.setCurrentIndex(
            page.lockin_ref_source_box.findData("External"))
        self.app.processEvents()
        self.assertIn("Invalid configuration", page.lockin_pending_label.text())
        self.assertEqual(page._connected_mode, "lockin")
        self.assertTrue(page._connected)

        page.acq_mode_box.setCurrentIndex(
            page.acq_mode_box.findData("intensity"))
        self.assertTrue(self.wait(
            lambda: page._connected_mode == "intensity"
            and not page._switching, timeout=12))
        self.assertEqual(page._acq_mode, "intensity")

        page.acq_mode_box.setCurrentIndex(
            page.acq_mode_box.findData("lockin"))
        for _ in range(3):
            self.app.processEvents()
        # The invalid target profile must not change the selector or the
        # connected session; the selector returns to the actual mode.
        self.assertEqual(page.acq_mode_box.currentData(), "intensity")
        self.assertEqual(page._acq_mode, "intensity")
        self.assertEqual(page._connected_mode, "intensity")
        self.assertFalse(page._switching)
        self.assertEqual(page._worker._session.mode, "intensity")
        self.assertTrue(page.start_btn.isEnabled())
        self.assertIn("Cannot switch acquisition mode",
                      page.status_label.text())

        # The rejected Lock-in panel is hidden, so its invalid field cannot
        # be repaired while connected. A normal user disconnects, selects
        # Lock-in (draft editing is allowed while disconnected), fixes the
        # fields, then connects.
        page._do_disconnect()
        self.assertTrue(self.wait(lambda: not page._connected))
        page.acq_mode_box.setCurrentIndex(
            page.acq_mode_box.findData("lockin"))
        self.app.processEvents()
        self.assertEqual(page._acq_mode, "lockin")
        self.assertFalse(page._connected)
        self.assertTrue(page.lockin_freq_spin.isEnabled())
        self.assertTrue(page.lockin_ref_source_box.isEnabled())
        self.assertTrue(page.lockin_ref_signal_edit.isEnabled())
        self.assertTrue(page.lockin_ref_signal_edit.isVisibleTo(page))
        self.assertFalse(page.lockin_apply_btn.isEnabled(),
                         "Apply must still require a connected session")
        self.assertTrue(page.connect_btn.isEnabled())

        page.lockin_trigger_mode_box.setCurrentIndex(
            page.lockin_trigger_mode_box.findData("External"))
        self.app.processEvents()
        self.assertTrue(page.lockin_trigger_source_edit.isEnabled())
        self.assertTrue(page.lockin_trigger_source_edit.isVisibleTo(page))
        page.lockin_ref_signal_edit.setText("FI2")
        page.lockin_trigger_source_edit.setText("TRIG")
        self.app.processEvents()
        self.assertNotIn("Invalid configuration",
                         page.lockin_pending_label.text())

        page._do_connect()
        self.assertTrue(page._connecting)
        self.assertFalse(page.lockin_ref_source_box.isEnabled(),
                         "settings lock while connecting")
        self.assertFalse(page.lockin_ref_signal_edit.isEnabled())
        self.assertTrue(self.wait(lambda: page._connected, timeout=12))
        self.assertEqual(page._connected_mode, "lockin")
        self.assertEqual(page._worker._session.mode, "lockin")
        self.assertTrue(page.lockin_apply_btn.isEnabled())
        applied = page._applied
        self.assertEqual(applied.reference_source_type, "External")
        self.assertEqual(applied.reference_source_signal, "FI2")
        self.assertEqual(applied.measurement_initiation_mode, "External")
        self.assertEqual(applied.measurement_trigger_source, "TRIG")

    # ---- offset GUI flow ---------------------------------------------
    def test_acquire_offset_and_toggle_correction_in_gui(self):
        page = self.connect(self.make(), "lockin")
        page._do_start()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        page._do_acquire_offset()
        self.assertTrue(page._offset_acquiring)
        self.assertTrue(self.wait(lambda: not page._offset_acquiring,
                                  timeout=40))
        self.assertIsNotNone(page._offset_map)
        self.assertIn("10/10", page.offset_progress_label.text())
        self.assertTrue(page.offset_enable_check.isEnabled())
        self.assertFalse(page.offset_enable_check.isChecked())
        self.assertTrue(page._previewing, "preview should resume")
        packet = page._last_packet
        raw_before = packet.iq.copy()
        page.offset_enable_check.setChecked(True)
        self.assertTrue(self.wait(
            lambda: page._offset_status.get("effective"), timeout=8))
        # Display-only changes must not invalidate the matching map.
        page.cmap_box.setCurrentIndex(page.cmap_box.findData("magma"))
        page.range_mode_box.setCurrentIndex(
            page.range_mode_box.findData("manual"))
        self.app.processEvents()
        self.assertTrue(page._offset_status.get("effective"))
        page.view_channel_box.setCurrentIndex(
            page.view_channel_box.findData("I"))
        self.assertTrue(self.wait(
            lambda: "I corrected" in page.figure.axes[0].get_title(),
            timeout=8))
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        np.testing.assert_array_equal(packet.iq, raw_before,
                                      "raw packet must not be modified")
        page.offset_enable_check.setChecked(False)
        self.assertTrue(self.wait(
            lambda: not page._offset_status.get("effective"), timeout=8))
        self.assertTrue(self.wait(
            lambda: "I raw" in page.figure.axes[0].get_title(), timeout=8))
        page._do_stop()

    def test_cancel_then_immediate_restart_waits_full_settle(self):
        page = self.connect(self.make(), "lockin")
        nested = page._worker._session
        original = nested.acquire_offset_sample
        calls = []

        def wrapped():
            calls.append(time.monotonic())
            return original()

        nested.acquire_offset_sample = wrapped
        try:
            page._do_acquire_offset()
            start = time.monotonic()
            while time.monotonic() - start < 0.2:
                self.app.processEvents()
                time.sleep(0.005)
            page._do_stop()
            self.assertTrue(self.wait(lambda: not page._offset_acquiring,
                                      timeout=6))
            self.assertEqual(calls, [],
                             "cancelled calibration must not sample")

            restart = time.monotonic()
            page._do_acquire_offset()
            self.assertTrue(self.wait(lambda: not page._offset_acquiring,
                                      timeout=30))
        finally:
            nested.acquire_offset_sample = original
        self.assertGreaterEqual(len(calls), 1)
        self.assertGreaterEqual(
            calls[0] - restart, 0.45,
            "a delayed timer from the cancelled calibration started the new "
            "calibration before its 0.5 s settle")

    def test_offset_zero_success_reports_failure_and_keeps_no_map(self):
        page = self.connect(self.make(), "lockin")
        session = page._worker._session
        original = session.acquire_offset_sample

        def fail():
            raise CameraError("simulated capture timeout")

        session.acquire_offset_sample = fail
        try:
            page._do_acquire_offset()
            self.assertTrue(self.wait(lambda: not page._offset_acquiring,
                                      timeout=30))
        finally:
            session.acquire_offset_sample = original
        self.assertIsNone(page._offset_map)
        self.assertFalse(page.offset_enable_check.isEnabled())
        self.assertIn("0 of 10", page.log_view.toPlainText())
        self.assertIn("failed", page.offset_progress_label.text())

    def test_offset_cancel_restores_modulation_and_does_not_resume_preview(self):
        page = self.connect(self.make(), "lockin")
        page._do_start()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        page._do_acquire_offset()
        page._do_stop()
        self.assertTrue(self.wait(lambda: not page._offset_acquiring,
                                  timeout=10))
        self.assertFalse(page._previewing)
        self.assertIn("cancelled", page.offset_progress_label.text())
        worker = page._worker
        readback = worker._session.status().get("readback") or {}
        led = readback.get("led_settings") or {}
        self.assertEqual(led.get("mode"), "On",
                         "modulation mode must be restored on cancel")
        # No delayed capture step or preview restart after cancellation.
        for _ in range(40):
            self.app.processEvents()
            time.sleep(0.02)
        self.assertFalse(page._previewing)
        self.assertFalse(worker._previewing)

    def test_close_window_during_offset_restores_modulation(self):
        from PySide6.QtGui import QCloseEvent
        page = self.connect(self.make(), "lockin")
        nested = page._worker._session
        camera = nested._session._camera
        node = camera.node_map
        page._do_acquire_offset()
        event = QCloseEvent()
        page.closeEvent(event)
        self.assertFalse(event.isAccepted())
        self.assertTrue(page._closing)
        self.assertTrue(self.wait(lambda: page._worker is None, timeout=10))
        self.assertEqual(node.SignalGeneratorModulationMode.value, "On")

    def test_offset_restore_failure_is_reported(self):
        page = self.connect(self.make(), "lockin")
        session = page._worker._session
        strategy = session._session._strategy
        original = strategy.set_modulation_mode

        def failing(mode):
            if mode == "On":
                raise RuntimeError("simulated restore failure")
            original(mode)

        strategy.set_modulation_mode = failing
        try:
            page._do_acquire_offset()
            self.assertTrue(self.wait(lambda: not page._offset_acquiring,
                                      timeout=30))
        finally:
            strategy.set_modulation_mode = original
        self.assertIsNone(page._offset_map)
        self.assertFalse(page.offset_enable_check.isEnabled())
        self.assertIn("failed", page.offset_progress_label.text())
        self.assertFalse(page._previewing)

    # ---- export -------------------------------------------------------
    def test_lockin_burst_export_metadata_and_corrected_arrays(self):
        page = self.connect(self.make(), "lockin")
        page._do_start()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        page._do_stop()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        packet = page._last_packet
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            raw_path = folder / "raw.npz"
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName",
                       return_value=(str(raw_path), "")):
                page._do_save_npy()
            self.assertTrue(raw_path.exists())
            self.assertTrue((folder / "raw.json").exists())
            with np.load(raw_path, allow_pickle=False) as data:
                self.assertEqual(data["i_raw"].shape, (20, 54, 80))
                self.assertEqual(data["q_raw"].shape, (20, 54, 80))
                self.assertNotIn("i_corrected", data.files)
                metadata = json.loads(str(data["metadata_json"]))
            np.testing.assert_array_equal(np.asarray(
                np.load(raw_path, allow_pickle=False)["i_raw"]),
                packet.iq[0])
            self.assertEqual(metadata["mode"], "lockin")
            self.assertEqual(metadata["requested_frames"], 20)
            self.assertEqual(metadata["retained_frames"], 20)
            self.assertEqual(metadata["raw_planes"], 40)
            self.assertEqual(metadata["cropped_shape"], [54, 80])
            self.assertEqual(metadata["raw_shape"], [64, 80])
            self.assertEqual(metadata["crop_pixels"], 5)
            self.assertFalse(metadata["correction"]["effective"])
            self.assertIn("not a sensor", metadata["timestamp_provenance"])

            page._do_acquire_offset()
            self.assertTrue(self.wait(lambda: not page._offset_acquiring,
                                      timeout=40))
            page._do_stop()
            self.assertTrue(self.wait(lambda: not page._previewing,
                                      timeout=5))
            for _ in range(10):
                self.app.processEvents()
            stopped_packet = page._last_packet
            page.offset_enable_check.setChecked(True)
            self.assertTrue(self.wait(
                lambda: page._offset_status.get("effective"), timeout=8))
            corrected_path = folder / "corrected.npz"
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName",
                       return_value=(str(corrected_path), "")):
                page._do_save_npy()
            with np.load(corrected_path, allow_pickle=False) as data:
                self.assertIn("i_corrected", data.files)
                self.assertIn("q_corrected", data.files)
                self.assertIn("offset_i", data.files)
                self.assertIn("offset_q", data.files)
                np.testing.assert_array_equal(
                    data["i_raw"], stopped_packet.iq[0])
                np.testing.assert_allclose(
                    data["i_corrected"],
                    stopped_packet.iq[0]
                    - page._offset_map.offset_i[None, :, :])
                metadata = json.loads(str(data["metadata_json"]))
            self.assertTrue(metadata["correction"]["effective"])
            self.assertEqual(metadata["offset_map"]["map_id"],
                             page._offset_map.map_id)
            self.assertTrue((folder / "corrected.json").exists())

    def test_intensity_npy_export_still_writes_the_plain_image(self):
        page = self.connect(self.make(), "intensity")
        page._do_start()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        page._do_stop()
        packet = page._last_packet
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "frame.npy"
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName",
                       return_value=(str(target), "")):
                page._do_save_npy()
            loaded = np.load(target)
        np.testing.assert_array_equal(loaded, packet.image)


if __name__ == "__main__":
    unittest.main()
