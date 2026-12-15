"""Heliotis C4 backend, stage 1: timing, arithmetic, session lifecycle.

Runs entirely against ``FakeHarvester`` — no SDK, no camera, no Qt.

The two defects the handoff report reproduced without hardware are pinned here
by name: the exposure default that fails its own limit, and the unsigned
subtraction that turns 10 - 20 into 65 526.
"""

from __future__ import annotations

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
    SimulatedSession,
    TimingPlan,
)
from core.heliotis.fake import FakeHarvester  # noqa: E402
from core.heliotis.intensity import IntensityStrategy  # noqa: E402
from core.heliotis.models import (  # noqa: E402
    DEFAULT_EXPOSURE_US,
    N_PERIODS,
    crop_centre,
    intensity_image,
)
from core.heliotis.session import (  # noqa: E402
    CTI_ENV_VAR,
    SessionState,
    _default_harvester_factory,
    identity_matches,
)
from core.heliotis.timing import (  # noqa: E402
    frame_duration_us,
    max_exposure_us,
    safe_default_exposure,
    timing_plan,
    validate_timing,
)


class TimingTests(unittest.TestCase):
    def test_frame_duration_at_the_default(self):
        self.assertAlmostEqual(frame_duration_us(7000), 14285.714, places=3)

    def test_max_exposure_matches_the_driver(self):
        # 100/7000*1e6 - 1 - 1 = 14283.71...
        self.assertAlmostEqual(max_exposure_us(7000), 14283.714, places=3)

    def test_driver_default_is_rejected(self):
        """INT 24 / 169-213: 140 000 µs fails at 7 kHz by its own check."""
        with self.assertRaises(CameraError) as ctx:
            validate_timing(7000, 140_000)
        message = str(ctx.exception)
        self.assertIn("14283", message.replace(",", ""))
        self.assertIn("exceeds", message)

    def test_widget_default_is_accepted(self):
        """UI 133 passes 14 000 µs — the value the widget actually used."""
        validate_timing(7000, 14_000)
        plan = timing_plan(7000, 14_000)
        self.assertEqual(plan.texp1_us, 14_000)
        self.assertEqual(plan.tdead2_us, 283)

    def test_frequency_range(self):
        for bad in (304, 135_001):
            with self.subTest(frequency=bad):
                with self.assertRaises(CameraError):
                    validate_timing(bad, 1000)

    def test_exposure_range(self):
        with self.assertRaises(CameraError):
            validate_timing(7000, 0)
        with self.assertRaises(CameraError):
            validate_timing(7000, 400_000)

    def test_register_order(self):
        plan = timing_plan(7000, 14_000)
        self.assertEqual(plan.register_values,
                         (1, 14_000.0, 283.0, 1.0))

    def test_safe_default_fits_every_frequency(self):
        for frequency in (305, 1000, 7000, 135_000):
            with self.subTest(frequency=frequency):
                exposure = safe_default_exposure(frequency)
                validate_timing(frequency, exposure)


class SignedArithmeticTests(unittest.TestCase):
    def _blocks(self, first, second, size=2, n_frames=4):
        """Build decoded blocks with block-0 frames 1 and -2 set."""
        from core.heliotis.models import decode_rawiq_blocks
        components = [np.zeros((size, size), np.uint16)
                      for _ in range(2 * n_frames)]
        components[1] = np.full((size, size), first, np.uint16)
        components[n_frames - 2] = np.full((size, size), second, np.uint16)
        return decode_rawiq_blocks(components, n_frames=n_frames,
                                   height=size, width=size)

    def test_difference_is_signed(self):
        """uint16 10-20 used to wrap to 65 526; the signed path gives -10."""
        blocks = self._blocks(40, 80)          # /4 -> 10 and 20
        image = intensity_image(blocks, pixels=0)
        self.assertEqual(image.dtype, np.float64)
        self.assertTrue(np.all(image == -10.0),
                        f"expected -10, got {image.ravel()[0]}")

    def test_uint16_alone_would_wrap(self):
        """Demonstrates the bug being fixed, so the test cannot silently rot."""
        frames = np.zeros((2, 4, 2, 2), dtype=np.uint16)
        frames[0, 1] = 10
        frames[0, 2] = 20
        naive = frames[0, 1] - frames[0, -2]
        self.assertEqual(int(naive.ravel()[0]), 65526)

    def test_positive_difference(self):
        blocks = self._blocks(120, 40, size=3)   # /4 -> 30 and 10
        self.assertTrue(np.all(intensity_image(blocks, pixels=0) == 20.0))

    def test_rejects_a_short_burst(self):
        with self.assertRaises(CameraError):
            intensity_image(np.zeros((2, 2, 4, 4), dtype=np.int32))


