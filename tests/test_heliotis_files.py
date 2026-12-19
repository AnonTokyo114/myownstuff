"""Settings import and numeric TIFF round trips without camera SDKs."""
import json
from dataclasses import asdict
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import core.heliotis.files as files_module
from core.heliotis.files import read_settings, settings_document, write_tiff_burst
from core.heliotis.models import CameraError, IntensityConfig, LockInConfig, LockInOffsetMap, LockInPacket

try:
    import tifffile
except ImportError:
    tifffile = None


class SettingsTests(unittest.TestCase):
    def load(self, document):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.json"
            path.write_text(json.dumps(document), encoding="utf-8-sig")
            return read_settings(path, camera_address="selected-camera")

    def test_preset_round_trip_targets_selected_camera(self):
        config = LockInConfig(ref_frequency_hz=12345, burst_frames=60,
                              reference_source_type="External", reference_source_signal="FI2")
        restored = self.load(settings_document(config))
        self.assertEqual(restored.ref_frequency_hz, 12345)
        self.assertEqual(restored.burst_frames, 60)
        self.assertEqual(restored.reference_source_signal, "FI2")
        self.assertEqual(restored.ip_address, "selected-camera")

    def test_existing_burst_metadata_loads_only_applied_settings(self):
        config = LockInConfig(burst_frames=100)
        document = {"format": "heliotis-lockin-burst/1", "mode": "lockin",
                    "applied_config": asdict(config), "readback": {"actual_ref_frequency_hz": 999},
                    "correction": {"enabled": True}, "offset_map": {"map_id": "old"}}
        restored = self.load(document)
        self.assertEqual(restored.burst_frames, 100)
        self.assertEqual(restored.ref_frequency_hz, config.ref_frequency_hz)
        self.assertFalse(hasattr(restored, "offset_map"))

    def test_intensity_round_trip(self):
        restored = self.load(settings_document(IntensityConfig(exposure_us=10000)))
        self.assertIsInstance(restored, IntensityConfig)
        self.assertEqual(restored.exposure_us, 10000)

    def test_invalid_input_is_rejected_before_form_updates(self):
        invalid_values = [
            {"sensitivity": 2}, {"sensitivity": 0.12345},
            {"expected_frequency_deviation": 0.123}, {"crop_pixels": 0},
            {"burst_frames": True}, {"burst_frames": 901},
            {"reference_source_type": "External", "reference_source_signal": None},
            {"reference_source_type": "External", "reference_source_signal": True},
            {"reference_source_type": "External", "reference_source_signal": " FI2 "},
            {"measurement_initiation_mode": "External", "measurement_trigger_source": " "},
            {"expected_frequency_deviation": 100.01},
            {"expected_frequency_deviation": 101.0},
            {"expected_frequency_deviation": -0.01},
            {"unexpected_write": 12},
        ]
        for values in invalid_values:
            with self.subTest(values=values), self.assertRaises(CameraError):
                self.load({"mode": "lockin", "config": values})
        for document in [[], {}, {"mode": "unknown", "config": {}},
                         {"format": "heliotis-camera-settings/2", "mode": "lockin", "config": {}},
                         {"mode": "intensity", "config": {"exposure_us": 300000}},
                         {"mode": "intensity", "config": {"n_frames": 8}}]:
            with self.subTest(document=document), self.assertRaises(CameraError):
                self.load(document)

    def test_deviation_accepts_the_form_upper_bound(self):
        restored = self.load({
            "mode": "lockin",
            "config": {"expected_frequency_deviation": 100.0}})
        self.assertEqual(restored.expected_frequency_deviation, 100.0)


