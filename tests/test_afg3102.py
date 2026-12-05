"""AFG3102 驱动的离线测试。

全部用假的 transport，不连接真实仪器。测的是驱动契约：连接、识别、
双通道独立、复合事务串行、单位换算、错误传播、关闭语义。
"""

from __future__ import annotations

import math
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.afg3102 import (  # noqa: E402
    AFG3102,
    HIGH_Z,
    AfgError,
    ChannelState,
    PlaceholderAFG3102,
    make_afg,
)
from core.transport import Transport, TransportError  # noqa: E402


class FakeResource:
    """假 VISA resource：记录命令，按命令返回预设值。"""

    def __init__(self, idn="TEKTRONIX,AFG3102,C012345,3.0.12"):
        self.idn = idn
        self.commands: list[str] = []
        self.queries: list[str] = []
        self.closed = False
        self.timeout = 5000
        self.read_termination = "\n"
        self.write_termination = "\n"
        #: 让测试注入不合法的 OUTP?:STAT? 回复
        self.output_reply_override: str | None = None
        #: 状态：通道 -> 字段
        self.state = {
            1: {"func": "SIN", "freq": 1000.0, "vpp": 1.0, "offs": 0.0,
                "imp": 50.0, "phas": 0.0, "on": False, "unit": "VPP"},
            2: {"func": "SQU", "freq": 2000.0, "vpp": 2.0, "offs": 0.5,
                "imp": 50.0, "phas": 0.0, "on": False, "unit": "VPP"},
        }
        self.errors: list[str] = []
        self.fail_on: str | None = None

    # ---- VISA 文本接口 ------------------------------------------------
    def query(self, command: str) -> str:
        self.queries.append(command)
        if self.fail_on and self.fail_on in command:
            raise RuntimeError(f"simulated visa timeout on {command}")
        cmd = command.strip().upper()
        if cmd == "*IDN?":
            return self.idn
        if cmd == "SYST:ERR?":
            return self.errors.pop(0) if self.errors else '0,"No error"'
        if "VOLT:UNIT?" in cmd:
            ch = int(cmd[4])
            return self.state[ch]["unit"]
        if "VOLT:AMPL?" in cmd:
            ch = int(cmd[4])
            return f"{self.state[ch]['vpp']:.10g}"
        if "VOLT:OFFS?" in cmd:
            ch = int(cmd[4])
            return f"{self.state[ch]['offs']:.10g}"
        if "FREQ?" in cmd:
            ch = int(cmd[4])
            return f"{self.state[ch]['freq']:.10g}"
        if "FUNC?" in cmd:
            ch = int(cmd[4])
            return self.state[ch]["func"]
        if "OUTP" in cmd and "IMP?" in cmd:
            ch = int(cmd[4])
            imp = self.state[ch]["imp"]
            if imp is None:
                return "MAX"
            if isinstance(imp, str):
                return imp          # 测试里直接给 "9.9E+37" 这种大数
            return f"{imp:.10g}"
        if "OUTP" in cmd and "STAT?" in cmd:
            if self.output_reply_override is not None:
                return self.output_reply_override
            ch = int(cmd[4])
            return "1" if self.state[ch]["on"] else "0"
        if "PHAS" in cmd:
            # 手册规定无单位回复是**弧度**；真机设了 90DEG 会回 1.5708
            ch = int(cmd[4])
            return f"{math.radians(self.state[ch]['phas']):.10g}"
        return "0"

    def write(self, command: str) -> None:
        self.commands.append(command)
        if self.fail_on and self.fail_on in command:
            raise RuntimeError(f"simulated visa timeout on {command}")
        cmd = command.strip().upper()
        if cmd.startswith("*CLS"):
            return
        if "VOLT:UNIT" in cmd and "?" not in cmd:
            self.state[int(cmd[4])]["unit"] = cmd.split()[-1]
            return
        if "VOLT:AMPL" in cmd:
            ch = int(cmd[4])
            self.state[ch]["vpp"] = float(
                cmd.split()[-1].replace("VPP", ""))
            return
        if "VOLT:OFFS" in cmd:
            ch = int(cmd[4])
            self.state[ch]["offs"] = float(cmd.split()[-1])
            return
        if cmd.startswith("SOUR") and "FREQ" in cmd:
            ch = int(cmd[4])
            self.state[ch]["freq"] = float(cmd.split()[-1])
            return
        if "FUNC" in cmd and "?" not in cmd:
            ch = int(cmd[4])
            self.state[ch]["func"] = cmd.split()[-1]
            return
        if "OUTP" in cmd and "IMP" in cmd:
            ch = int(cmd[4])
            token = cmd.split()[-1]
            self.state[ch]["imp"] = None if token in ("INF", "MAX") else float(token)
            return
        if "OUTP" in cmd and "STAT" in cmd:
            ch = int(cmd[4])
            self.state[ch]["on"] = cmd.split()[-1] == "ON"
            return
        if "PHAS" in cmd:
            ch = int(cmd[4])
            token = cmd.split()[-1]
            value = float(token.replace("DEG", "").replace("RAD", ""))
            if token.endswith("RAD"):
                value = value * 180.0 / math.pi
            self.state[ch]["phas"] = value
            return

    def close(self) -> None:
        self.closed = True