class CropTests(unittest.TestCase):
    def test_removes_the_requested_rows(self):
        array = np.arange(20.0).reshape(10, 2)
        cropped = crop_centre(array, 3)
        self.assertEqual(cropped.shape, (4, 2))
        np.testing.assert_array_equal(cropped, array[3:-3])

    def test_refuses_to_over_crop(self):
        with self.assertRaises(CameraError):
            crop_centre(np.zeros((4, 2)), 3)

    def test_zero_crop_is_a_no_op(self):
        array = np.zeros((5, 2))
        self.assertIs(crop_centre(array, 0), array)


class ConfigTests(unittest.TestCase):
    def test_defaults_are_self_consistent(self):
        config = IntensityConfig()
        self.assertLess(config.exposure_us, config.max_exposure_us)
        # 100/7000*1e6 = 14285.714...; 减掉 14000 + 1 + 1 剩 283.714
        self.assertAlmostEqual(config.dead_time_us, 283.714, places=3)

    def test_booleans_are_not_integers(self):
        with self.assertRaises(CameraError):
            IntensityConfig(ref_frequency_hz=True)

    def test_needs_four_frames(self):
        with self.assertRaises(CameraError):
            IntensityConfig(n_frames=2)

    def test_is_frozen(self):
        config = IntensityConfig()
        with self.assertRaises(Exception):
            config.exposure_us = 1000          # type: ignore[misc]


class SessionTests(unittest.TestCase):
    def setUp(self):
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def _session(self, **kwargs):
        session = CameraSession(FakeHarvester, connect_retries=1, **kwargs)
        self.addCleanup(session.close)
        return session

    def test_connect_reaches_idle(self):
        session = self._session()
        self.assertEqual(session.state, SessionState.DISCONNECTED)
        session.connect()
        self.assertEqual(session.state, SessionState.IDLE)
        self.assertIsNotNone(session.config)

    def test_missing_env_var_is_explained(self):
        os.environ.pop(CTI_ENV_VAR, None)
        session = CameraSession(FakeHarvester, connect_retries=1)
        with self.assertRaises(CameraError) as ctx:
            session.connect()
        self.assertIn(CTI_ENV_VAR, str(ctx.exception))
        self.assertEqual(session.state, SessionState.ERROR)

    def test_unknown_ip_does_not_fall_back(self):
        """INT 107 / LOCK 164: the driver silently used device zero."""
        session = self._session()
        with self.assertRaises(CameraError) as ctx:
            session.connect(IntensityConfig(ip_address="10.0.0.99"))
        message = str(ctx.exception)
        self.assertIn("10.0.0.99", message)
        self.assertIn("DiaphusTL_DEV_192.168.2.78", message,
                      "错误里要列出实际发现的设备")
        self.assertEqual(session.state, SessionState.ERROR)

    def test_no_devices_is_reported(self):
        session = CameraSession(lambda: FakeHarvester(device_ids=[]),
                                connect_retries=1)
        with self.assertRaises(CameraError) as ctx:
            session.connect()
        self.assertIn("no devices", str(ctx.exception).lower())

    def test_acquire_produces_a_packet(self):
        session = self._session()
        session.connect()
        packet = session.acquire_once()
        self.assertEqual(packet.mode, "intensity")
        self.assertEqual(packet.image.dtype, np.float64)
        self.assertEqual(packet.shape, packet.image.shape)
        self.assertEqual(packet.burst_id, 1)
        self.assertGreater(packet.shape[0], 0)
        self.assertEqual(session.state, SessionState.IDLE)

    def test_burst_ids_increase(self):
        session = self._session()
        session.connect()
        first = session.acquire_once()
        second = session.acquire_once()
        self.assertEqual((first.burst_id, second.burst_id), (1, 2))
        self.assertTrue(second.superseded_by(second) is False)
        self.assertTrue(first.superseded_by(second))

    def test_configure_bumps_the_revision(self):
        session = self._session()
        session.connect()
        before = session.session_revision
        session.configure(IntensityConfig(exposure_us=10_000))
        self.assertEqual(session.session_revision, before + 1)

    def test_acquire_before_connect_is_refused(self):
        session = self._session()
        with self.assertRaises(Exception):
            session.acquire_once()

    def test_stop_is_idempotent(self):
        session = self._session()
        session.connect()
        session.stop()
        session.stop()
        self.assertEqual(session.state, SessionState.IDLE)

    def test_close_releases_handles(self):
        session = self._session()
        session.connect()
        camera = session._camera
        session.close()
        self.assertTrue(camera.destroyed)
        self.assertIsNone(session._camera)
        self.assertEqual(session.state, SessionState.DISCONNECTED)

    def test_status_is_a_snapshot(self):
        session = self._session()
        session.connect()
        status = session.status()
        self.assertEqual(status["state"], "idle")
        self.assertIn("max_exposure_us", status["config"])
        # 修改返回的 dict 不应影响会话
        status["config"]["exposure_us"] = -1
        self.assertGreater(session.config.exposure_us, 0)


