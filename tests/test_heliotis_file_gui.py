"""JSON/TIFF single-burst workflow, using the real worker and simulator."""
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import numpy as np
from PySide6.QtWidgets import QApplication

from core.heliotis import IntensityConfig, LockInConfig
from core.heliotis.files import settings_document
from ui.pages.heliotis_page import HeliotisPage

try:
    import tifffile
except ImportError:
    tifffile = None


class FileGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make(self):
        page = HeliotisPage()
        self.addCleanup(page.cleanup)
        return page

    def wait(self, predicate, timeout=12):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    def load(self, page, document):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "load.json"
            path.write_text(json.dumps(document))
            with patch("ui.pages.heliotis_page.QFileDialog.getOpenFileName", return_value=(str(path), "")):
                page._do_load_settings()

    def test_load_disconnected_draft_and_save_preset(self):
        page = self.make()
        page.ip_edit.setText("selected-camera")
        config = LockInConfig(ref_frequency_hz=12345, burst_frames=60,
                              reference_source_type="External", reference_source_signal="FI2",
                              measurement_initiation_mode="External", measurement_trigger_source="TRIG")
        self.load(page, {"mode": "lockin", "applied_config": asdict(config), "readback": {"actual_ref_frequency_hz": 999}})
        actual = page._current_config()
        self.assertEqual(actual.ref_frequency_hz, 12345)
        self.assertEqual(actual.burst_frames, 60)
        self.assertEqual(actual.reference_source_signal, "FI2")
        self.assertEqual(actual.measurement_trigger_source, "TRIG")
        self.assertEqual(actual.ip_address, "selected-camera")
        self.assertEqual(page.mode_box.currentData(), "simulated")
        self.assertFalse(page._connected)
        self.assertIsNone(page._applied)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "preset.json"
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName", return_value=(str(path), "")):
                page._do_save_settings()
            saved = json.loads(path.read_text())
            self.assertEqual(saved["config"]["burst_frames"], 60)
            self.assertNotIn("ip_address", saved["config"])

    def test_invalid_document_does_not_change_form_or_write_settings(self):
        page = self.make()
        before = page._current_config()
        writes = []
        page._apply_requested.connect(writes.append)
        self.load(page, {"mode": "lockin", "config": {"burst_frames": 60, "reference_source_type": "External"}})
        self.assertEqual(page._current_config(), before)
        self.assertEqual(page._acq_mode, "intensity")
        self.assertEqual(writes, [])
        self.assertIn("Load settings failed", page.log_view.toPlainText())

    def test_out_of_form_range_deviation_does_not_mutate_connected_state(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        worker = page._worker
        before_config = page._current_config()
        before_applied = page._applied
        writes = []
        page._apply_requested.connect(writes.append)
        document = {
            "format": "heliotis-camera-settings/1",
            "mode": "lockin",
            "config": {
                "ref_frequency_hz": 12000,
                "sensitivity": 0.5,
                "time_constant_periods": 10,
                "coupling": "DC",
                "burst_frames": 20,
                "reference_source_type": "External",
                "reference_source_signal": "FI2",
                "reference_frequency_scaler": "Off",
                "expected_frequency_deviation": 101.0,
                "measurement_initiation_mode": "Internal",
                "measurement_trigger_source": None,
                "crop_pixels": 5,
            },
        }
        self.load(page, document)
        self.assertEqual(page._current_config(), before_config)
        self.assertEqual(page._acq_mode, "intensity")
        self.assertIs(page._worker, worker)
        self.assertEqual(writes, [])
        self.assertEqual(page._applied, before_applied)
        self.assertEqual(page.lockin_ref_deviation_spin.value(), 1.0)
        self.assertEqual(page.lockin_freq_spin.value(), 10000)
        self.assertEqual(page._worker._session.mode, "intensity")
        self.assertIn("Load settings failed", page.log_view.toPlainText())

    def test_connected_profile_switch_and_automatic_apply_while_previewing(self):
        page = self.make()
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        worker = page._worker
        self.load(page, settings_document(LockInConfig(burst_frames=8)))
        self.assertTrue(self.wait(lambda: page._connected_mode == "lockin" and not page._switching))
        self.assertIs(page._worker, worker)
        self.assertEqual(page._applied.burst_frames, 8)
        page._do_start()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        self.load(page, settings_document(LockInConfig(ref_frequency_hz=12000, burst_frames=6)))
        self.assertTrue(self.wait(lambda: page._applied.ref_frequency_hz == 12000))
        self.assertTrue(self.wait(lambda: page._last_packet is not None and page._last_packet.n_frames == 6))
        self.assertTrue(page._previewing)
        page._do_stop()
        self.load(page, settings_document(IntensityConfig(exposure_us=10000)))
        self.assertTrue(self.wait(lambda: page._connected_mode == "intensity" and not page._switching))
        self.assertEqual(page._applied.exposure_us, 10000)

    def test_settings_actions_are_locked_during_busy_states(self):
        page = self.make()
        for flag in ("_connecting", "_switching", "_offset_acquiring", "_closing"):
            with self.subTest(flag=flag):
                setattr(page, flag, True)
                page._update_controls()
                self.assertFalse(page.load_settings_btn.isEnabled())
                self.assertFalse(page.save_settings_btn.isEnabled())
                with patch("ui.pages.heliotis_page.QFileDialog.getOpenFileName") as dialog:
                    page._do_load_settings()
                    dialog.assert_not_called()
                setattr(page, flag, False)
        page._update_controls()
        self.assertTrue(page.load_settings_btn.isEnabled())

    @unittest.skipIf(tifffile is None, "TIFF export extra not installed")
    def test_tiff_default_exports_complete_changed_length_and_reloads_json(self):
        page = self.make()
        self.load(page, settings_document(LockInConfig(burst_frames=6)))
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        page._do_stop()
        self.assertTrue(self.wait(lambda: not page._worker._previewing))
        self.app.processEvents()
        packet = page._last_packet
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "six.tif"
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName", return_value=(str(path), "")) as dialog:
                page._do_save_npy()
                self.assertEqual(dialog.call_args.args[2], "heliotis-lockin.tif")
            actual = tifffile.imread(Path(folder) / "six_I.tif")
            self.assertEqual(actual.shape, (6, 54, 80))
            np.testing.assert_array_equal(actual, packet.iq[0])
            metadata = json.loads((Path(folder) / "six_metadata.json").read_text())
            self.assertEqual(metadata["retained_frames"], 6)
            self.assertEqual(metadata["files"]["i_raw"], "six_I.tif")
            npz_path = Path(folder) / "six.NPZ"
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName", return_value=(str(npz_path), "")):
                page._do_save_npy()
            self.assertTrue(npz_path.is_file())
            self.assertFalse(Path(str(npz_path) + ".npz").exists())
            with np.load(npz_path, allow_pickle=False) as saved:
                np.testing.assert_array_equal(saved["i_raw"], packet.iq[0])
            page._do_disconnect()
            self.assertTrue(self.wait(lambda: not page._connected))
            self.load(page, metadata)
            self.assertEqual(page._current_config().burst_frames, 6)

    @unittest.skipIf(tifffile is None, "TIFF export extra not installed")
    def test_export_keeps_pre_dialog_identity_and_correction_snapshot(self):
        page = self.make()
        self.load(page, settings_document(LockInConfig(burst_frames=4)))
        page._do_connect()
        self.assertTrue(self.wait(lambda: page._connected))
        page._do_start()
        self.assertTrue(self.wait(lambda: page._last_packet is not None))
        page._do_stop()
        self.assertTrue(self.wait(lambda: not page._worker._previewing))
        self.app.processEvents()
        page._do_acquire_offset()
        self.assertTrue(self.wait(lambda: not page._offset_acquiring))
        page.offset_enable_check.setChecked(True)
        self.assertTrue(self.wait(lambda: page._offset_status.get("effective")))
        identity, packet, baseline = page._camera_identity, page._last_packet, page._offset_map.offset_i.copy()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "snapshot.tif"
            def during_dialog(*args):
                page._camera_identity = "later-status"
                page._offset_map = None
                page._offset_status = {}
                return str(path), ""
            with patch("ui.pages.heliotis_page.QFileDialog.getSaveFileName", side_effect=during_dialog):
                page._do_save_npy()
            metadata = json.loads((Path(folder) / "snapshot_metadata.json").read_text())
            self.assertEqual(metadata["camera_identity"], identity)
            self.assertTrue(metadata["correction"]["effective"])
            result = tifffile.imread(Path(folder) / "snapshot_I.tif")
            np.testing.assert_array_equal(result, (packet.iq[0] - baseline).astype(np.float32))


if __name__ == "__main__":
    unittest.main()