class FakeTransport(Transport):
    """把 FakeResource 包成项目的 Transport 形状。"""

    kind = "fake"

    def __init__(self, resource: FakeResource | None = None):
        self.resource = resource or FakeResource()
        self._open = False
        self.description = "fake VISA"

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False
        self.resource.close()

    @property
    def is_open(self) -> bool:
        return self._open

    def configure_scpi(self, *, read_termination, write_termination) -> None:
        self.resource.read_termination = read_termination
        self.resource.write_termination = write_termination

    def query_text(self, command: str) -> str:
        if not self._open:
            raise TransportError("transport is not open")
        return self.resource.query(command)

    def write_text(self, command: str) -> None:
        if not self._open:
            raise TransportError("transport is not open")
        self.resource.write(command)

    # ---- 字节接口（本驱动不用，但 Transport 要求）--------------------
    def write(self, data: bytes) -> None:
        self.write_text(data.decode("ascii").rstrip("\r\n"))

    def read_until(self, terminator: bytes) -> bytes:
        return b"0\n"

    def read(self, n: int) -> bytes:
        return b""

    @property
    def in_waiting(self) -> int:
        return 0

    def reset_buffers(self) -> None:
        return None

    def set_timeout(self, seconds: float) -> None:
        self.resource.timeout = int(seconds * 1000)