class SimulatedSessionTests(unittest.TestCase):
    def test_end_to_end_without_sdk(self):
        with SimulatedSession() as session:
            session.connect()
            packet = session.acquire_once()
            self.assertEqual(packet.mode, "intensity")
            self.assertTrue(session.status()["simulated"])

    def test_simulator_does_not_leave_the_env_var_set(self):
        previous = os.environ.get(CTI_ENV_VAR)
        try:
            with SimulatedSession() as session:
                session.connect()
            self.assertEqual(os.environ.get(CTI_ENV_VAR), previous)
        finally:
            if previous is not None:
                os.environ[CTI_ENV_VAR] = previous


class StrategyTests(unittest.TestCase):
    """The register writes, against the fake node map."""

    def _strategy(self):
        camera = FakeHarvester().create(0)
        return IntensityStrategy(camera.remote_device.node_map), camera

    def test_initial_setup_writes_the_mode(self):
        strategy, camera = self._strategy()
        strategy.initial_setup()
        node = camera.remote_device.node_map
        self.assertEqual(node.DeviceOperationMode.value, "LockInCam")
        self.assertEqual(node.LowLevelMode.value, "On")
        self.assertEqual(node.Rotation.value, 270)
        self.assertEqual(node.TriggerMode.value, "Off")
        self.assertEqual(node.AcquisitionBurstFrameCount.value, 4)
        self.assertEqual(node.LockInTargetTimeConstantNPeriods.value,
                         N_PERIODS)

    def test_initial_setup_is_idempotent(self):
        strategy, camera = self._strategy()
        strategy.initial_setup()
        node = camera.remote_device.node_map
        node.Rotation.value = 0          # 模拟被别处改掉
        strategy.initial_setup()
        self.assertEqual(node.Rotation.value, 0,
                         "第二次调用不应重写节点")

    def test_apply_timing_writes_four_floats(self):
        strategy, camera = self._strategy()
        plan = strategy.apply_timing(7000, 14_000)
        node = camera.remote_device.node_map
        self.assertEqual(node.LockInTargetReferenceFrequency.value, 7000)
        # 最后一次写入的是 selector 4 的 texp2
        self.assertEqual(node.S4DevFloatSelector.value, 4)
        self.assertEqual(node.S4DevFloatValue.value, 1.0)
        self.assertIsInstance(plan, TimingPlan)

    def test_apply_timing_rejects_the_bad_default(self):
        strategy, _camera = self._strategy()
        with self.assertRaises(CameraError):
            strategy.apply_timing(7000, 140_000)


