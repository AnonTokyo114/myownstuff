"""Heliotis C4 lock-in backend, stage 3 milestone 1.

Runs against ``FakeHarvester`` — no SDK, no camera. The lock-in profile has not
been validated on camera hardware yet; these tests pin the software contract
(config, node sequence, full I/Q stacks, explicit discard/crop, session
lifecycle and the diagnostic path) before the first hardware check.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from core.heliotis import (  # noqa: E402
    CameraError,
    CameraSession,
    IntensityConfig,
    LockInConfig,
    LockInOffsetMap,
    LockInPacket,
    SimulatedSession,
)
from core.heliotis.fake import FakeHarvester  # noqa: E402
from core.heliotis.lockin import (  # noqa: E402
    LockInStrategy,
    OffsetAccumulator,
    apply_offset_correction,
    corrected_channel_frame,
    derive_amplitude_phase,
    leading_frames_for_firmware,
    offset_map_differences,
    prepare_iq,
    select_lockin_frame,
    select_offset_frame_pair,
)
from core.heliotis.models import CameraStateError  # noqa: E402
from core.heliotis.session import CTI_ENV_VAR, SessionState  # noqa: E402


def _load_check_tool():
    path = ROOT / "tools" / "heliotis_check.py"
    spec = importlib.util.spec_from_file_location("heliotis_check_lockin",
                                                  path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LockInConfigTests(unittest.TestCase):
    def test_defaults_match_the_legacy_lock_in_driver(self):
        config = LockInConfig()
        self.assertEqual(config.ref_frequency_hz, 10_000)
        self.assertAlmostEqual(config.sensitivity, 0.5)
        self.assertEqual(config.time_constant_periods, 10)
        self.assertEqual(config.coupling, "DC")
        self.assertEqual(config.burst_frames, 20)
        self.assertEqual(config.reference_source_type, "Internal")
        self.assertEqual(config.measurement_initiation_mode, "Internal")
        self.assertEqual(config.crop_pixels, 5)
        self.assertIn("Internal", config.describe())

    def test_is_frozen(self):
        config = LockInConfig()
        with self.assertRaises(Exception):
            config.sensitivity = 0.1

    def test_ranges_and_choices_are_validated(self):
        for kwargs in (
            {"ref_frequency_hz": 304},
            {"ref_frequency_hz": 135_001},
            {"sensitivity": -0.01},
            {"sensitivity": 1.01},
            {"sensitivity": float("nan")},
            {"time_constant_periods": 0},
            {"time_constant_periods": 201},
            {"burst_frames": 3},
            {"burst_frames": 901},
            {"coupling": "XX"},
            {"reference_source_type": "Other"},
            {"reference_frequency_scaler": "x2"},
            {"measurement_initiation_mode": "Other"},
            {"crop_pixels": -1},
            {"expected_frequency_deviation": -1},
            {"ref_frequency_hz": True},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(CameraError):
                    LockInConfig(**kwargs)

    def test_a_pin_is_required_for_an_external_reference(self):
        with self.assertRaises(CameraError) as ctx:
            LockInConfig(reference_source_type="External")
        self.assertIn("FI2", str(ctx.exception))

        config = LockInConfig(
            reference_source_type="External",
            reference_source_signal="FI2",
            reference_frequency_scaler="DivideBy4",
            expected_frequency_deviation=2.5)
        self.assertEqual(config.reference_source_signal, "FI2")
        self.assertEqual(config.reference_frequency_scaler, "DivideBy4")

    def test_a_pin_is_required_for_an_external_recording_trigger(self):
        with self.assertRaises(CameraError) as ctx:
            LockInConfig(measurement_initiation_mode="External")
        message = str(ctx.exception)
        self.assertIn("FI2", message)
        self.assertIn("1 kHz", message)

        config = LockInConfig(
            measurement_initiation_mode="External",
            measurement_trigger_source="FI3",
            reference_source_type="Internal")
        self.assertEqual(config.measurement_trigger_source, "FI3")
        self.assertEqual(config.reference_source_type, "Internal")


class IqPreparationTests(unittest.TestCase):
    def test_firmware_rule(self):
        cases = {
            None: 0, "": 0, "1.9.2": 2, "1.9.1": 2, "1.9": 2,
            # 1.9.2.1 is NEWER than 1.9.2: the full version is compared.
            "1.9.2.1": 0, "1.9.2.0": 2, "1.9.3": 0, "2.0.0": 0,
            "v1.9.2": 2, "abc": 0,
        }
        for version, expected in cases.items():
            with self.subTest(version=version):
                self.assertEqual(leading_frames_for_firmware(version), expected)

    def test_prepare_iq_discards_leading_frames_then_crops_rows(self):
        blocks = np.arange(2 * 6 * 8 * 5, dtype=np.int32).reshape(2, 6, 8, 5)
        iq = prepare_iq(blocks, leading_frames=2, crop_pixels=2)
        self.assertEqual(iq.shape, (2, 4, 4, 5))
        self.assertEqual(iq.dtype, np.float64)
        # every remaining frame is kept (4 = 6 - 2), not only the last one
        np.testing.assert_array_equal(iq[0], blocks[0, 2:, 2:-2, :])
        np.testing.assert_array_equal(iq[1], blocks[1, 2:, 2:-2, :])
        self.assertFalse(np.shares_memory(iq, blocks),
                         "IQ stack must own its data")

    def test_zero_crop_keeps_rows(self):
        blocks = np.zeros((2, 4, 8, 3), dtype=np.int32)
        iq = prepare_iq(blocks, leading_frames=0, crop_pixels=0)
        self.assertEqual(iq.shape, (2, 4, 8, 3))

    def test_bad_inputs_are_refused(self):
        with self.assertRaises(CameraError):
            prepare_iq(np.zeros((3, 4, 2, 2)), leading_frames=0)
        with self.assertRaises(CameraError):
            prepare_iq(np.zeros((2, 4, 8, 3)), leading_frames=4)
        with self.assertRaises(CameraError):
            prepare_iq(np.zeros((2, 4, 8, 3)), crop_pixels=4)
        with self.assertRaises(CameraError):
            prepare_iq(np.zeros((2, 4, 8, 3)), leading_frames=-1)
        with self.assertRaises(CameraError):
            prepare_iq(np.zeros((2, 4, 8, 3)), leading_frames=True)


class LockInStrategyTests(unittest.TestCase):
    def setUp(self):
        self.harvester = FakeHarvester(height=16, width=20)
        self.harvester.add_file("<test>")
        self.harvester.update()
        self.camera = self.harvester.create(0)
        self.node = self.camera.remote_device.node_map
        self.strategy = LockInStrategy(self.node)

    def test_initial_setup_writes_the_legacy_lock_in_sequence(self):
        self.strategy.initial_setup()
        self.assertEqual(self.node.TransferQueueMaxBlockCount.value, 2)
        self.assertEqual(self.node.DeviceOperationMode.value, "LockInCam")
        self.assertEqual(self.node.Scan3dExtractionMethod.value, "rawIQ")
        self.assertEqual(self.node.TriggerSource.value, "Software")
        self.assertEqual(self.node.ComponentSelector.value, "Phase")
        self.assertIs(self.node.ComponentEnable.value, False)
        self.assertEqual(self.node.LowLevelMode.value, "Off")
        self.assertEqual(self.node.CSR0Selector.value, 100)
        self.assertEqual(self.node.CSR0Value.value, 1)
        # idempotent
        self.node.LockInTargetReferenceFrequency.value = 123
        self.strategy.initial_setup()
        self.assertEqual(self.node.LockInTargetReferenceFrequency.value, 123)

    def test_configure_separates_reference_and_recording_trigger(self):
        config = LockInConfig(
            ref_frequency_hz=5000, sensitivity=0.25,
            time_constant_periods=12, coupling="AC", burst_frames=7,
            reference_source_type="External",
            reference_source_signal="FI2",
            reference_frequency_scaler="DivideBy4",
            expected_frequency_deviation=2.5,
            measurement_initiation_mode="External",
            measurement_trigger_source="FI3")
        readback = self.strategy.configure(config)
        self.assertEqual(self.node.LockInTargetReferenceFrequency.value, 5000)
        self.assertAlmostEqual(self.node.LockInSensitivity.value, 0.25)
        self.assertEqual(
            self.node.LockInTargetTimeConstantNPeriods.value, 12)
        self.assertEqual(self.node.LockInCoupling.value, "AC")
        self.assertEqual(self.node.AcquisitionBurstFrameCount.value, 7)
        self.assertEqual(self.node.LockInReferenceSourceType.value, "External")
        self.assertEqual(self.node.LockInReferenceSourceSignal.value, "FI2")
        self.assertEqual(self.node.LockInReferenceFrequencyScaler.value,
                         "DivideBy4")
        self.assertAlmostEqual(
            self.node.LockInExpectedFrequencyDeviation.value, 2.5)
        self.assertEqual(self.node.TriggerSelector.value, "RecordingStart")
        self.assertEqual(self.node.TriggerMode.value, "On")
        self.assertEqual(self.node.TriggerSource.value, "FI3")
        self.assertEqual(readback["configured_burst_frames"], 7)
        self.assertIn("leading_frames_discarded", readback)

    def test_internal_reference_leaves_the_trigger_off(self):
        self.strategy.configure(LockInConfig(burst_frames=6))
        self.assertEqual(self.node.LockInReferenceSourceType.value, "Internal")
        self.assertEqual(self.node.TriggerSelector.value, "RecordingStart")
        self.assertEqual(self.node.TriggerMode.value, "Off")

    def test_firmware_selects_the_leading_frame_discard(self):
        self.node.DeviceFirmwareVersion.value = "1.9.2"
        readback = self.strategy.configure(LockInConfig(burst_frames=6))
        self.assertEqual(readback["firmware_version"], "1.9.2")
        self.assertEqual(readback["leading_frames_discarded"], 2)
        self.node.DeviceFirmwareVersion.value = "2.0.0"
        readback = self.strategy.configure(LockInConfig(burst_frames=6))
        self.assertEqual(readback["leading_frames_discarded"], 0)
        self.node.DeviceFirmwareVersion.value = "1.9.2.1"
        readback = self.strategy.configure(LockInConfig(burst_frames=6))
        self.assertEqual(readback["leading_frames_discarded"], 0)

    def test_readbacks_are_recorded_when_the_camera_reports_them(self):
        self.node.LockInActualReferenceFrequency.value = 4999.5
        self.node.FrameRate.value = 123.5
        readback = self.strategy.configure(LockInConfig())
        self.assertAlmostEqual(readback["actual_ref_frequency_hz"], 4999.5)
        self.assertAlmostEqual(readback["frame_rate_fps"], 123.5)


class LockInSessionTests(unittest.TestCase):
    def setUp(self):
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def _session(self, height=16, width=20):
        session = CameraSession(
            lambda: FakeHarvester(height=height, width=width),
            connect_retries=1)
        self.addCleanup(session.close)
        return session

    @staticmethod
    def _config(**kwargs):
        kwargs.setdefault("burst_frames", 6)
        kwargs.setdefault("crop_pixels", 2)
        return LockInConfig(**kwargs)

    def test_connect_selects_the_lock_in_profile(self):
        session = self._session()
        session.connect(self._config())
        self.assertEqual(session.state, SessionState.IDLE)
        self.assertEqual(session.mode, "lockin")
        self.assertIsInstance(session.config, LockInConfig)
        status = session.status()
        self.assertEqual(status["mode"], "lockin")
        self.assertEqual(status["config"]["mode"], "lockin")
        self.assertEqual(status["config"]["burst_frames"], 6)
        self.assertEqual(status["config"]["crop_pixels"], 2)
        self.assertNotIn("exposure_us", status["config"])

    def test_connect_writes_lock_in_nodes(self):
        session = self._session()
        session.connect(self._config(ref_frequency_hz=9000,
                                     sensitivity=0.4,
                                     time_constant_periods=14,
                                     coupling="AC"))
        node = session._camera.remote_device.node_map
        self.assertEqual(node.DeviceOperationMode.value, "LockInCam")
        self.assertEqual(node.Scan3dExtractionMethod.value, "rawIQ")
        self.assertEqual(node.LockInTargetReferenceFrequency.value, 9000)
        self.assertAlmostEqual(node.LockInSensitivity.value, 0.4)
        self.assertEqual(node.LockInTargetTimeConstantNPeriods.value, 14)
        self.assertEqual(node.LockInCoupling.value, "AC")
        self.assertEqual(node.AcquisitionBurstFrameCount.value, 6)
        self.assertEqual(node.LockInReferenceSourceType.value, "Internal")
        self.assertEqual(node.TriggerSelector.value, "RecordingStart")
        self.assertEqual(node.TriggerMode.value, "Off")

    def test_acquire_returns_complete_iq_stacks(self):
        session = self._session()
        session.connect(self._config())
        packet = session.acquire_once()
        self.assertIsInstance(packet, LockInPacket)
        self.assertEqual(packet.mode, "lockin")
        self.assertEqual(packet.iq.shape, (2, 6, 12, 20))
        self.assertEqual(packet.shape, (6, 12, 20))
        self.assertEqual(packet.iq.dtype, np.float64)
        self.assertEqual(packet.i_stack.shape, (6, 12, 20))
        self.assertEqual(packet.q_stack.shape, (6, 12, 20))
        np.testing.assert_array_equal(packet.i_stack, packet.iq[0])
        np.testing.assert_array_equal(packet.q_stack, packet.iq[1])
        self.assertFalse(np.array_equal(packet.i_stack, packet.q_stack),
                         "block 0 and block 1 must not be mixed")
        self.assertEqual(packet.raw_planes, 12)
        self.assertEqual(packet.leading_frames_discarded, 0)
        self.assertEqual(packet.burst_id, 1)
        self.assertEqual(packet.readback["configured_burst_frames"], 6)
        self.assertTrue(any("hardware validation pending" in note
                            for note in packet.notes))
        self.assertEqual(session.state, SessionState.IDLE)

    def test_acquire_does_start_trigger_and_stop_per_burst(self):
        session = self._session()
        session.connect(self._config())
        camera = session._camera
        node = camera.remote_device.node_map
        self.assertEqual((camera.start_count, camera.stop_count), (0, 0))
        session.acquire_once()
        session.acquire_once()
        self.assertEqual(camera.start_count, 2)
        self.assertEqual(camera.stop_count, 2)
        self.assertEqual(node.TriggerSoftware.execute_count, 2)
        self.assertEqual(node.TriggerSelector.value, "FrameStart")

    def test_firmware_discard_is_applied_and_readback_recorded(self):
        session = self._session()
        config = self._config(burst_frames=8)
        session.connect(config)
        camera = session._camera
        camera.node_map.DeviceFirmwareVersion.value = "1.9.2"
        session.configure(config)
        packet = session.acquire_once()
        self.assertEqual(packet.leading_frames_discarded, 2)
        self.assertEqual(packet.shape, (6, 12, 20))
        self.assertEqual(packet.raw_planes, 16)
        self.assertEqual(packet.readback["firmware_version"], "1.9.2")
        self.assertEqual(packet.readback["leading_frames_discarded"], 2)

        camera.node_map.DeviceFirmwareVersion.value = "1.9.3"
        session.configure(config)
        packet = session.acquire_once()
        self.assertEqual(packet.leading_frames_discarded, 0)
        self.assertEqual(packet.shape, (8, 12, 20))

    def test_payload_frame_mismatch_is_refused(self):
        session = self._session()
        session.connect(self._config())
        session.acquire_once()
        session._camera.override_frame_count = 3
        with self.assertRaises(CameraError) as ctx:
            session.acquire_once()
        message = str(ctx.exception)
        self.assertIn("components", message)
        self.assertEqual(session.state, SessionState.IDLE)
        self.assertTrue(session.last_error)

    def test_configure_bumps_revision_and_resets_burst(self):
        session = self._session()
        session.connect(self._config())
        session.acquire_once()
        revision = session.session_revision
        self.assertIsNone(session.configure(self._config(
            ref_frequency_hz=9000)))
        self.assertEqual(session.session_revision, revision + 1)
        packet = session.acquire_once()
        self.assertEqual(packet.burst_id, 1)
        self.assertEqual(packet.session_revision, revision + 1)

    def test_configuring_quiesces_the_queue(self):
        session = self._session()
        session.connect(self._config())
        camera = session._camera
        camera.stale_frames.append([])
        session.configure(self._config(sensitivity=0.4))
        self.assertEqual(camera.stale_frames, [])
        self.assertGreaterEqual(camera.drain_count, 1)

    def test_mode_change_requires_reconnect(self):
        session = self._session()
        session.connect(IntensityConfig())
        with self.assertRaises(CameraStateError) as ctx:
            session.configure(self._config())
        self.assertIn("reconnect", str(ctx.exception))
        self.assertIsInstance(session.config, IntensityConfig)
        session.close()

        session.connect(self._config())
        with self.assertRaises(CameraStateError) as ctx:
            session.configure(IntensityConfig())
        self.assertIn("reconnect", str(ctx.exception))
        self.assertIsInstance(session.config, LockInConfig)

    def test_plan_for_is_intensity_only(self):
        session = self._session()
        session.connect(self._config())
        with self.assertRaises(CameraError):
            session.plan_for(IntensityConfig())
        with self.assertRaises(CameraError):
            session.plan_for(self._config())

    def test_configure_failure_enters_error(self):
        session = self._session()
        session.connect(self._config())

        def fail(_config):
            raise RuntimeError("node write failed")

        session._strategy.configure = fail
        with self.assertRaises(RuntimeError):
            session.configure(self._config(sensitivity=0.4))
        self.assertEqual(session.state, SessionState.ERROR)
        self.assertIn("Lock-in configuration write failed",
                      session.last_error)
        self.assertIsInstance(session.config, LockInConfig)

    def test_stop_failure_is_reported_and_blocks_acquisition(self):
        session = self._session()
        session.connect(self._config())
        camera = session._camera
        camera.fail_stop = "stop failed after fetch"
        with self.assertRaises(CameraError) as ctx:
            session.acquire_once()
        message = str(ctx.exception)
        self.assertIn("stop failed after fetch", message)
        self.assertIn("stop", message.lower())
        self.assertEqual(session.state, SessionState.ERROR)
        self.assertIsNotNone(session.last_error)
        self.assertTrue(camera.is_acquiring(),
                        "the fake camera is still acquiring after the "
                        "failed stop")

        starts = camera.start_count
        with self.assertRaises(CameraStateError):
            session.acquire_once()
        self.assertEqual(camera.start_count, starts,
                         "must not start another burst while cleanup is "
                         "pending")

        camera.fail_stop = "still cannot stop"
        with self.assertRaises(RuntimeError):
            session.stop()
        self.assertEqual(session.state, SessionState.ERROR)
        self.assertIn("still cannot stop", session.last_error)
        with self.assertRaises(CameraStateError):
            session.acquire_once()

        session.stop()
        self.assertEqual(session.state, SessionState.IDLE)
        self.assertIsNone(session.last_error)
        packet = session.acquire_once()
        self.assertEqual(packet.burst_id, 1)

    def test_fetch_failure_with_stop_failure_is_reported_and_blocked(self):
        session = self._session()
        session.connect(self._config())
        camera = session._camera
        camera.fail_next_fetch = "simulated read timeout"
        camera.fail_stop = "stop failed after fetch error"
        with self.assertRaises(CameraError) as ctx:
            session.acquire_once()
        message = str(ctx.exception)
        self.assertIn("simulated read timeout", message)
        self.assertIn("stop failed after fetch error", message)
        self.assertEqual(session.state, SessionState.ERROR)
        with self.assertRaises(CameraStateError):
            session.acquire_once()

    def test_four_component_firmware_keeps_every_frame(self):
        session = self._session()
        config = self._config(burst_frames=6)
        session.connect(config)
        session._camera.node_map.DeviceFirmwareVersion.value = "1.9.2.1"
        session.configure(config)
        packet = session.acquire_once()
        self.assertEqual(packet.leading_frames_discarded, 0)
        self.assertEqual(packet.shape[0], 6)

    def test_close_and_reconnect_cycles(self):
        session = self._session()
        for cycle in range(3):
            with self.subTest(cycle=cycle):
                session.connect(self._config())
                packet = session.acquire_once()
                self.assertEqual(packet.burst_id, 1)
                camera = session._camera
                session.close()
                self.assertEqual(session.state, SessionState.DISCONNECTED)
                self.assertTrue(camera.destroyed)

    def test_simulated_session_supports_lock_in(self):
        with SimulatedSession(height=16, width=20) as session:
            session.connect(self._config())
            packet = session.acquire_once()
            self.assertEqual(packet.mode, "lockin")
            self.assertEqual(packet.iq.shape, (2, 6, 12, 20))
            status = session.status()
            self.assertEqual(status["mode"], "lockin")
            self.assertTrue(status["simulated"])

    def test_status_config_is_a_snapshot(self):
        session = self._session()
        session.connect(self._config(ref_frequency_hz=9000))
        status = session.status()
        status["config"]["ref_frequency_hz"] = -1
        self.assertEqual(session.config.ref_frequency_hz, 9000)


class StartCleanupTests(unittest.TestCase):
    """camera.start() failures must still stop the stream; if stop fails, block."""

    def setUp(self):
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def _session(self):
        session = CameraSession(
            lambda: FakeHarvester(height=16, width=20),
            connect_retries=1)
        self.addCleanup(session.close)
        return session

    def test_lockin_start_failure_still_stops_the_stream(self):
        session = self._session()
        session.connect(LockInConfig(burst_frames=6, crop_pixels=2))
        camera = session._camera
        camera.fail_start = "AcquisitionStart command failed"
        with self.assertRaises(RuntimeError) as ctx:
            session.acquire_once()
        self.assertIn("AcquisitionStart command failed", str(ctx.exception))
        self.assertEqual(camera.stop_count, 1,
                         "stop must run even when start() raises")
        self.assertFalse(camera.is_acquiring(),
                         "the stream must be stopped after the failed start")
        self.assertEqual(session.state, SessionState.IDLE)
        self.assertTrue(session.last_error)
        packet = session.acquire_once()
        self.assertEqual(packet.burst_id, 1)

    def test_lockin_start_and_stop_failure_blocks_acquisition(self):
        session = self._session()
        session.connect(LockInConfig(burst_frames=6, crop_pixels=2))
        camera = session._camera
        camera.fail_start = "AcquisitionStart command failed"
        camera.fail_stop = "stop failed during cleanup"
        with self.assertRaises(CameraError) as ctx:
            session.acquire_once()
        message = str(ctx.exception)
        self.assertIn("AcquisitionStart command failed", message)
        self.assertIn("stop failed during cleanup", message)
        self.assertEqual(camera.stop_count, 1)
        self.assertTrue(camera.is_acquiring())
        self.assertEqual(session.state, SessionState.ERROR)
        with self.assertRaises(CameraStateError):
            session.acquire_once()
        session.stop()
        self.assertEqual(session.state, SessionState.IDLE)
        self.assertIsNone(session.last_error)
        packet = session.acquire_once()
        self.assertEqual(packet.burst_id, 1)

    def test_intensity_start_failure_still_stops_and_blocks_on_stop_failure(self):
        session = self._session()
        session.connect(IntensityConfig())
        camera = session._camera
        camera.fail_start = "AcquisitionStart command failed"
        with self.assertRaises(RuntimeError):
            session.acquire_once()
        self.assertEqual(camera.stop_count, 1)
        self.assertFalse(camera.is_acquiring())
        self.assertEqual(session.state, SessionState.IDLE)

        camera.fail_start = "AcquisitionStart command failed"
        camera.fail_stop = "stop failed during cleanup"
        with self.assertRaises(CameraError) as ctx:
            session.acquire_once()
        message = str(ctx.exception)
        self.assertIn("AcquisitionStart command failed", message)
        self.assertIn("stop failed during cleanup", message)
        self.assertEqual(session.state, SessionState.ERROR)
        with self.assertRaises(CameraStateError):
            session.acquire_once()
        session.stop()
        self.assertEqual(session.state, SessionState.IDLE)
        packet = session.acquire_once()
        self.assertEqual(packet.mode, "intensity")


class LockInPacketTests(unittest.TestCase):
    def _packet(self, iq=None):
        if iq is None:
            iq = np.zeros((2, 4, 8, 5), dtype=np.float64)
        return LockInPacket(
            mode="lockin", config=LockInConfig(burst_frames=6),
            session_revision=1, burst_id=1,
            shape=tuple(iq.shape[1:]), iq=iq, host_time_s=1.0)

    def test_accepts_a_consistent_packet_and_reports_the_stacks(self):
        packet = self._packet()
        self.assertEqual(packet.i_stack.shape, (4, 8, 5))
        self.assertEqual(packet.n_frames, 4)
        self.assertIn("lockin burst 1", packet.summary())

    def test_rejects_wrong_dtype_geometry_and_non_finite_values(self):
        with self.assertRaises(CameraError):
            self._packet(np.zeros((2, 4, 8, 5), dtype=np.float32))
        with self.assertRaises(CameraError):
            self._packet(np.zeros((3, 4, 8, 5), dtype=np.float64))
        bad = np.zeros((2, 4, 8, 5), dtype=np.float64)
        bad[0, 0, 0, 0] = np.nan
        with self.assertRaises(CameraError):
            self._packet(bad)

    def test_superseded_by(self):
        older = self._packet()
        newer = LockInPacket(
            mode="lockin", config=older.config, session_revision=1,
            burst_id=2, shape=older.shape, iq=older.iq, host_time_s=2.0)
        self.assertTrue(older.superseded_by(newer))
        self.assertFalse(newer.superseded_by(older))


class LockInDiagnosticToolTests(unittest.TestCase):
    def test_lockin_path_reports_settings_and_supports_reconnect_cycles(self):
        CHECK = _load_check_tool()

        class _SimSession(SimulatedSession):
            def __init__(self, connect_retries=1):
                super().__init__(height=16, width=20)

            @property
            def _camera(self):
                return self.camera

        from unittest.mock import patch
        with patch("core.heliotis.CameraSession", _SimSession):
            info = CHECK.minimal_lockin_acquisition("192.168.2.78", cycles=2)
        self.assertTrue(info["ok"], info.get("error"))
        self.assertEqual(info["cycles_completed"], 2)
        self.assertEqual(info["config"]["burst_frames"], 20)
        packet = info["packet"]
        self.assertEqual(packet["mode"], "lockin")
        self.assertEqual(packet["iq_shape"], [2, 20, 6, 20])
        self.assertEqual(packet["raw_planes"], 40)
        self.assertEqual(packet["logical_frames"], 20)
        self.assertIn("Height", info["nodes"])
        self.assertEqual(info["nodes"]["DeviceOperationMode"], "LockInCam")

    def test_cleanup_failure_fails_the_diagnostic(self):
        CHECK = _load_check_tool()

        class _LeakySession(SimulatedSession):
            def __init__(self, connect_retries=1):
                super().__init__(height=16, width=20)

            @property
            def _camera(self):
                return self.camera

            def close(self):
                # CameraSession.close() records stop/destroy/reset failures
                # in last_error instead of raising.
                self._session._last_error = (
                    "destroy() failed: simulated handle leak")

        from unittest.mock import patch
        with patch("core.heliotis.CameraSession", _LeakySession):
            info = CHECK.minimal_lockin_acquisition("192.168.2.78", cycles=2)
        self.assertFalse(info["ok"])
        self.assertEqual(info["cycles_completed"], 0)
        self.assertIn("destroy() failed", info["error"])
        self.assertEqual(info["cleanup_error"],
                         "destroy() failed: simulated handle leak")

    def test_lockin_failure_is_a_blocker_when_requested(self):
        CHECK = _load_check_tool()
        report = {
            "python": {"bitness": 64},
            "packages": {"harvesters": {"version": "1.3"}},
            "producer": {"exists": True, "loadable": True},
            "discovery": {"error": None, "devices": [{"index": 0}],
                          "matching_index": 0},
            "lockin": {"ok": False},
        }
        problems = CHECK.warnings_summary(report)
        self.assertIn("the minimal lock-in acquisition failed", problems)


class OffsetCorrectionTests(unittest.TestCase):
    """The legacy offset estimator and its hardened integration."""

    def setUp(self):
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def _session(self, height=8, width=10):
        session = CameraSession(
            lambda: FakeHarvester(height=height, width=width),
            connect_retries=1)
        self.addCleanup(session.close)
        return session

    def _connect(self, session):
        config = LockInConfig(burst_frames=4, crop_pixels=0)
        session.connect(config)
        return config

    def _fake_burst(self, session, i_last, q_last, rows=8, cols=10,
                    frames=4):
        from core.heliotis.lockin import LockInBurst
        iq = np.zeros((2, frames, rows, cols), dtype=np.float64)
        iq[0, :-1] = 999.0
        iq[1, :-1] = -777.0
        iq[0, -1] = i_last
        iq[1, -1] = q_last
        session._strategy.acquire_burst = (
            lambda camera, config, timeout: LockInBurst(
                iq=iq.copy(), raw_planes=2 * frames,
                leading_frames_discarded=0,
                readback=dict(session._strategy.readback)))
        return iq

    def _acquire_map(self, session, i_last=5.0, q_last=7.0,
                     attempted=1):
        self._fake_burst(session, i_last, q_last)
        session.begin_offset_acquisition(10)
        sample = session.acquire_offset_sample()
        accumulator = OffsetAccumulator()
        accumulator.add_sample(sample.i_frame, sample.q_frame)
        sums_i, sums_q, success, _ = accumulator.totals()
        return session.finish_offset_acquisition(
            sums_i, sums_q, success, attempted)

    def test_legacy_estimator_uses_last_frame_of_each_capture(self):
        iq = np.zeros((2, 4, 2, 3), dtype=np.float64)
        iq[0, :-1] = 999.0
        iq[1, :-1] = -777.0
        iq[0, -1] = 5.0
        iq[1, -1] = 7.0
        i_frame, q_frame = select_offset_frame_pair(iq)
        np.testing.assert_array_equal(i_frame, np.full((2, 3), 5.0))
        np.testing.assert_array_equal(q_frame, np.full((2, 3), 7.0))
        self.assertFalse(np.shares_memory(i_frame, iq))

        accumulator = OffsetAccumulator()
        accumulator.add_sample(i_frame, q_frame)
        accumulator.add_sample(np.full((2, 3), 15.0),
                              np.full((2, 3), 17.0))
        sums_i, sums_q, success, attempted = accumulator.totals()
        np.testing.assert_allclose(sums_i / success, np.full((2, 3), 10.0))
        np.testing.assert_allclose(sums_q / success, np.full((2, 3), 12.0))
        self.assertEqual((success, attempted), (2, 2))
        # The all-frame mean would be ~500, not 10.
        self.assertLess(float((sums_i / success).max()), 100.0)

    def test_session_offset_sample_returns_last_retained_frames(self):
        session = self._session()
        self._connect(session)
        iq = self._fake_burst(session, 5.0, 7.0)
        session.begin_offset_acquisition(10)
        sample = session.acquire_offset_sample()
        np.testing.assert_array_equal(sample.i_frame, np.full((8, 10), 5.0))
        np.testing.assert_array_equal(sample.q_frame, np.full((8, 10), 7.0))
        accumulator = OffsetAccumulator()
        accumulator.add_sample(sample.i_frame, sample.q_frame)
        sums_i, sums_q, success, attempted = accumulator.totals()
        offset_map = session.finish_offset_acquisition(
            sums_i, sums_q, success, attempted)
        self.assertEqual(offset_map.shape, (8, 10))
        np.testing.assert_allclose(offset_map.offset_i, 5.0)
        np.testing.assert_allclose(offset_map.offset_q, 7.0)
        self.assertEqual(offset_map.selected_frame_policy,
                         "last_retained_frame_per_capture")
        self.assertEqual(
            session._camera.node_map.SignalGeneratorModulationMode.value,
            "On")
        self.assertEqual(session.state, SessionState.IDLE)

    def test_partial_success_and_zero_success(self):
        session = self._session()
        self._connect(session)
        first = self._acquire_map(session, 5.0, 7.0)
        self.assertIsNotNone(first)
        # zero successes: restore modulation, keep the previous map unchanged
        session.begin_offset_acquisition(10)
        failed = session.finish_offset_acquisition(None, None, 0, 3)
        self.assertIsNone(failed)
        self.assertIs(session._offset_map, first)
        self.assertIn("0 of 3", session.last_error)
        self.assertEqual(
            session._camera.node_map.SignalGeneratorModulationMode.value, "On")
        # partial success: map divides by the successful count, records counts
        session.begin_offset_acquisition(10)
        sample = session.acquire_offset_sample()
        partial = session.finish_offset_acquisition(
            sample.i_frame * 2, sample.q_frame * 2, 2, 10)
        self.assertTrue(partial.partial)
        self.assertEqual(partial.successful_captures, 2)
        self.assertEqual(partial.attempted_captures, 10)
        np.testing.assert_allclose(partial.offset_i, sample.i_frame)

    def test_reacquire_uses_uncorrected_samples_even_when_enabled(self):
        session = self._session()
        self._connect(session)
        first = self._acquire_map(session, 5.0, 7.0)
        session.set_offset_correction_enabled(True)
        self.assertTrue(session._offset_enabled)
        # New raw burst has last frame 21/23; a corrected reacquire would
        # only see 16/16 residuals. The new map must be the raw baseline.
        self._fake_burst(session, 21.0, 23.0)
        session.begin_offset_acquisition(10)
        sample = session.acquire_offset_sample()
        np.testing.assert_allclose(sample.i_frame, 21.0)
        np.testing.assert_allclose(sample.q_frame, 23.0)
        accumulator = OffsetAccumulator()
        accumulator.add_sample(sample.i_frame, sample.q_frame)
        sums_i, sums_q, success, attempted = accumulator.totals()
        second = session.finish_offset_acquisition(
            sums_i, sums_q, success, attempted)
        self.assertIsNot(second, first)
        np.testing.assert_allclose(second.offset_i, 21.0)
        np.testing.assert_allclose(second.offset_q, 23.0)

    def test_applied_change_makes_map_stale_and_blocks_enable(self):
        session = self._session()
        self._connect(session)
        offset_map = self._acquire_map(session, 5.0, 7.0)
        session.set_offset_correction_enabled(True)
        self.assertTrue(session.status()["offset"]["effective"])
        session.configure(LockInConfig(burst_frames=4, crop_pixels=0,
                                       sensitivity=0.4))
        status = session.status()["offset"]
        self.assertFalse(status["compatible"])
        self.assertFalse(status["enabled"])
        self.assertFalse(status["effective"])
        self.assertIn("sensitivity", status["differences"])
        self.assertIs(session._offset_map, offset_map)
        with self.assertRaises(CameraStateError):
            session.set_offset_correction_enabled(True)

    def test_geometry_and_firmware_led_mismatches_are_detected(self):
        session = self._session()
        config = self._connect(session)
        offset_map = self._acquire_map(session, 5.0, 7.0)
        readback = dict(session._strategy.readback)
        differences = offset_map_differences(
            offset_map, config,
            camera_identity=session._camera_identity,
            raw_shape=session._raw_shape,
            cropped_shape=(9, 10), readback=readback)
        self.assertIn("cropped_shape", differences)
        changed = dict(readback)
        changed["led_settings"] = dict(readback.get("led_settings") or {})
        changed["led_settings"]["amplitude"] = 60.0
        differences = offset_map_differences(
            offset_map, config,
            camera_identity=session._camera_identity,
            raw_shape=session._raw_shape,
            cropped_shape=offset_map.shape, readback=changed)
        self.assertIn("led_amplitude", differences)

    def test_restore_failure_enters_error_and_blocks_acquisition(self):
        session = self._session()
        self._connect(session)
        session.begin_offset_acquisition(10)
        original = session._strategy.set_modulation_mode

        def failing(mode):
            if mode == "On":
                raise RuntimeError("restore node write failed")
            return original(mode)

        session._strategy.set_modulation_mode = failing
        with self.assertRaises(CameraError) as ctx:
            session.finish_offset_acquisition(None, None, 0, 0)
        self.assertIn("restore", str(ctx.exception).lower())
        self.assertEqual(session.state, SessionState.ERROR)
        with self.assertRaises(CameraStateError):
            session.acquire_once()
        # Retrying the restore recovers to IDLE; no map was installed.
        session._strategy.set_modulation_mode = original
        session.abort_offset_acquisition()
        self.assertEqual(session.state, SessionState.IDLE)
        self.assertIsNone(session._offset_map)

    def test_abort_and_close_restore_modulation(self):
        session = self._session()
        self._connect(session)
        session.begin_offset_acquisition(10)
        node = session._camera.node_map
        self.assertEqual(node.SignalGeneratorModulationMode.value, "Off")
        session.abort_offset_acquisition()
        self.assertEqual(node.SignalGeneratorModulationMode.value, "On")
        self.assertEqual(session.state, SessionState.IDLE)

        session.begin_offset_acquisition(10)
        self.assertEqual(node.SignalGeneratorModulationMode.value, "Off")
        session.close()
        self.assertEqual(node.SignalGeneratorModulationMode.value, "On")
        self.assertEqual(session.state, SessionState.DISCONNECTED)

    def test_reconnect_drops_the_map(self):
        session = self._session()
        self._connect(session)
        self._acquire_map(session, 5.0, 7.0)
        self.assertIsNotNone(session._offset_map)
        session.close()
        session.connect(LockInConfig(burst_frames=4, crop_pixels=0))
        status = session.status()["offset"]
        self.assertFalse(status["map_present"])
        self.assertIsNone(session._offset_map)

    def test_correction_math_and_phase_mask(self):
        offset_i = np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float64)
        offset_q = np.array([[0.5, 1.5], [2.5, 3.5]], dtype=np.float64)
        offset_map = LockInOffsetMap(
            map_id="map", offset_i=offset_i, offset_q=offset_q,
            created_at_s=1.0, attempted_captures=1, successful_captures=1,
            selected_frame_policy="last_retained_frame_per_capture",
            camera_identity="cam", applied_config={})
        iq = np.zeros((2, 3, 2, 2), dtype=np.float64)
        iq[0] = offset_i + 3.0
        iq[1] = offset_q + 4.0
        raw_before = iq.copy()
        corrected = apply_offset_correction(iq, offset_map)
        np.testing.assert_array_equal(iq, raw_before,
                                      "raw I/Q must be unchanged")
        np.testing.assert_allclose(corrected[0], 3.0)
        np.testing.assert_allclose(corrected[1], 4.0)
        np.testing.assert_allclose(
            corrected_channel_frame(iq, offset_map, "I", 1), 3.0)
        amplitude, phase = derive_amplitude_phase(
            np.array([[3.0, 0.0]]), np.array([[4.0, 0.0]]))
        np.testing.assert_allclose(amplitude, [[5.0, 0.0]])
        self.assertAlmostEqual(float(phase[0, 0]), np.arctan2(4.0, 3.0))
        self.assertTrue(np.isnan(phase[0, 1]),
                        "exact zero amplitude must be masked by default")
        amplitude, phase = derive_amplitude_phase(
            np.array([[3.0, 0.0]]), np.array([[4.0, 0.0]]),
            min_amplitude=5.0)
        self.assertTrue(np.isnan(phase[0, 0]),
                        "amplitude <= threshold must be masked")
        self.assertAlmostEqual(float(amplitude[0, 0]), 5.0)

    def test_startup_rollback_failure_keeps_error_and_restore_obligation(self):
        session = self._session()
        self._connect(session)
        node = session._camera.node_map
        strategy = session._strategy
        original = strategy.set_modulation_mode

        def failing(mode):
            if mode == "Off":
                original("Off")            # the write reached the camera
                raise RuntimeError("acknowledgement lost after Off")
            raise RuntimeError("restore also failed")

        strategy.set_modulation_mode = failing
        try:
            with self.assertRaises(CameraError) as ctx:
                session.begin_offset_acquisition(10)
        finally:
            strategy.set_modulation_mode = original
        message = str(ctx.exception)
        self.assertIn("acknowledgement lost after Off", message)
        self.assertIn("restore also failed", message)
        self.assertEqual(session.state, SessionState.ERROR)
        self.assertTrue(session._offset_restore_pending)
        self.assertEqual(node.SignalGeneratorModulationMode.value, "Off")
        self.assertTrue(session.status()["offset"]["restore_pending"])
        with self.assertRaises(CameraStateError):
            session.acquire_once()

        session.abort_offset_acquisition()
        self.assertEqual(node.SignalGeneratorModulationMode.value, "On")
        self.assertEqual(session.state, SessionState.IDLE)
        self.assertFalse(session._offset_restore_pending)
        packet = session.acquire_once()
        self.assertEqual(packet.burst_id, 1)

    def test_packet_differences_reject_old_config_packet(self):
        from dataclasses import asdict
        from core.heliotis.lockin import offset_map_packet_differences
        map_config = LockInConfig(ref_frequency_hz=12000,
                                  burst_frames=4, crop_pixels=0)
        old_config = LockInConfig(ref_frequency_hz=10000,
                                  burst_frames=4, crop_pixels=0)
        offset_map = LockInOffsetMap(
            map_id="m", offset_i=np.zeros((4, 5), dtype=np.float64),
            offset_q=np.zeros((4, 5), dtype=np.float64), created_at_s=1.0,
            attempted_captures=10, successful_captures=10,
            selected_frame_policy="last_retained_frame_per_capture",
            camera_identity=None, applied_config=asdict(map_config),
            readback={}, raw_shape=None)
        iq = np.zeros((2, 4, 4, 5), dtype=np.float64)
        old_packet = LockInPacket(
            mode="lockin", config=old_config, session_revision=1,
            burst_id=1, shape=(4, 4, 5), iq=iq, host_time_s=1.0,
            readback={})
        differences = offset_map_packet_differences(offset_map, old_packet)
        self.assertIn("ref_frequency_hz", differences)
        matching = LockInPacket(
            mode="lockin", config=map_config, session_revision=1,
            burst_id=2, shape=(4, 4, 5), iq=iq, host_time_s=1.0,
            readback={})
        self.assertEqual(
            offset_map_packet_differences(offset_map, matching), {})

    def test_configure_is_refused_while_calibrating(self):
        session = self._session()
        self._connect(session)
        session.begin_offset_acquisition(10)
        with self.assertRaises(CameraStateError):
            session.configure(LockInConfig(burst_frames=4, crop_pixels=0,
                                           sensitivity=0.4))
        self.assertEqual(session.state, SessionState.CALIBRATING)
        self.assertEqual(
            session._camera.node_map.SignalGeneratorModulationMode.value,
            "Off")
        session.abort_offset_acquisition()
        self.assertEqual(session.state, SessionState.IDLE)
        self.assertEqual(
            session._camera.node_map.SignalGeneratorModulationMode.value,
            "On")

    def test_repeated_bursts_on_one_connection_increment(self):
        session = self._session(height=16, width=20)
        session.connect(LockInConfig(burst_frames=4, crop_pixels=2))
        first = session.acquire_once()
        second = session.acquire_once()
        self.assertEqual((first.burst_id, second.burst_id), (1, 2))
        self.assertEqual(first.iq.shape, (2, 4, 12, 20))
        self.assertTrue(first.superseded_by(second))
        self.assertEqual(session.state, SessionState.IDLE)

    def test_geometry_mismatch_is_refused(self):
        offset_map = LockInOffsetMap(
            map_id="map",
            offset_i=np.zeros((2, 2), dtype=np.float64),
            offset_q=np.zeros((2, 2), dtype=np.float64),
            created_at_s=1.0, attempted_captures=1, successful_captures=1,
            selected_frame_policy="last_retained_frame_per_capture",
            camera_identity="cam", applied_config={})
        iq = np.zeros((2, 2, 3, 3), dtype=np.float64)
        with self.assertRaises(CameraError):
            apply_offset_correction(iq, offset_map)
        with self.assertRaises(CameraError):
            corrected_channel_frame(iq, offset_map, "I")
        with self.assertRaises(CameraError):
            select_lockin_frame(iq, "I", 5)
        with self.assertRaises(CameraError):
            select_lockin_frame(iq, "X")


if __name__ == "__main__":
    unittest.main()