@unittest.skipIf(tifffile is None, "TIFF export extra not installed")
class TiffTests(unittest.TestCase):
    def packet(self):
        iq = (np.arange(2 * 4 * 4 * 5) % 10).astype(np.float64).reshape(2, 4, 4, 5)
        return LockInPacket(mode="lockin", config=LockInConfig(burst_frames=4, crop_pixels=0),
                            session_revision=1, burst_id=2, shape=(4, 4, 5), iq=iq,
                            host_time_s=1.0, raw_planes=8,
                            readback={"frame_rate_fps": 1000.0, "led_settings": {"mode": "Off"}})

    def map(self, packet):
        return LockInOffsetMap(map_id="map", offset_i=np.full((4, 5), 5.125),
                               offset_q=np.full((4, 5), 7.25), created_at_s=1,
                               attempted_captures=10, successful_captures=10,
                               selected_frame_policy="last_retained_frame_per_capture",
                               camera_identity="camera", applied_config=asdict(packet.config),
                               readback=packet.readback, raw_shape=(4, 5), crop_pixels=0)

    def metadata(self, packet, active):
        return {"mode": "lockin", "camera_identity": "camera",
                "applied_config": asdict(packet.config), "readback": packet.readback,
                "correction": {"effective": active}}

    def test_raw_tiff_keeps_all_pages_order_and_numeric_values(self):
        packet = self.packet()
        before = packet.iq.copy()
        with tempfile.TemporaryDirectory() as folder:
            meta = write_tiff_burst(Path(folder) / "raw.tif", packet, self.metadata(packet, False))
            data = json.loads(meta.read_text())
            for ch, index in (("I", 0), ("Q", 1)):
                path = Path(folder) / f"raw_{ch}.tif"
                with tifffile.TiffFile(path) as tif:
                    self.assertEqual(len(tif.pages), 4)
                    array = tif.asarray()
                self.assertEqual(array.shape, (4, 4, 5))
                self.assertEqual(array.dtype, np.float32)
                np.testing.assert_array_equal(array, packet.iq[index])
            self.assertFalse(data["temporal_offset_removed_on_save"])
            self.assertEqual(data["camera"]["ref_freq"], 10000)
            self.assertEqual(data["frame_duration_s"], 0.001)
            self.assertEqual(set(data["files"]), {"i_raw", "q_raw"})
        np.testing.assert_array_equal(packet.iq, before)

    def test_corrected_export_preserves_signed_frames_raw_stacks_and_maps(self):
        packet = self.packet()
        offset = self.map(packet)
        before = packet.iq.copy()
        with tempfile.TemporaryDirectory() as folder:
            meta = write_tiff_burst(Path(folder) / "corrected.tiff", packet,
                                   self.metadata(packet, True), offset)
            data = json.loads(meta.read_text())
            for ch, index, baseline in (("I", 0, offset.offset_i), ("Q", 1, offset.offset_q)):
                result = tifffile.imread(Path(folder) / f"corrected_{ch}.tif")
                np.testing.assert_array_equal(result, (packet.iq[index] - baseline).astype(np.float32))
                self.assertLess(result.min(), 0)
                np.testing.assert_array_equal(tifffile.imread(Path(folder) / f"corrected_{ch}_raw.tif"), packet.iq[index])
                stored_map = tifffile.imread(Path(folder) / f"corrected_offset_{ch}_map.tif")
                self.assertEqual(stored_map.dtype, np.float64)
                np.testing.assert_array_equal(stored_map, baseline)
            self.assertEqual(len(data["files"]), 6)
        np.testing.assert_array_equal(packet.iq, before)

    def test_stale_map_is_refused(self):
        from dataclasses import replace
        packet = self.packet()
        stale = replace(self.map(packet), applied_config=asdict(replace(packet.config, sensitivity=0.25)))
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(CameraError):
            write_tiff_burst(Path(folder) / "stale.tif", packet, self.metadata(packet, True), stale)

    def test_writer_failure_leaves_no_partial_export(self):
        packet = self.packet()
        with tempfile.TemporaryDirectory() as folder:
            with patch("tifffile.TiffWriter.write", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    write_tiff_burst(Path(folder) / "failed.tif", packet, self.metadata(packet, False))
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_existing_companion_is_protected(self):
        packet = self.packet()
        with tempfile.TemporaryDirectory() as folder:
            existing = Path(folder) / "saved_I.tif"
            existing.write_bytes(b"original")
            with self.assertRaises(CameraError):
                write_tiff_burst(Path(folder) / "saved.tif", packet, self.metadata(packet, False))
            self.assertEqual(existing.read_bytes(), b"original")

    def test_missing_optional_dependency_has_actionable_error(self):
        packet = self.packet()
        with patch.dict("sys.modules", {"tifffile": None}), self.assertRaisesRegex(CameraError, "tifffile"):
            write_tiff_burst("unused.tif", packet, self.metadata(packet, False))

    def test_late_companion_is_preserved_and_rollback_removes_only_own_files(self):
        packet = self.packet()
        marker = b"competitor file created after preflight"
        original_publish = files_module._publish_exclusive
        for target in ("raced_I.tif", "raced_Q.tif", "raced_metadata.json"):
            with self.subTest(target=target), tempfile.TemporaryDirectory() as folder:
                folder = Path(folder)
                race_path = folder / target

                def racing_publish(source, destination):
                    if destination.name == target:
                        race_path.write_bytes(marker)
                    return original_publish(source, destination)

                with patch.object(
                        files_module, "_publish_exclusive",
                        side_effect=racing_publish):
                    with self.assertRaisesRegex(CameraError, "already exists"):
                        write_tiff_burst(
                            folder / "raced.tif", packet,
                            self.metadata(packet, False))
                self.assertEqual(race_path.read_bytes(), marker)
                self.assertEqual(
                    {path.name for path in folder.iterdir()}, {target},
                    "failed export must roll back its own files and keep the competitor's")


if __name__ == "__main__":
    unittest.main()