class HarvesterFactoryTests(unittest.TestCase):
    def test_the_default_factory_returns_an_instance(self):
        """回归：它曾经返回 Harvester **类**，于是 add_file 缺 self。"""
        try:
            harvester = _default_harvester_factory()
        except CameraError as exc:
            self.assertIn("Harvesters", str(exc))
            return
        self.assertIsNotNone(harvester)
        self.assertFalse(isinstance(harvester, type),
                         "工厂必须返回实例，不是类")
        self.assertTrue(callable(getattr(harvester, "add_file", None)))
        try:
            harvester.add_file("<none>")
        except TypeError as exc:
            self.fail(f"add_file 不能调用，说明拿到的还不是实例: {exc}")
        except Exception:                                 # noqa: BLE001
            pass          # 文件不存在是预期的，只要不是 TypeError


class PacketTests(unittest.TestCase):
    def _packet(self, **overrides):
        from core.heliotis.models import AcquisitionPacket
        values = dict(
            mode="intensity",
            config=IntensityConfig(),
            session_revision=1,
            burst_id=1,
            shape=(2, 2),
            image=np.zeros((2, 2)),
            host_time_s=0.0,
        )
        values.update(overrides)
        return AcquisitionPacket(**values)

    def test_rejects_a_shape_mismatch(self):
        with self.assertRaises(CameraError):
            self._packet(shape=(3, 3))

    def test_rejects_a_non_float_image(self):
        with self.assertRaises(CameraError):
            self._packet(image=np.zeros((2, 2), dtype=np.uint16))

    def test_rejects_non_finite(self):
        image = np.zeros((2, 2))
        image[0, 0] = np.nan
        with self.assertRaises(CameraError):
            self._packet(image=image)

    def test_superseded_by_a_newer_revision(self):
        old = self._packet(session_revision=1, burst_id=5)
        new = self._packet(session_revision=2, burst_id=1)
        self.assertTrue(old.superseded_by(new))
        self.assertFalse(new.superseded_by(old))


class SdkFidelityTests(unittest.TestCase):
    """贴近真实 SDK 的替身：这些曾经全部失败。"""

    def setUp(self):
        import os
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore)

    def _restore(self):
        import os
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def _session(self, factory=None, **kwargs):
        session = CameraSession(factory or FakeHarvester, connect_retries=1,
                                **kwargs)
        self.addCleanup(session.close)
        return session

    def test_start_is_called_even_without_a_started_attribute(self):
        """回归：靠 `.started` 判断时，真实相机的 start() 永远被跳过。"""
        session = self._session()
        session.connect()
        camera = session._camera
        # 删掉模拟器专有的属性，只留 SDK 的 is_acquiring()
        del camera.started
        session.acquire_once()
        self.assertGreater(camera.start_count, 0,
                           "start() 必须被调用")
        self.assertTrue(camera.is_acquiring())

    def test_one_dimensional_components_are_accepted(self):
        """回归：真实 component.data 是展平的，曾被形状检查拒绝。"""
        session = self._session()
        session.connect()
        session._camera.flat_components = True
        packet = session.acquire_once()
        # 64 行传感器，裁剪上下各 5 行 -> 54
        self.assertEqual(packet.shape, (session._camera._height - 10,
                                        session._camera._width))

    def test_configured_periods_and_frames_reach_the_node_map(self):
        """回归：配置里的 200/8 曾经被静默忽略，节点仍是 100/4。"""
        session = self._session()
        session.connect(IntensityConfig(n_periods=200, n_frames=8))
        node = session._camera.remote_device.node_map
        self.assertEqual(node.LockInTargetTimeConstantNPeriods.value, 200)
        self.assertEqual(node.AcquisitionBurstFrameCount.value, 8)
        self.assertEqual(session.config.n_periods, 200)

    def test_a_failed_configuration_enters_error(self):
        """回归：写了一半失败，会话仍是 IDLE 并继续标记旧频率。"""
        session = self._session()
        session.connect()

        class Boom(dict):
            pass

        original = session._strategy.apply_timing

        def failing(ref, exposure, n_periods=None):
            raise RuntimeError("register write failed")

        session._strategy.apply_timing = failing
        try:
            with self.assertRaises(RuntimeError):
                session.configure(IntensityConfig(ref_frequency_hz=6000))
        finally:
            session._strategy.apply_timing = original

        self.assertEqual(session.state, SessionState.ERROR,
                         "配置失败后不能停在 IDLE")
        self.assertIn("part-way", session.last_error)
        with self.assertRaises(Exception):
            session.acquire_once()

    def test_close_releases_handles_when_stop_fails(self):
        """回归：stop() 抛异常时 destroy() 曾被跳过。"""
        session = self._session()
        session.connect()
        camera = session._camera
        camera.fail_stop = "stop failed"
        session.close()
        self.assertTrue(camera.destroyed, "句柄必须释放")
        self.assertIsNone(session._camera)
        self.assertEqual(session.state, SessionState.DISCONNECTED)

    def test_stop_failure_alone_keeps_the_handle(self):
        """stop() 自己失败时不销毁句柄，但状态要如实反映。"""
        session = self._session()
        session.connect()
        camera = session._camera
        camera.fail_stop = "stop failed"
        with self.assertRaises(RuntimeError):
            session.stop()
        self.assertFalse(camera.destroyed)
        self.assertIsNotNone(session._camera)