# ----------------------------------------------------------------------
class ConnectTests(unittest.TestCase):
    def test_constructor_does_not_connect(self):
        transport = FakeTransport()
        meter = AFG3102(transport)
        self.assertFalse(transport.is_open)
        self.assertFalse(meter.is_open)
        self.assertEqual(transport.resource.commands, [])

    def test_connect_reads_idn(self):
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        self.assertTrue(afg.is_open)
        self.assertEqual(afg.model, "AFG3102")
        self.assertEqual(afg.serial, "C012345")
        self.assertIn("AFG3102", afg.describe())
        afg.close()

    def test_connect_does_not_reset_or_enable_outputs(self):
        transport = FakeTransport()
        AFG3102(transport).connect()
        joined = " ".join(transport.resource.commands)
        self.assertNotIn("*RST", joined)
        self.assertNotIn("OUTP1:STAT ON", joined)
        self.assertNotIn("OUTP2:STAT ON", joined)

    def test_rejects_non_tektronix(self):
        transport = FakeTransport()
        transport.resource.idn = "KEYSIGHT,33500B,MY123,1.0"
        with self.assertRaises(AfgError) as ctx:
            AFG3102(transport).connect()
        self.assertIn("not a Tektronix", str(ctx.exception))
        self.assertFalse(transport.is_open, "失败后应清理连接")

    def test_rejects_unknown_model(self):
        transport = FakeTransport()
        transport.resource.idn = "TEKTRONIX,AFG9999,X1,1.0"
        with self.assertRaises(AfgError) as ctx:
            AFG3102(transport).connect()
        self.assertIn("Unsupported model", str(ctx.exception))

    def test_communication_failure_is_raised_not_swallowed(self):
        transport = FakeTransport()
        transport.resource.fail_on = "*IDN?"
        with self.assertRaises(AfgError):
            AFG3102(transport).connect()
        self.assertFalse(transport.is_open)

    def test_close_is_idempotent(self):
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        afg.close()
        afg.close()
        self.assertFalse(afg.is_open)

    def test_close_does_not_touch_a_shared_resource_manager(self):
        """驱动只关自己的 transport —— 没有 ResourceManager 字段可被误关。"""
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        self.assertFalse(hasattr(afg, "rm"))
        afg.close()


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.transport = FakeTransport()
        self.afg = AFG3102(self.transport).connect()

    def tearDown(self):
        self.afg.close()

    def test_channels_are_independent(self):
        self.afg.set_frequency(1, 5000.0)
        self.assertEqual(self.afg.read_frequency(1), 5000.0)
        self.assertEqual(self.afg.read_frequency(2), 2000.0)

        self.afg.set_amplitude_vpp(2, 3.5)
        self.assertEqual(self.afg.read_amplitude_vpp(2), 3.5)
        self.assertEqual(self.afg.read_amplitude_vpp(1), 1.0)

    def test_waveform_validation(self):
        with self.assertRaises(ValueError):
            self.afg.set_waveform(1, "TRIANGLE")
        self.afg.set_waveform(1, "squ")
        self.assertEqual(self.afg.read_waveform(1), "SQU")

    def test_channel_must_be_1_or_2(self):
        for bad in (0, 3, -1):
            with self.assertRaises(ValueError):
                self.afg.set_frequency(bad, 1000.0)

    def test_amplitude_uses_vpp_unit(self):
        self.afg.set_amplitude_vpp(1, 2.5)
        joined = " ".join(self.transport.resource.commands)
        self.assertIn("VOLT:UNIT VPP", joined)
        self.assertIn("VOLT:AMPL 2.5VPP", joined)

    def test_amplitude_readback_honours_the_instrument_unit(self):
        """查询单位是 VRMS 时不能把数值当成 Vpp。"""
        self.transport.resource.state[1]["unit"] = "VRMS"
        self.transport.resource.state[1]["vpp"] = 1.0
        value = self.afg.read_amplitude_vpp(1)
        self.assertAlmostEqual(value, 2.0 * math.sqrt(2.0), places=6)

    def test_load_high_z_and_50_ohm(self):
        self.afg.set_load(1, None)
        self.assertIsNone(self.afg.read_load(1))
        self.afg.set_load(1, 50.0)
        self.assertEqual(self.afg.read_load(1), 50.0)
        self.afg.set_load(1, 75.0)
        self.assertEqual(self.afg.read_load(1), 75.0)

    def test_load_out_of_range_rejected(self):
        with self.assertRaises(ValueError):
            self.afg.set_load(1, 0.5)
        with self.assertRaises(ValueError):
            self.afg.set_load(1, 20000.0)

    def test_load_readback_recognises_the_high_z_number(self):
        """手册里无限阻抗会以 9.9E+37 这种大数返回。"""
        self.transport.resource.state[1]["imp"] = "9.9E+37"
        self.assertIsNone(self.afg.read_load(1))

    def test_phase_in_degrees(self):
        self.afg.set_phase(1, 90.0)
        self.assertIn("PHAS:ADJ 90DEG",
                      " ".join(self.transport.resource.commands))
        self.assertAlmostEqual(self.afg.read_phase_deg(1), 90.0, places=6)

    def test_output_on_off(self):
        self.afg.set_output(1, True)
        self.assertTrue(self.afg.read_output(1))
        self.assertFalse(self.afg.read_output(2))
        self.afg.set_output(1, False)
        self.assertFalse(self.afg.read_output(1))

    def test_read_channel_state(self):
        state = self.afg.read_channel_state(2)
        self.assertIsInstance(state, ChannelState)
        self.assertEqual(state.channel, 2)
        self.assertEqual(state.waveform, "SQU")
        self.assertEqual(state.frequency_hz, 2000.0)
        self.assertEqual(state.amplitude_vpp, 2.0)

    def test_non_finite_values_rejected(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                self.afg.set_frequency(1, bad)
            with self.assertRaises(ValueError):
                self.afg.set_amplitude_vpp(1, bad)


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.transport = FakeTransport()
        self.afg = AFG3102(self.transport).connect()

    def tearDown(self):
        self.afg.close()

    def test_apply_does_not_enable_output(self):
        state = ChannelState(channel=1, waveform="SIN", frequency_hz=1000.0,
                             amplitude_vpp=1.0, offset_v=0.0)
        self.afg.apply_channel(1, state)
        joined = " ".join(self.transport.resource.commands)
        self.assertNotIn("OUTP1:STAT ON", joined)
        self.assertFalse(self.afg.read_output(1))

    def test_apply_returns_readback_values(self):
        state = ChannelState(channel=1, waveform="RAMP", frequency_hz=2500.0,
                             amplitude_vpp=1.5, offset_v=0.25,
                             load_ohm=50.0, phase_deg=45.0)
        actual = self.afg.apply_channel(1, state)
        self.assertEqual(actual.waveform, "RAMP")
        self.assertAlmostEqual(actual.frequency_hz, 2500.0)
        self.assertAlmostEqual(actual.amplitude_vpp, 1.5)
        self.assertAlmostEqual(actual.offset_v, 0.25)

    def test_apply_skips_phase_for_dc_and_noise(self):
        for waveform in ("DC", "PRN", "PULS"):
            self.transport.resource.commands.clear()
            state = ChannelState(channel=1, waveform=waveform,
                                 frequency_hz=1000.0, amplitude_vpp=1.0)
            self.afg.apply_channel(1, state)
            joined = " ".join(self.transport.resource.commands)
            self.assertNotIn("PHAS:ADJ", joined,
                             f"{waveform} 不该发相位命令")

    def test_apply_reports_instrument_errors(self):
        self.transport.resource.errors = ['-222,"Data out of range"']
        state = ChannelState(channel=1, waveform="SIN", frequency_hz=1e9)
        with self.assertRaises(AfgError) as ctx:
            self.afg.apply_channel(1, state)
        self.assertIn("Data out of range", str(ctx.exception))

    def test_all_outputs_off_serialises_both_channels(self):
        self.afg.set_output(1, True)
        self.afg.set_output(2, True)
        self.afg.all_outputs_off()
        self.assertFalse(self.afg.read_output(1))
        self.assertFalse(self.afg.read_output(2))
        self.assertTrue(self.afg.outputs_off_confirmed())

    def test_compound_operations_do_not_interleave(self):
        """两个线程同时 apply，命令不能交错。"""
        started = threading.Barrier(2)
        errors: list[Exception] = []

        def worker(channel: int):
            try:
                started.wait(timeout=5)
                state = ChannelState(channel=channel, waveform="SIN",
                                     frequency_hz=1000.0 * channel,
                                     amplitude_vpp=1.0)
                self.afg.apply_channel(channel, state)
            except Exception as exc:                 # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(c,))
                   for c in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(errors, [])

        # 每个通道的最终状态必须是自己的，不能被对方覆盖
        self.assertAlmostEqual(self.afg.read_frequency(1), 1000.0)
        self.assertAlmostEqual(self.afg.read_frequency(2), 2000.0)


class ErrorQueueTests(unittest.TestCase):
    def test_stops_on_numeric_zero(self):
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        self.assertEqual(afg.check_error(), [])
        afg.close()

    def test_bounded_reads(self):
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        transport.resource.errors = ['-100,"Command error"'] * 100
        errors = afg.check_error()
        self.assertLessEqual(len(errors), 32,
                             "错误队列读取必须有上限")
        afg.close()


class PlaceholderTests(unittest.TestCase):
    def test_same_interface(self):
        place = make_afg("placeholder")
        place.connect()
        self.assertIn("simulated", place.describe())
        place.set_waveform(1, "RAMP")
        place.set_frequency(1, 3000.0)
        self.assertEqual(place.read_waveform(1), "RAMP")
        self.assertEqual(place.read_frequency(1), 3000.0)
        state = place.read_channel_state(1)
        self.assertEqual(state.waveform, "RAMP")

    def test_outputs_and_all_off(self):
        place = PlaceholderAFG3102().connect()
        place.set_output(1, True)
        place.set_output(2, True)
        place.all_outputs_off()
        self.assertTrue(place.outputs_off_confirmed())

    def test_injected_failure_raises(self):
        place = PlaceholderAFG3102().connect()
        place.fail_next = 1
        with self.assertRaises(AfgError):
            place.set_frequency(1, 1000.0)


if __name__ == "__main__":
    unittest.main()


# ----------------------------------------------------------------------
# 第二阶段：任意波形
# ----------------------------------------------------------------------
import numpy as np  # noqa: E402

from core.afg3102 import (  # noqa: E402
    DAC_MAX,
    MAX_WAVEFORM_POINTS,
    normalise_waveform,
    check_waveform,
    define_sine,
    define_sine_noise,
    define_step,
    define_rect_pulse,
    define_pulse_sequence,
    template_times,
    quantise_seconds,
)


class WaveformValidationTests(unittest.TestCase):
    def test_rejects_non_finite(self):
        # 长度必须合法，否则先报的是点数不足（那也是对的，只是不是
        # 这个用例要测的东西）
        for bad in (np.array([1.0, np.nan, 2.0]),
                    np.array([1.0, np.inf]),
                    np.array([np.nan, 1.0])):
            with self.assertRaises(ValueError) as ctx:
                normalise_waveform(bad)
            self.assertIn("non-finite", str(ctx.exception))

    def test_rejects_two_dimensional(self):
        with self.assertRaises(ValueError) as ctx:
            normalise_waveform(np.zeros((4, 4)) + 1.0)
        self.assertIn("one-dimensional", str(ctx.exception))

    def test_rejects_too_short_and_too_long(self):
        with self.assertRaises(ValueError):
            normalise_waveform(np.array([1.0]))
        with self.assertRaises(ValueError):
            normalise_waveform(np.ones(MAX_WAVEFORM_POINTS + 1))

    def test_rejects_constant_zero(self):
        with self.assertRaises(ValueError) as ctx:
            normalise_waveform(np.zeros(100))
        self.assertIn("constant zero", str(ctx.exception))

    def test_dac_range_matches_the_manual_example(self):
        wave = normalise_waveform(define_sine(1000))
        self.assertEqual(min(wave.dac), 0)
        self.assertEqual(max(wave.dac), DAC_MAX)
        self.assertEqual(DAC_MAX, 16382)
        self.assertTrue(all(0 <= v <= DAC_MAX for v in wave.dac))

    def test_peak_and_scale_are_reported(self):
        wave = normalise_waveform(np.array([-3.0, 0.0, 3.0]))
        self.assertAlmostEqual(wave.peak, 3.0)
        self.assertEqual(wave.points, 3)


class TemplateTests(unittest.TestCase):
    def test_sine_is_one_period(self):
        wave = define_sine(8)
        self.assertAlmostEqual(float(wave[0]), 0.0, places=6)
        self.assertAlmostEqual(float(wave[4]), 0.0, places=6)
        self.assertAlmostEqual(float(wave[2]), 1.0, places=6)

    def test_sine_noise_is_seeded(self):
        a = define_sine_noise(64, noise_std=0.3, seed=7)
        b = define_sine_noise(64, noise_std=0.3, seed=7)
        np.testing.assert_allclose(a, b)
        self.assertAlmostEqual(float(np.max(np.abs(a))), 1.0, places=6)

    def test_step_is_periodic_not_a_single_step(self):
        """阶跃模板是一个周期的数据，重复播放会每周期回到低值。"""
        wave = define_step(100, rise_frac=0.1)
        self.assertEqual(len(wave), 100)
        self.assertLess(float(wave[0]), 0.0)     # 周期开头是低的
        self.assertGreater(float(wave[-1]), 0.0)  # 周期末尾是高的
        # 重复播放时边界会跳回去 —— 这正是"不是单次阶跃"的意思
        repeated = np.concatenate([wave, wave])
        jump = float(repeated[100]) - float(repeated[99])
        self.assertLess(jump, 0.0, "边界应该跳回低值")

    def test_rect_pulse_rejects_zero_and_full_duty(self):
        for duty in (0.0, 1.0, -0.1, 1.5):
            with self.assertRaises(ValueError) as ctx:
                define_rect_pulse(100, duty=duty)
            self.assertIn("strictly between", str(ctx.exception))

    def test_rect_pulse_duty_is_quantised_visibly(self):
        wave = define_rect_pulse(100, duty=0.25)
        high = int(np.sum(wave > 0))
        self.assertEqual(high, 25)
        # 量化后的实际占空比与请求值一致到这个样本
        self.assertAlmostEqual(high / 100.0, 0.25)

    def test_pulse_sequence_places_windows(self):
        wave = define_pulse_sequence(
            100, frequency_hz=1000.0,
            pulses=[(0.0, 0.0002, 1.0)])
        self.assertAlmostEqual(float(wave[0]), 1.0)
        self.assertAlmostEqual(float(wave[50]), -1.0)


class TimeGridTests(unittest.TestCase):
    def test_grid_spacing_is_one_over_n_f(self):
        points, freq = 1000, 1000.0
        grid = template_times(points, freq)
        self.assertAlmostEqual(float(grid[1] - grid[0]),
                               1.0 / (points * freq), places=15)

    def test_quantise_seconds_reports_the_actual_value(self):
        count, actual = quantise_seconds(0.0004, 1000, 1000.0)
        self.assertEqual(count, 400)
        self.assertAlmostEqual(actual, 0.0004, places=12)

    def test_quantise_rounds_to_the_grid(self):
        count, actual = quantise_seconds(0.00045, 1000, 1000.0)
        self.assertIn(count, (450,))
        # 实际值必须落在网格上
        self.assertAlmostEqual(actual, count * 1e-6, places=12)


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.device = PlaceholderAFG3102().connect()

    def test_upload_stores_and_reports(self):
        messages: list[str] = []
        wave = self.device.upload_waveform(
            define_sine(128), slot=1, on_progress=messages.append)
        self.assertEqual(wave.points, 128)
        self.assertEqual(len(self.device.user_slot_contents(1)), 128)
        self.assertTrue(any("USER1 ready" in m for m in messages))

    def test_upload_does_not_enable_output(self):
        self.device.set_output(1, True)
        self.device.set_output(1, False)
        self.device.upload_waveform(define_sine(64), slot=2)
        self.assertFalse(self.device.read_output(1))
        self.assertFalse(self.device.read_output(2))

    def test_overwriting_a_slot_in_use_turns_that_output_off(self):
        """覆盖正在被通道使用的槽，必须先关掉那个通道的输出。"""
        self.device.upload_waveform(define_sine(64), slot=2)
        self.device.select_user_waveform(1, 2)
        self.device.set_output(1, True)
        self.assertTrue(self.device.read_output(1))

        self.device.upload_waveform(define_rect_pulse(64, 0.3), slot=2)
        self.assertFalse(
            self.device.read_output(1),
            "覆盖槽之前必须关掉引用它的通道输出")

    def test_slot_holders_reports_the_referencing_channels(self):
        self.device.upload_waveform(define_sine(32), slot=3)
        self.device.select_user_waveform(2, 3)
        self.assertEqual(self.device.user_slot_holders(3), [2])
        self.assertEqual(self.device.user_slot_holders(1), [])

    def test_select_requires_a_previous_upload(self):
        with self.assertRaises(AfgError):
            self.device.select_user_waveform(1, 4)

    def test_upload_failure_is_raised(self):
        self.device.fail_next = 1
        with self.assertRaises(AfgError):
            self.device.upload_waveform(define_sine(32), slot=1)

    def test_bad_slot_rejected(self):
        for slot in (0, 5, -1):
            with self.assertRaises(ValueError):
                self.device.upload_waveform(define_sine(32), slot=slot)

    def test_output_is_not_restored_after_upload(self):
        """上传结束后不能"顺手"把输出重新打开。"""
        self.device.upload_waveform(define_sine(32), slot=1)
        self.device.select_user_waveform(1, 1)
        self.device.set_output(1, True)
        self.device.upload_waveform(define_sine(32), slot=1)
        self.assertFalse(self.device.read_output(1))


# ----------------------------------------------------------------------
# 审查确认过的九个行为
# ----------------------------------------------------------------------
class DisconnectTests(unittest.TestCase):
    def test_close_turns_outputs_off_first(self):
        """断开之前必须把输出关掉 —— 只关通信会让仪器继续输出。"""
        device = PlaceholderAFG3102().connect()
        device.set_output(1, True)
        device.set_output(2, True)
        device.close()
        self.assertFalse(device.read_output(1))
        self.assertFalse(device.read_output(2))
        self.assertIsNone(device.close_note)

    def test_close_reports_when_it_cannot_zero(self):
        device = PlaceholderAFG3102().connect()
        device.set_output(1, True)
        device.fail_next = 3          # 两个 OFF + 确认都失败
        device.close()
        self.assertIsNotNone(device.close_note)
        self.assertIn("UNKNOWN", device.close_note)


class PhaseUnitTests(unittest.TestCase):
    def test_unitless_reply_is_radians(self):
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        afg.set_phase(1, 90.0)
        self.assertAlmostEqual(afg.read_phase_deg(1), 90.0, places=6)
        afg.close()

    def test_deg_suffix_is_degrees(self):
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        original = transport.resource.query

        def query(cmd):
            if "PHAS" in cmd.upper():
                return "45DEG"
            return original(cmd)

        transport.resource.query = query
        self.assertAlmostEqual(afg.read_phase_deg(1), 45.0, places=6)
        afg.close()


class AmplitudeUnitTests(unittest.TestCase):
    def test_square_rms_uses_two_not_two_root_two(self):
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        transport.resource.state[1]["func"] = "SQU"
        transport.resource.state[1]["unit"] = "VRMS"
        transport.resource.state[1]["vpp"] = 1.0
        self.assertAlmostEqual(afg.read_amplitude_vpp(1), 2.0, places=6)
        afg.close()

    def test_sine_rms_still_uses_two_root_two(self):
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        transport.resource.state[1]["func"] = "SIN"
        transport.resource.state[1]["unit"] = "VRMS"
        transport.resource.state[1]["vpp"] = 1.0
        self.assertAlmostEqual(afg.read_amplitude_vpp(1),
                               2.0 * math.sqrt(2.0), places=6)
        afg.close()

    def test_unknown_waveform_refuses_to_guess(self):
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        transport.resource.state[1]["func"] = "USER1"
        transport.resource.state[1]["unit"] = "VRMS"
        with self.assertRaises(AfgError):
            afg.read_amplitude_vpp(1)
        afg.close()


class OutputStateParsingTests(unittest.TestCase):
    def test_invalid_reply_is_unknown_not_off(self):
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        transport.resource.output_reply_override = "N/A"
        with self.assertRaises(AfgError) as ctx:
            afg.read_output(1)
        self.assertIn("UNKNOWN", str(ctx.exception))
        afg.close()

    def test_confirmed_off_requires_valid_replies(self):
        transport = FakeTransport()
        afg = AFG3102(transport).connect()
        transport.resource.output_reply_override = "N/A"
        with self.assertRaises(AfgError):
            afg.outputs_off_confirmed()
        afg.close()


class MinimalDependencyTests(unittest.TestCase):
    def test_devices_import_does_not_pull_numpy(self):
        """导入 core.devices 不能连带要求 numpy（Stage 的最小安装没有它）。"""
        import subprocess
        import sys
        root = str(Path(__file__).resolve().parent.parent)

        script = (
            "import sys, builtins\n"
            "real = builtins.__import__\n"
            "def guard(name, *a, **k):\n"
            "    if name.split('.')[0] == 'numpy':\n"
            "        raise ModuleNotFoundError('numpy blocked for this test')\n"
            "    return real(name, *a, **k)\n"
            "builtins.__import__ = guard\n"
            f"sys.path.insert(0, {root!r})\n"
            "import core.devices\n"
            "import core.afg3102\n"
            "print('numpy imported:', 'numpy' in sys.modules)\n"
        )
        result = subprocess.run([sys.executable, "-c", script],
                                capture_output=True, text=True, timeout=60)
        # core.afg3102 本身需要 numpy，所以那条导入会失败；
        # 这里只要求 core.devices 不需要它。
        script2 = (
            "import sys, builtins\n"
            "real = builtins.__import__\n"
            "def guard(name, *a, **k):\n"
            "    if name.split('.')[0] == 'numpy':\n"
            "        raise ModuleNotFoundError('numpy blocked')\n"
            "    return real(name, *a, **k)\n"
            "builtins.__import__ = guard\n"
            f"sys.path.insert(0, {root!r})\n"
            "import core.devices\n"
            "print('ok')\n"
        )
        result2 = subprocess.run([sys.executable, "-c", script2],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(
            result2.returncode, 0,
            f"core.devices must import without numpy: "
            f"{result2.stderr[-500:]}")
        self.assertIn("ok", result2.stdout)


# ----------------------------------------------------------------------
# 界面层的关断排队与 USER 波形
# ----------------------------------------------------------------------
class QueuedOffTests(unittest.TestCase):
    """排队关断：必须真的执行，且全关不能被单通道覆盖。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _page_with_device(self):
        from ui.pages.afg3102_page import Afg3102Page
        page = Afg3102Page()
        device = PlaceholderAFG3102().connect()
        page.selector._device = device
        page._on_connected(device)
        return page, device

    def _wait(self, predicate, timeout=10.0):
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    def test_queued_all_off_runs_when_the_busy_period_ends(self):
        page, device = self._page_with_device()
        try:
            device.set_output(1, True)
            device.set_output(2, True)
            page._busy = True                 # 假装上传进行中
            page.all_outputs_off()            # -> 排队
            self.assertTrue(device.read_output(1),
                            "排队期间不应该立刻动输出")
            page._finish_operation()          # 上传结束
            self.assertTrue(
                self._wait(lambda: not device.read_output(1)
                           and not device.read_output(2)),
                "排队中的 All Outputs OFF 在上传结束后没有执行")
        finally:
            page.cleanup()

    def test_all_off_wins_over_a_later_single_channel_request(self):
        page, device = self._page_with_device()
        try:
            device.set_output(1, True)
            device.set_output(2, True)
            page._busy = True
            page.all_outputs_off()            # 先
            page.set_output(1, False)         # 后 —— 不能压掉全关
            page._finish_operation()
            self.assertTrue(
                self._wait(lambda: not device.read_output(1)
                           and not device.read_output(2)),
                "后点的 CH1 OFF 覆盖了 All Outputs OFF，CH2 仍在输出")
        finally:
            page.cleanup()

    def test_single_channel_requests_merge(self):
        page, device = self._page_with_device()
        try:
            device.set_output(1, True)
            device.set_output(2, True)
            page._busy = True
            page.set_output(1, False)
            page.set_output(2, False)
            page._finish_operation()
            self.assertTrue(
                self._wait(lambda: not device.read_output(1)
                           and not device.read_output(2)),
                "两个单通道关断请求应合并执行")
        finally:
            page.cleanup()

    def test_cancel_button_stays_available_while_busy(self):
        page, _device = self._page_with_device()
        try:
            page.waveform_panel.set_busy(True)
            self.assertTrue(page.waveform_panel.cancel_btn.isEnabled(),
                            "Cancel 在忙的时候也应该能点")
            self.assertFalse(page.waveform_panel.upload_btn.isEnabled())
        finally:
            page.cleanup()


class UserWaveformApplyTests(unittest.TestCase):
    def test_set_waveform_accepts_user_slots(self):
        device = PlaceholderAFG3102().connect()
        for slot in (1, 2, 3, 4):
            device.set_waveform(1, f"USER{slot}")
            self.assertEqual(device.read_waveform(1), f"USER{slot}")

    def test_set_waveform_still_rejects_nonsense(self):
        device = PlaceholderAFG3102().connect()
        for bad in ("USER5", "USER0", "USERX", "TRIANGLE"):
            with self.assertRaises(ValueError):
                device.set_waveform(1, bad)

    def test_apply_keeps_a_user_waveform(self):
        """Apply 不能把 USER 波形改回内建波形。"""
        device = PlaceholderAFG3102().connect()
        device.upload_waveform(define_sine(64), slot=1)
        device.select_user_waveform(1, 1)
        state = device.read_channel_state(1)
        state.frequency_hz = 1234.0
        actual = device.apply_channel(1, state)
        self.assertEqual(actual.waveform, "USER1")
        self.assertAlmostEqual(actual.frequency_hz, 1234.0)

    def test_is_valid_waveform(self):
        from core.afg3102 import is_valid_waveform
        for good in ("SIN", "SQU", "RAMP", "PULS", "DC", "PRN",
                     "USER1", "USER4", "user2"):
            self.assertTrue(is_valid_waveform(good), good)
        for bad in ("USER5", "USER0", "TRIANGLE", ""):
            self.assertFalse(is_valid_waveform(bad), bad)


class CloseNoteTests(unittest.TestCase):
    def test_selector_surfaces_close_note(self):
        """断开时驱动报出的收尾失败要能让用户看到。"""
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        from ui.widgets.device_selector import DeviceSelector

        selector = DeviceSelector(kind="afg3102")
        reported: list[str] = []
        selector.failed.connect(reported.append)
        selector.log.connect(lambda _m: None)

        device = PlaceholderAFG3102().connect()
        device.set_output(1, True)
        device.fail_next = 3          # 关输出与确认都失败
        selector._device = device
        selector._on_disconnect()

        import time
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not reported:
            app.processEvents()
            time.sleep(0.005)
        self.assertTrue(reported, "close_note 没有被上报")
        self.assertIn("UNKNOWN", reported[0])


class RealCallbackPathTests(unittest.TestCase):
    """排队逻辑要走过真实的后台回调，而不是直接调收尾函数。

    审查用按钮操作链发现了两个只在真实回调路径上出现的问题：
    全关的成功/失败回调漏了排空，以及 select 的 on_failed 引用了未定义
    的名字。这里都走 DeviceTaskSession 的真实提交。
    """

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _page_with_device(self):
        from ui.pages.afg3102_page import Afg3102Page
        page = Afg3102Page()
        device = PlaceholderAFG3102().connect()
        page.selector._device = device
        page._on_connected(device)
        # _on_connected 会自动读回两个通道；等它结束再操作，否则
        # 后续请求会因为页面还忙而被拒绝。
        self._wait(lambda: not page._busy)
        return page, device

    def _wait(self, predicate, timeout=15.0):
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    def test_all_off_success_callback_drains_the_queue(self):
        """全关的成功回调必须排空 —— 它以前没走统一收尾。"""
        import threading
        page, device = self._page_with_device()
        try:
            device.set_output(1, True)
            device.set_output(2, True)

            gate = threading.Event()
            original = device.all_outputs_off

            def slow_off():
                gate.wait(5)
                return original()

            device.all_outputs_off = slow_off
            page.all_outputs_off()                  # 真实提交，卡在 gate
            self.assertTrue(self._wait(lambda: page._busy),
                            "全关操作没有进入忙碌状态")

            page.set_output(2, False)               # 忙碌期间排队
            gate.set()                              # 放行第一次
            self.assertTrue(
                self._wait(lambda: not page._busy),
                "全关操作没有结束")
            self.assertTrue(
                self._wait(lambda: not device.read_output(2)),
                "排队中的 CH2 OFF 没有在成功回调之后执行")
        finally:
            page.cleanup()

    def test_all_off_failure_callback_drains_the_queue(self):
        """全关的**失败**回调也要排空 —— 重试不能丢。"""
        import threading
        page, device = self._page_with_device()
        try:
            device.set_output(2, True)

            gate = threading.Event()
            original = device.all_outputs_off

            def failing_off():
                gate.wait(5)
                raise AfgError("simulated timeout during all-off")

            device.all_outputs_off = failing_off
            page.all_outputs_off()
            self.assertTrue(self._wait(lambda: page._busy))

            device.all_outputs_off = original
            page.set_output(2, False)               # 排队重试
            gate.set()
            self.assertTrue(self._wait(lambda: not page._busy))
            self.assertTrue(
                self._wait(lambda: not device.read_output(2)),
                "全关失败后，排队中的 CH2 OFF 没有执行")
        finally:
            page.cleanup()

    def test_select_user_waveform_submits_and_finishes(self):
        """Use on CH 不能再 NameError，也不能把页面卡在忙碌。"""
        page, device = self._page_with_device()
        try:
            device.upload_waveform(define_sine(32), slot=1)
            panel = page.waveform_panel
            page.select_user_waveform(1, 1, panel)
            self.assertTrue(
                self._wait(lambda: not page._busy),
                "Use on CH 之后页面卡在忙碌状态")
            self.assertEqual(device.read_waveform(1), "USER1")
        finally:
            page.cleanup()

    def test_select_user_waveform_failure_is_reported(self):
        page, device = self._page_with_device()
        try:
            panel = page.waveform_panel
            # 没上传过就直接选 USER4 -> 驱动抛错
            page.select_user_waveform(1, 4, panel)
            self.assertTrue(self._wait(lambda: not page._busy))
            self.assertIn("failed", panel.status.text().lower())
        finally:
            page.cleanup()


class DisconnectWarningRefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_warning_branch_still_emits_disconnected(self):
        """断开带警告时，控件也必须刷新、disconnected 必须发出。"""
        from ui.widgets.device_selector import DeviceSelector
        selector = DeviceSelector(kind="afg3102")
        disconnected: list[bool] = []
        warnings: list[str] = []
        selector.disconnected.connect(lambda: disconnected.append(True))
        selector.failed.connect(warnings.append)

        device = PlaceholderAFG3102().connect()
        device.set_output(1, True)
        device.fail_next = 3          # 关输出与确认都失败
        selector._device = device
        selector._on_disconnect()

        import time
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not disconnected:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertTrue(disconnected, "警告分支没有发出 disconnected")
        self.assertTrue(warnings, "警告没有上报")
        self.assertIsNone(selector.device, "设备应该已经解绑")
        self.assertFalse(selector.connect_btn.isEnabled()
                         and selector._busy,
                         "控件不应停在忙碌状态")