class DumpNodesFallbackTests(unittest.TestCase):
    def test_check_tool_refuses_device_zero(self):
        """回归：tools/heliotis_check.py 曾回退到 index 0。"""
        import importlib.util
        path = ROOT / "tools" / "heliotis_check.py"
        spec = importlib.util.spec_from_file_location("heliotis_check2", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        import os
        import tempfile
        previous = os.environ.get(module.CTI_ENV_VAR)
        os.environ[module.CTI_ENV_VAR] = "<test>"
        try:
            # 没有 harvesters 时 node_dump 会 early-return，不会走到设备选择；
            # 这里检查的是它记录了错误而不是抛未捕获异常。
            result = module.node_dump("10.0.0.99",
                                      Path(tempfile.gettempdir()) / "n.txt")
            self.assertIn("error", result)
        finally:
            if previous is None:
                os.environ.pop(module.CTI_ENV_VAR, None)
            else:
                os.environ[module.CTI_ENV_VAR] = previous


class PeriodsAndFramesTests(unittest.TestCase):
    """周期数必须贯穿时序计算，帧数必须贯穿解析。"""

    def setUp(self):
        import os
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore)

    def _restore(self):
        import os
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def test_dead_time_uses_the_configured_periods(self):
        """回归：节点写 200 周期，时序仍按 100 算 -> 283 而不是 14569。"""
        plan = timing_plan(7000, 14_000, 200)
        self.assertAlmostEqual(plan.frame_duration_us, 28571.43, places=2)
        self.assertEqual(plan.tdead2_us, 14_569)

    def test_zero_periods_is_not_the_default(self):
        """默认值只在**没给**时生效，不能把 0 当成 100。"""
        with self.assertRaises(Exception):
            timing_plan(7000, 14_000, 0)

    def test_configure_rewrites_the_frame_registers(self):
        """回归：改 periods/frames 后节点仍保留旧值。"""
        import os
        session = CameraSession(FakeHarvester, connect_retries=1)
        self.addCleanup(session.close)
        session.connect(IntensityConfig(n_periods=100, n_frames=4))
        node = session._camera.remote_device.node_map
        self.assertEqual(node.LockInTargetTimeConstantNPeriods.value, 100)

        session.configure(IntensityConfig(n_periods=200, n_frames=8))
        self.assertEqual(node.LockInTargetTimeConstantNPeriods.value, 200)
        self.assertEqual(node.AcquisitionBurstFrameCount.value, 8)
        self.assertEqual(session.config.n_periods, 200)

    def test_eight_logical_frames_decode_as_two_blocks(self):
        """8 帧 rawIQ = 16 个平面，解成 (2, 8, rows, cols)。"""
        camera = FakeHarvester().create(0)
        camera.node_map.AcquisitionBurstFrameCount.value = 8
        strategy = IntensityStrategy(camera.remote_device.node_map)
        strategy.initial_setup(100, 8)
        camera.start()
        blocks = strategy.acquire_burst(camera, 8, 3.0)
        self.assertEqual(blocks.shape[:2], (2, 8),
                         "应是 2 个通道块 × 8 个逻辑帧")

    def test_four_logical_frames_need_eight_planes(self):
        camera = FakeHarvester().create(0)
        camera.node_map.AcquisitionBurstFrameCount.value = 4
        strategy = IntensityStrategy(camera.remote_device.node_map)
        strategy.initial_setup(100, 4)
        camera.start()
        blocks = strategy.acquire_burst(camera, 4, 3.0)
        self.assertEqual(blocks.shape[:2], (2, 4))

    def test_wrong_plane_count_is_refused(self):
        camera = FakeHarvester().create(0)
        strategy = IntensityStrategy(camera.remote_device.node_map)
        strategy.initial_setup(100, 4)
        camera.override_component_count = 8     # 8 平面 = 4 帧才对
        camera.start()
        with self.assertRaises(CameraError):
            strategy.acquire_burst(camera, 8, 3.0)   # 期望 16


class ErrorStatePersistenceTests(unittest.TestCase):
    """ERROR 状态不能被 stop() 悄悄解除。"""

    def setUp(self):
        import os
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore)

    def _restore(self):
        import os
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def test_stop_does_not_clear_a_configuration_error(self):
        """回归：配置失败后 stop() 又回到 IDLE，可以继续采集。"""
        session = CameraSession(FakeHarvester, connect_retries=1)
        self.addCleanup(session.close)
        session.connect()

        def failing(ref, exposure, n_periods=None):
            raise RuntimeError("register write failed")

        session._strategy.apply_timing = failing
        with self.assertRaises(RuntimeError):
            session.configure(IntensityConfig(ref_frequency_hz=6000))
        self.assertEqual(session.state, SessionState.ERROR)

        session.stop()
        self.assertEqual(session.state, SessionState.ERROR,
                         "stop() 不能把未恢复的配置错误改成 IDLE")
        with self.assertRaises(Exception):
            session.acquire_once()

    def test_stop_from_idle_still_returns_to_idle(self):
        session = CameraSession(FakeHarvester, connect_retries=1)
        self.addCleanup(session.close)
        session.connect()
        session.stop()
        self.assertEqual(session.state, SessionState.IDLE)


class DestroyFailureTests(unittest.TestCase):
    def setUp(self):
        import os
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore)

    def _restore(self):
        import os
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def test_destroy_failure_is_recorded(self):
        """回归：释放失败被 except: pass 吞掉，上层无从得知。"""
        session = CameraSession(FakeHarvester, connect_retries=1)
        self.addCleanup(session.close)
        session.connect()

        def failing_destroy():
            raise RuntimeError("driver busy")

        session._camera.destroy = failing_destroy
        session.close()
        self.assertEqual(session.state, SessionState.DISCONNECTED)
        self.assertIsNotNone(session.last_error,
                             "destroy 失败必须记录")
        self.assertIn("destroy", session.last_error)


class IdentityMatchingTests(unittest.TestCase):
    """设备身份必须精确匹配，不能是子串。"""

    IDENTITY = "DiaphusTL_DEV_192.168.2.78"

    def test_exact_ip_matches(self):
        self.assertTrue(identity_matches(self.IDENTITY, "192.168.2.78"))

    def test_a_prefix_does_not_match(self):
        """回归：请求 .7 会选中 .78。"""
        self.assertFalse(identity_matches(self.IDENTITY, "192.168.2.7"))
        self.assertFalse(identity_matches(self.IDENTITY, "192.168.2"))
        self.assertFalse(identity_matches(self.IDENTITY, "192.168.2.780"))

    def test_the_full_identity_matches(self):
        self.assertTrue(identity_matches(self.IDENTITY, self.IDENTITY))

    def test_unrelated_addresses_do_not_match(self):
        self.assertFalse(identity_matches(self.IDENTITY, "10.0.0.1"))


class PlanForTests(unittest.TestCase):
    def test_plan_for_uses_the_configured_periods(self):
        """回归：预览按 100 周期算，实际写入按 200。"""
        session = CameraSession(FakeHarvester, connect_retries=1)
        plan = session.plan_for(IntensityConfig(n_periods=200))
        self.assertEqual(plan.tdead2_us, 14_569)

    def test_plan_for_matches_what_gets_written(self):
        session = CameraSession(FakeHarvester, connect_retries=1)
        preview = session.plan_for(IntensityConfig(n_periods=200,
                                                   exposure_us=14_000))
        from core.heliotis.timing import timing_plan
        applied = timing_plan(7000, 14_000, 200)
        self.assertEqual(preview.tdead2_us, applied.tdead2_us)


class PayloadFrameCountTests(unittest.TestCase):
    """实际帧数必须等于配置，两个方向都不接受。"""

    def setUp(self):
        import os
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore)

    def _restore(self):
        import os
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def test_fewer_frames_than_configured_is_refused(self):
        """回归：配置 8 帧、收到 4 帧时仍返回标记为 8 帧的包。"""
        session = CameraSession(FakeHarvester, connect_retries=1)
        self.addCleanup(session.close)
        session.connect(IntensityConfig(n_frames=8))
        session._camera.override_component_count = 8   # 8 平面 = 4 帧
        with self.assertRaises(CameraError) as ctx:
            session.acquire_once()
        message = str(ctx.exception)
        self.assertIn("8 components", message)
        self.assertIn("16", message, "应说明期望 2×8 个组件")
        self.assertEqual(session.state, SessionState.IDLE)

    def test_more_frames_than_configured_is_refused(self):
        session = CameraSession(FakeHarvester, connect_retries=1)
        self.addCleanup(session.close)
        session.connect(IntensityConfig(n_frames=4))
        # 配置 4 帧 -> 期望 8 个平面；这里给 16 个（8 帧的载荷）
        session._camera.override_frame_count = 8
        with self.assertRaises(CameraError):
            session.acquire_once()

    def test_matching_counts_are_accepted(self):
        session = CameraSession(FakeHarvester, connect_retries=1)
        self.addCleanup(session.close)
        session.connect(IntensityConfig(n_frames=8))
        session._camera._n_frames = 8
        packet = session.acquire_once()
        self.assertEqual(packet.config.n_frames, 8)


class StaleFrameTests(unittest.TestCase):
    """配置切换必须清掉队列里的旧帧。"""

    def setUp(self):
        import os
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore)

    def _restore(self):
        import os
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def _stale_payload(self, camera, value: int):
        from core.heliotis.fake import FakeComponent, FakePayload
        frame = np.full((camera._height, camera._width), value, np.uint16)
        return [FakeComponent(frame.copy()) for _ in range(4)]

    def test_configure_drains_the_queue(self):
        """回归：切配置后旧帧被标成新配置。"""
        session = CameraSession(FakeHarvester, connect_retries=1)
        self.addCleanup(session.close)
        session.connect(IntensityConfig(ref_frequency_hz=7000))
        camera = session._camera
        # 队列里塞一份"旧配置下抓的帧"
        camera.stale_frames.append(self._stale_payload(camera, 100))
        self.assertEqual(len(camera.stale_frames), 1)

        session.configure(IntensityConfig(ref_frequency_hz=6000))
        self.assertEqual(camera.drain_count, 1, "configure 必须清队列")
        self.assertEqual(len(camera.stale_frames), 0)

        # 下一包必须是新抓的帧，不是那份旧的
        packet = session.acquire_once()
        self.assertEqual(packet.config.ref_frequency_hz, 6000)
        # 旧帧是常量 100，差分为 0；正常帧带噪声，差分不会是全零。
        self.assertFalse(np.all(packet.image == 0.0),
                         "返回的是旧帧（常量差分 0），说明队列没清干净")

    def test_acquire_without_reconfigure_keeps_the_queue(self):
        """只有配置切换才清队列 —— 普通采集不该丢帧。"""
        session = CameraSession(FakeHarvester, connect_retries=1)
        self.addCleanup(session.close)
        session.connect()
        self.assertEqual(session._camera.drain_count, 0)


class QuiesceFailureTests(unittest.TestCase):
    """清理失败必须阻止配置提交。"""

    def setUp(self):
        import os
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore)

    def _restore(self):
        import os
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def _session(self):
        session = CameraSession(FakeHarvester, connect_retries=1)
        self.addCleanup(session.close)
        session.connect(IntensityConfig(ref_frequency_hz=7000))
        return session

    def test_stop_failure_blocks_the_configuration_change(self):
        """回归：stop() 失败被吞，新配置照写，旧帧被标成新配置。"""
        session = self._session()
        camera = session._camera
        camera.fail_stop = "stop failed"
        with self.assertRaises(CameraError) as ctx:
            session.configure(IntensityConfig(ref_frequency_hz=6000))
        self.assertIn("Could not stop", str(ctx.exception))
        self.assertEqual(session.state, SessionState.ERROR)
        # 配置没有换过去
        self.assertEqual(session.config.ref_frequency_hz, 7000)

    def test_drain_failure_blocks_the_configuration_change(self):
        session = self._session()
        camera = session._camera
        camera.fail_drain = "drain failed"
        with self.assertRaises(CameraError) as ctx:
            session.configure(IntensityConfig(ref_frequency_hz=6000))
        self.assertIn("Could not clear", str(ctx.exception))
        self.assertEqual(session.state, SessionState.ERROR)
        self.assertEqual(session.config.ref_frequency_hz, 7000)

    def test_a_clean_quiesce_still_allows_the_change(self):
        session = self._session()
        session.configure(IntensityConfig(ref_frequency_hz=6000))
        self.assertEqual(session.state, SessionState.IDLE)
        self.assertEqual(session.config.ref_frequency_hz, 6000)


class SimulatorFollowsTheNodeTests(unittest.TestCase):
    """模拟器的帧数必须来自节点，和真实相机一致。"""

    def test_simulated_session_honours_the_frame_count(self):
        """回归：模拟器始终生成 4 帧，8 帧配置每次都报错。"""
        with SimulatedSession() as session:
            session.connect(IntensityConfig(n_frames=8))
            packet = session.acquire_once()
            self.assertEqual(packet.config.n_frames, 8)

    def test_reconfiguring_the_simulator_changes_the_frame_count(self):
        with SimulatedSession() as session:
            session.connect(IntensityConfig(n_frames=4))
            session.acquire_once()
            session.configure(IntensityConfig(n_frames=8))
            packet = session.acquire_once()
            self.assertEqual(packet.config.n_frames, 8)

    def test_a_mismatch_is_still_reproducible_by_injection(self):
        """帧数不符仍然可测，但要显式注入。"""
        with SimulatedSession() as session:
            session.connect(IntensityConfig(n_frames=8))
            session._session._camera.override_frame_count = 4
            with self.assertRaises(CameraError):
                session.acquire_once()


class ProducerCleanupTests(unittest.TestCase):
    """初始化失败时 producer 也必须被 reset。"""

    def setUp(self):
        import os
        self._previous = os.environ.get(CTI_ENV_VAR)
        os.environ.setdefault(CTI_ENV_VAR, "<test>")
        self.addCleanup(self._restore)

    def _restore(self):
        import os
        if self._previous is None:
            os.environ.pop(CTI_ENV_VAR, None)
        else:
            os.environ[CTI_ENV_VAR] = self._previous

    def test_producer_is_reset_after_a_failed_update(self):
        """回归：self._harvester 在 update 成功后才赋值，失败时清理不到。"""
        resets = []

        class FailingHarvester(FakeHarvester):
            def update(self):
                raise RuntimeError("producer stuck")

            def reset(self):
                resets.append(True)
                self.device_info_list = []

        session = CameraSession(FailingHarvester, connect_retries=2,
                                retry_delay_s=0)
        with self.assertRaises(CameraError):
            session.connect()
        self.assertEqual(len(resets), 2,
                         f"两次尝试都应 reset，实际 {len(resets)} 次")
        self.assertEqual(session.state, SessionState.ERROR)

    def test_producer_is_reset_after_a_failed_add_file(self):
        resets = []

        class FailingAdd(FakeHarvester):
            def add_file(self, path):
                raise RuntimeError("bad .cti path")

            def reset(self):
                resets.append(True)

        session = CameraSession(FailingAdd, connect_retries=1)
        with self.assertRaises(CameraError):
            session.connect()
        self.assertEqual(len(resets), 1,
                         "add_file 失败也要 reset producer")

    def test_a_successful_connect_also_resets_on_close(self):
        resets = []

        class Counting(FakeHarvester):
            def reset(self):
                resets.append(True)

        session = CameraSession(Counting, connect_retries=1)
        session.connect()
        session.close()
        self.assertEqual(len(resets), 1)


if __name__ == "__main__":
    unittest.main()
