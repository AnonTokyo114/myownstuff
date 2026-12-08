"""Tektronix AFG3102 双通道任意函数发生器的驱动层。

**不含 Qt**，独立于 GUI，便于以后被 Experiment 直接调用。

连接方式统一走 VISA：LAN / USB / GPIB 都是同一个资源地址字符串，
驱动本身不维护三套 SCPI 实现。

与原脚本（用户提供的 303 行 ``AFG3102Device``）相比，这里刻意去掉了
它的这些行为：

  * 构造即连接 —— 现在 ``__init__`` 只保存配置，``connect()`` 才开会话。
  * 通信异常被 print 掉 —— 现在抛出带上下文的 :class:`AfgError`，
    调用方无法在失败后继续"设置成功→打开输出"。
  * ``verify=True`` 只比较点数 —— 第二阶段的上传会逐点比对内容。
  * 非有限数据 — 归一化前就拒绝 NaN / Inf。

两侧通道共享一台仪器，所以所有 I/O 由一把设备级锁串行化：两个通道
的命令不会交错，共享的 EMEM / USER 存储操作也在同一把锁里。

单位约定：幅度一律 **Vpp**（发命令时显式带 ``VPP``），偏置是 **V**，
相位对外是 **度**。``OUTP<n>:IMP`` 设置的是**负载设置**（用于幅度/偏置
换算），不是仪器内部物理输出阻抗；物理阻抗固定 50 Ω。
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field

import numpy as np

from core.transport import Transport, TransportError

#: 支持的波形助记符（SCPI）
WAVEFORMS = ("SIN", "SQU", "RAMP", "PULS", "DC", "PRN")

#: 面板显示名 -> SCPI 助记符
WAVEFORM_LABELS = {
    "Sine": "SIN",
    "Square": "SQU",
    "Ramp": "RAMP",
    "Pulse": "PULS",
    "DC": "DC",
    "Noise": "PRN",
}

#: High Z 的负载设置。仪器接受 INF / MAX，查询通常返回 9.9E+37 或 MAX。
HIGH_Z = None

#: 认得的型号前缀。AFG3102C / AFG31000 等规格不同，不在这里冒充支持。
KNOWN_MODELS = ("AFG3102", "AFG3101", "AFG3022", "AFG3021", "AFG3252", "AFG3251")

#: 仪器错误队列最多读这么多条，不用 while True
MAX_ERROR_READS = 32

#: 编辑内存支持的点数范围（AFG3000 编程手册）
MIN_WAVEFORM_POINTS = 2
MAX_WAVEFORM_POINTS = 131_072

#: DAC 编码范围。**采用手册上传示例的 0..16382**，不是 14 bit 的
#: 0..16383 —— 手册示例如此，且实机会拒绝越界值。不要凭"14 bit"
#: 就推断所有编码可用。
DAC_MIN = 0
DAC_MAX = 16_382

#: USER 存储槽的数量（USER1..USER4）
USER_SLOTS = (1, 2, 3, 4)

#: 模板种类（给界面用的稳定 key）
TEMPLATES = ("sine", "sine_noise", "step", "rect_pulse", "pulse_sequence")


def is_valid_waveform(shape: str) -> bool:
    """内建波形助记符或已上传的 ``USER1``..``USER4``。"""
    shape = str(shape).strip().upper()
    if shape in WAVEFORMS:
        return True
    if shape.startswith("USER") and shape[4:].isdigit():
        return int(shape[4:]) in USER_SLOTS
    return False


class AfgError(RuntimeError):
    """AFG 通信或设置失败。调用方必须处理，不能当作成功继续。"""


@dataclass
class ChannelState:
    """一个通道的完整状态（读回值，不是请求值）。"""

    channel: int
    waveform: str = "SIN"
    frequency_hz: float = 1000.0
    amplitude_vpp: float = 1.0
    offset_v: float = 0.0
    #: 负载设置（Ω）；HIGH_Z 表示无限阻抗/High Z
    load_ohm: float | None = 50.0
    phase_deg: float = 0.0
    output_on: bool = False

    @property
    def load_label(self) -> str:
        return "High Z" if self.load_ohm is None else f"{self.load_ohm:g} Ω"


@dataclass
class WaveformData:
    """归一化后准备上传的波形（第二阶段用）。"""

    dac: list[int]
    points: int
    #: 归一化前的峰值；电压标定路径没有这个概念，为 None
    peak: float | None
    scale: float
    warnings: list[str] = field(default_factory=list)


# ----------------------------------------------------------------------
# 波形处理（纯数组，不碰仪器）
# ----------------------------------------------------------------------
def check_waveform(samples) -> np.ndarray:
    """把输入变成**可上传的一维浮点数组**，不合法就抛 ValueError。

    拒绝：多维、长度越界、含 NaN/Inf、常量（peak 为 0，归一化没有意义）。
    """
    try:
        array = np.asarray(samples, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Waveform is not numeric: {exc}") from exc
    if array.ndim != 1:
        raise ValueError(
            f"Waveform must be one-dimensional, got shape {array.shape}")
    if not (MIN_WAVEFORM_POINTS <= array.size <= MAX_WAVEFORM_POINTS):
        raise ValueError(
            f"Waveform must have {MIN_WAVEFORM_POINTS}.."
            f"{MAX_WAVEFORM_POINTS} points, got {array.size}")
    if not np.all(np.isfinite(array)):
        bad = int(np.sum(~np.isfinite(array)))
        raise ValueError(
            f"Waveform contains {bad} non-finite value(s) (NaN or Inf).")
    peak = float(np.max(np.abs(array)))
    if peak <= 0.0:
        raise ValueError("Waveform is constant zero; nothing to upload.")
    return array


def normalise_waveform(samples, *, dac_max: int = DAC_MAX) -> WaveformData:
    """检查并归一化成一串 DAC 码。

    归一化约定：按**峰值**缩放到 ±1，再线性映射到 ``[0, dac_max]``。
    峰值本身和所用比例都留在返回值里 —— 上传的幅度由仪器的 Vpp 设置
    决定，归一化只消除波形自身的尺度，不改变它的形状。
    """
    array = check_waveform(samples)
    peak = float(np.max(np.abs(array)))
    normalised = array / peak
    dac = np.rint((normalised + 1.0) * (dac_max / 2.0))
    dac = np.clip(dac, DAC_MIN, dac_max).astype(np.int64)
    return WaveformData(dac=[int(v) for v in dac], points=int(dac.size),
                        peak=peak, scale=dac_max / 2.0)


def template_times(points: int, frequency_hz: float) -> np.ndarray:
    """一个周期的时间网格。

    一个周期用 N 个离散样本、重复频率 f 时，间隔是 ``1 / (N * f)``。
    这是**模板的时间语义**，不等于仪器 DAC 的实际采样时钟。
    """
    if points < MIN_WAVEFORM_POINTS:
        raise ValueError("points must be at least 2")
    freq = _finite(frequency_hz, "Frequency")
    if freq <= 0:
        raise ValueError("Frequency must be positive")
    return np.arange(points, dtype=float) / (points * freq)


def quantise_seconds(seconds: float, points: int,
                     frequency_hz: float) -> tuple[int, float]:
    """把一段时长换算成样本数，并返回**量化后**的实际时长（秒）。"""
    value = _finite(seconds, "Duration")
    grid = template_times(points, frequency_hz)
    step = float(grid[1] - grid[0])
    count = int(round(value / step))
    return count, count * step


def define_sine(points: int = 1000) -> np.ndarray:
    """一个周期的正弦，峰值 ±1。"""
    t = np.linspace(0.0, 2.0 * np.pi, points, endpoint=False)
    return np.sin(t)


def define_sine_noise(points: int = 8192, noise_std: float = 0.2,
                      seed: int | None = None) -> np.ndarray:
    """一个周期的正弦 + 高斯白噪声，按峰值归一化到 1。"""
    if noise_std < 0:
        raise ValueError("noise_std must be >= 0")
    rng = np.random.default_rng(seed)
    t = np.linspace(0.0, 2.0 * np.pi, points, endpoint=False)
    noisy = np.sin(t) + noise_std * rng.standard_normal(points)
    peak = float(np.max(np.abs(noisy))) or 1.0
    return noisy / peak


def define_step(points: int = 1000, rise_frac: float = 0.05,
                low: float = -1.0, high: float = 1.0) -> np.ndarray:
    """**一个周期**的阶跃：先在 ``rise_frac`` 内线性上升，然后保持高位。

    注意：这是按周期重复输出的一段数据。重复播放时**周期边界会跳回
    起始低值**，所以它不是"只跳一次"的单次阶跃，界面上不要那样标。
    """
    if not (0.0 <= rise_frac <= 1.0):
        raise ValueError("rise_frac must be between 0 and 1")
    rise_points = max(1, int(points * rise_frac))
    steady_points = points - rise_points
    rise = np.linspace(low, high, rise_points, endpoint=False)
    return np.concatenate([rise, np.full(steady_points, high, dtype=float)])


def define_rect_pulse(points: int = 1000, duty: float = 0.5,
                      low: float = -1.0, high: float = 1.0) -> np.ndarray:
    """一个周期的矩形脉冲，占空比精确到样本。

    ``duty`` 在 (0, 1) 之间。**不允许 0 或 1** —— 原脚本用
    ``max(1, ...)`` 把 duty=0 也变成一个高电平点，等于静默改了请求。
    """
    if not (0.0 < duty < 1.0):
        raise ValueError(
            f"duty must be strictly between 0 and 1, got {duty!r} "
            f"(a 0% or 100% pulse is not a pulse)")
    high_points = max(1, int(round(points * duty)))
    high_points = min(high_points, points - 1)
    low_points = points - high_points
    return np.concatenate([np.full(high_points, high, dtype=float),
                           np.full(low_points, low, dtype=float)])


def define_pulse_sequence(points: int = 10000, frequency_hz: float = 1000.0,
                          pulses: list | None = None,
                          low: float = -1.0,
                          high: float = 1.0) -> np.ndarray:
    """在一个周期内按时间窗口画若干高电平脉冲。

    ``pulses`` 是 ``[(start_s, width_s, level), ...]``。重叠的窗口取
    后写的那个；超出周期的部分被裁掉。返回**一个周期**的数据。
    """
    grid = template_times(points, frequency_hz)
    period = float(grid[0] + points * (grid[1] - grid[0])) if points > 1 else 0.0
    waveform = np.full(points, low, dtype=float)
    for start, width, level in pulses or []:
        start = _finite(start, "Pulse start")
        width = _finite(width, "Pulse width")
        if width <= 0:
            raise ValueError("Pulse width must be positive")
        mask = (grid >= start) & (grid < start + width)
        waveform[mask] = float(level)
    return waveform


# ----------------------------------------------------------------------
def _check_channel(channel: int) -> int:
    if channel not in (1, 2):
        raise ValueError(f"Channel must be 1 or 2, got {channel!r}")
    return channel


def _finite(value: float, what: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{what} must be a number, got {value!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{what} must be finite, got {value!r}")
    return number


class AFG3102:
    """一台 AFG3102 的两个通道。

    公开方法：``connect`` / ``close`` / ``describe`` / 各 ``set_*`` /
    ``read_channel_state`` / ``read_output`` / ``apply_channel`` /
    ``all_outputs_off`` / ``check_error`` / ``clear_error_queue``。
    """

    def __init__(self, transport: Transport, *,
                 timeout_ms: int = 5000) -> None:
        self.transport = transport
        self.timeout_ms = int(timeout_ms)
        self.idn = ""
        self.model = ""
        self.firmware = ""
        self.serial = ""
        self._lock = threading.RLock()
        self._connected = False

    # ---- 连接 --------------------------------------------------------
    def connect(self) -> "AFG3102":
        """打开会话、读 ``*IDN?``、核对型号，并读取两个通道的现有状态。

        **不发 ``*RST``**，也不打开输出 —— 仪器保持我们接手时的样子。
        """
        with self._lock:
            if self._connected:
                return self
            try:
                if not self.transport.is_open:
                    self.transport.open()
            except TransportError as exc:
                raise AfgError(f"Could not open AFG3102: {exc}") from exc

            try:
                configure = getattr(self.transport, "configure_scpi", None)
                if callable(configure):
                    # 原脚本用 \n 读写；先用它，实机核对后可改。
                    configure(read_termination="\n",
                              write_termination="\n")
                self.transport.set_timeout(self.timeout_ms / 1000.0)
                self.idn = self._query("*IDN?")
                self._parse_idn(self.idn)
                self._write("*CLS")
            except Exception:
                self.close()
                raise
            self._connected = True
            return self

    def _parse_idn(self, idn: str) -> None:
        """``TEKTRONIX,AFG3102,<serial>,<firmware>`` 这种格式。"""
        parts = [p.strip() for p in idn.split(",")]
        if len(parts) < 4:
            raise AfgError(f"Unrecognised *IDN? reply: {idn!r}")
        vendor, model, serial, firmware = parts[0], parts[1], parts[2], parts[3]
        if "TEKTRONIX" not in vendor.upper() and "TEK" not in vendor.upper():
            raise AfgError(
                f"{idn!r} is not a Tektronix instrument. "
                f"Check the VISA resource address.")
        if not any(model.upper().startswith(k) for k in KNOWN_MODELS):
            raise AfgError(
                f"Unsupported model {model!r}. This driver is written for "
                f"AFG3102-class generators ({', '.join(KNOWN_MODELS)}). "
                f"Other models need their own capability profile.")
        self.model, self.serial, self.firmware = model, serial, firmware

    def close(self) -> None:
        """先关两个通道的输出，再关**本驱动**的 transport。

        只关通信资源是不够的：断开之后仪器仍按最后的设置持续输出，
        而界面已经不再控制它。所以这里在会话还在的时候先发 OFF。

        关输出失败**不会**阻止关闭（通信可能已经坏了），但也不会被
        当成成功 —— 记在 :attr:`close_note` 里供界面显示 UNKNOWN。
        不碰共享的 ``ResourceManager``。
        """
        self.close_note = None
        if self._connected:
            try:
                self.all_outputs_off()
                if not self.outputs_off_confirmed():
                    self.close_note = (
                        "Outputs were told to turn off but the instrument "
                        "did not confirm it; the output state is UNKNOWN.")
            except Exception as exc:                 # noqa: BLE001
                self.close_note = (
                    f"Could not turn the outputs off before disconnecting: "
                    f"{exc}. The output state is UNKNOWN.")
        self._connected = False
        try:
            self.transport.close()
        except Exception:                            # noqa: BLE001
            pass

    @property
    def is_open(self) -> bool:
        return self._connected

    def describe(self) -> str:
        if not self._connected:
            return type(self).__name__
        return (f"{self.model}  S/N {self.serial}  fw {self.firmware}")

    # ---- 底层 SCPI ---------------------------------------------------
    def _query(self, command: str) -> str:
        with self._lock:
            try:
                query = getattr(self.transport, "query_text", None)
                if callable(query):
                    return query(command).strip()
                self.transport.write((command + "\n").encode("ascii"))
                raw = self.transport.read_until(b"\n")
            except Exception as exc:                 # noqa: BLE001
                raise AfgError(f"{command} failed: {exc}") from exc
            return raw.decode("ascii", errors="replace").strip()

    def _write(self, command: str) -> None:
        with self._lock:
            try:
                write = getattr(self.transport, "write_text", None)
                if callable(write):
                    write(command)
                else:
                    self.transport.write((command + "\n").encode("ascii"))
            except Exception as exc:                 # noqa: BLE001
                raise AfgError(f"{command} failed: {exc}") from exc

    def _query_float(self, command: str) -> float:
        text = self._query(command)
        try:
            return float(text)
        except ValueError as exc:
            raise AfgError(f"{command} returned a non-number: {text!r}") from exc

    # ---- 错误队列 ----------------------------------------------------
    def check_error(self) -> list[str]:
        """读空错误队列，返回非零条目。

        按**数值错误码**判断，不依赖 "No error" 文本；读取次数有上限。
        """
        errors: list[str] = []
        for _ in range(MAX_ERROR_READS):
            text = self._query("SYST:ERR?")
            head, _, tail = text.partition(",")
            try:
                code = int(float(head.strip()))
            except ValueError:
                errors.append(f"unparsable SYST:ERR? reply: {text!r}")
                break
            if code == 0:
                break
            errors.append(tail.strip().strip('"') or text)
        return errors

    def clear_error_queue(self) -> None:
        self.check_error()

    # ---- 设置 --------------------------------------------------------
    def set_waveform(self, channel: int, shape: str) -> None:
        """设置波形。除了内建波形，也接受已上传的 ``USER1``..``USER4``。

        Apply 路径会把面板上显示着的波形原样写回去；如果面板显示的是
        USER1 而这里拒绝它，改频率这种操作就会整组失败。
        """
        channel = _check_channel(channel)
        shape = str(shape).strip().upper()
        if not is_valid_waveform(shape):
            raise ValueError(
                f"Unsupported waveform {shape!r}; use one of {WAVEFORMS} "
                f"or USER1..USER4")
        with self._lock:
            self._write(f"SOUR{channel}:FUNC {shape}")

    def set_frequency(self, channel: int, frequency_hz: float) -> None:
        channel = _check_channel(channel)
        value = _finite(frequency_hz, "Frequency")
        if value <= 0:
            raise ValueError(f"Frequency must be positive, got {value!r}")
        with self._lock:
            self._write(f"SOUR{channel}:FREQ {value:.10g}")

    def set_amplitude_vpp(self, channel: int, amplitude_vpp: float) -> None:
        """设幅度。先确认 ``VOLT:UNIT`` 是 VPP，再写带单位的数值。"""
        channel = _check_channel(channel)
        value = _finite(amplitude_vpp, "Amplitude")
        if value < 0:
            raise ValueError(f"Amplitude must be >= 0, got {value!r}")
        with self._lock:
            self._write(f"SOUR{channel}:VOLT:UNIT VPP")
            self._write(f"SOUR{channel}:VOLT:AMPL {value:.10g}VPP")

    def set_offset(self, channel: int, offset_v: float) -> None:
        channel = _check_channel(channel)
        value = _finite(offset_v, "Offset")
        with self._lock:
            self._write(f"SOUR{channel}:VOLT:OFFS {value:.10g}")

    def set_load(self, channel: int, load_ohm: float | None) -> None:
        """设置**负载设置**（用于幅度换算），不是物理输出阻抗。

        ``None`` = High Z。High Z 发 ``INF``，与数值 ``MAX`` 不是一回事。
        """
        channel = _check_channel(channel)
        with self._lock:
            if load_ohm is None:
                self._write(f"OUTP{channel}:IMP INF")
                return
            value = _finite(load_ohm, "Load")
            if not (1.0 <= value <= 10000.0):
                raise ValueError(
                    f"Load must be 1..10000 Ω or High Z, got {value!r}")
            self._write(f"OUTP{channel}:IMP {value:.10g}")

    def set_phase(self, channel: int, phase_deg: float) -> None:
        """设相位。对外单位是**度**，命令里显式带 ``DEG``。

        只对支持相位调整的波形有意义；DC / Noise / Pulse 不接受，
        调用方应当先检查波形再调用。
        """
        channel = _check_channel(channel)
        value = _finite(phase_deg, "Phase")
        with self._lock:
            self._write(f"SOUR{channel}:PHAS:ADJ {value:.10g}DEG")

    def set_output(self, channel: int, enabled: bool) -> None:
        channel = _check_channel(channel)
        with self._lock:
            self._write(f"OUTP{channel}:STAT {'ON' if enabled else 'OFF'}")

    # ---- 回读 --------------------------------------------------------
    def read_waveform(self, channel: int) -> str:
        """Return a canonical waveform name, including legacy slot-1 replies.

        An AFG3102 in the lab returns ``USER`` for slot 1. The SCPI spelling
        is ``USER[1]``; keep the rest of the application on ``USER1`` so
        read-modify-apply and slot-occupancy checks both work. Only this exact
        alias is normalized: USER2..USER4 and unknown replies stay distinct.
        """
        channel = _check_channel(channel)
        shape = self._query(f"SOUR{channel}:FUNC?").strip().upper()
        return "USER1" if shape == "USER" else shape

    def read_frequency(self, channel: int) -> float:
        channel = _check_channel(channel)
        return self._query_float(f"SOUR{channel}:FREQ?")

    #: 峰均比：Vpp = factor × Vrms，**取决于波形**
    _VRMS_TO_VPP = {
        "SIN": 2.0 * math.sqrt(2.0),      # 正弦：2√2
        "SQU": 2.0,                        # 方波（零均值）：2
        "RAMP": 2.0 * math.sqrt(3.0),      # 三角/斜坡：2√3
    }

    def read_amplitude_vpp(self, channel: int) -> float:
        """读幅度（Vpp）。

        先读 ``VOLT:UNIT?`` 确认单位 —— 只给设置命令加 ``VPP`` **不能**
        保证之后的无单位查询一定返回 Vpp，所以这里不假设。

        VRMS 换算**按波形**取峰均比：把正弦的 2√2 套到方波上会把
        1 Vrms 报成 2.83 Vpp，而零均值方波实际是 2 Vpp。
        不认识的波形宁可报错，也不猜一个系数。
        """
        channel = _check_channel(channel)
        with self._lock:
            unit = self._query(f"SOUR{channel}:VOLT:UNIT?").upper()
            value = self._query_float(f"SOUR{channel}:VOLT:AMPL?")
            if "VPP" in unit:
                return value
            if "DBM" in unit:
                raise AfgError(
                    f"CH{channel} amplitude is in dBm; set VOLT:UNIT VPP "
                    f"first")
            if "VRMS" not in unit:
                raise AfgError(
                    f"Unknown amplitude unit {unit!r} on CH{channel}")
            waveform = self._query(
                f"SOUR{channel}:FUNC?").strip().upper()
        factor = self._VRMS_TO_VPP.get(waveform)
        if factor is None:
            raise AfgError(
                f"CH{channel} reports amplitude in Vrms with waveform "
                f"{waveform!r}; the Vpp conversion depends on the waveform "
                f"and is not known for this one. Set VOLT:UNIT VPP to read "
                f"Vpp directly.")
        return value * factor

    def read_offset(self, channel: int) -> float:
        channel = _check_channel(channel)
        return self._query_float(f"SOUR{channel}:VOLT:OFFS?")

    def read_load(self, channel: int) -> float | None:
        """读负载设置。High Z 的返回值按其**数值大小**识别，不靠文本。"""
        channel = _check_channel(channel)
        text = self._query(f"OUTP{channel}:IMP?").strip().upper()
        if text in ("INF", "MAX"):
            return None
        try:
            value = float(text)
        except ValueError as exc:
            raise AfgError(
                f"OUTP{channel}:IMP? returned {text!r}") from exc
        # 手册里无限阻抗会以 9.9E+37 这类大数返回
        if value >= 1e30 or value > 10000.0:
            return None
        return value

    def read_phase_deg(self, channel: int) -> float:
        """读相位并换成**度**。

        手册规定 ``SOUR<n>:PHAS:ADJ?`` 的**无单位回复是弧度** —— 只有
        明确带 ``DEG`` 后缀时才是度。设进去 90DEG、查回来
        1.570796… 是正常的，不能把它当成 1.57 度。
        """
        channel = _check_channel(channel)
        text = self._query(f"SOUR{channel}:PHAS:ADJ?").strip()
        upper = text.upper()
        if upper.endswith("DEG"):
            return float(upper[:-3].strip() or "0")
        if upper.endswith("RAD"):
            return float(upper[:-3].strip() or "0") * 180.0 / math.pi
        # 无单位：弧度
        return float(text or "0") * 180.0 / math.pi

    def read_output(self, channel: int) -> bool:
        """读输出开关。

        **严格解析**：只接受手册里的合法值。``N/A`` 或别的任何回包都
        不能当成 OFF —— 那会让界面在仪器状态未知时显示"已关闭"。
        """
        channel = _check_channel(channel)
        text = self._query(f"OUTP{channel}:STAT?").strip().upper()
        if text in ("ON", "1"):
            return True
        if text in ("OFF", "0"):
            return False
        raise AfgError(
            f"OUTP{channel}:STAT? returned {text!r}, which is not a valid "
            f"output state; the state is UNKNOWN")

    def read_channel_state(self, channel: int) -> ChannelState:
        """一次读全一个通道。每个查询独立失败都会抛异常。"""
        channel = _check_channel(channel)
        with self._lock:
            state = ChannelState(channel=channel)
            state.waveform = self.read_waveform(channel)
            state.frequency_hz = self.read_frequency(channel)
            state.amplitude_vpp = self.read_amplitude_vpp(channel)
            state.offset_v = self.read_offset(channel)
            state.load_ohm = self.read_load(channel)
            state.output_on = self.read_output(channel)
            try:
                state.phase_deg = self.read_phase_deg(channel)
            except AfgError:
                # 某些波形下相位查询会被拒绝；不影响其余状态
                state.phase_deg = 0.0
            return state

    # ---- 复合操作 ----------------------------------------------------
    def apply_channel(self, channel: int, state: ChannelState) -> ChannelState:
        """按固定顺序设置一组参数，然后**回读**并返回实际状态。

        设置顺序是有意选的：先波形，再频率，再幅度/偏置/负载，最后相位。
        幅度与偏置受负载设置影响，所以负载要在它们之前。

        **不打开输出** —— 开启是独立的显式动作。
        """
        channel = _check_channel(channel)
        with self._lock:
            self.set_waveform(channel, state.waveform)
            self.set_frequency(channel, state.frequency_hz)
            self.set_load(channel, state.load_ohm)
            self.set_amplitude_vpp(channel, state.amplitude_vpp)
            self.set_offset(channel, state.offset_v)
            if state.waveform not in ("DC", "PRN", "PULS"):
                self.set_phase(channel, state.phase_deg)
            errors = self.check_error()
            if errors:
                raise AfgError(
                    f"CH{channel} apply reported errors: {'; '.join(errors)}")
            return self.read_channel_state(channel)

    def all_outputs_off(self) -> None:
        """两个通道一起关。串行执行，失败抛异常。"""
        with self._lock:
            first_error: Exception | None = None
            for channel in (1, 2):
                try:
                    self.set_output(channel, False)
                except Exception as exc:             # noqa: BLE001
                    if first_error is None:
                        first_error = exc
            if first_error is not None:
                raise AfgError(f"All Outputs OFF failed: {first_error}")

    def outputs_off_confirmed(self) -> bool:
        """确认两个通道都真的关了 —— 用于"已确认关闭"和 UNKNOWN 的区分。"""
        with self._lock:
            return not self.read_output(1) and not self.read_output(2)

    # ---- 任意波形 ----------------------------------------------------
    def wait_complete(self, timeout_s: float = 10.0) -> None:
        """用 ``*OPC?`` 等到前面的操作真正结束。

        比固定 sleep 可靠：仪器什么时候做完由它自己回答。
        """
        with self._lock:
            previous = None
            try:
                previous = self.timeout_ms
                self.transport.set_timeout(timeout_s)
                self._query("*OPC?")
            finally:
                if previous is not None:
                    self.transport.set_timeout(previous / 1000.0)

    def user_slot_holders(self, slot: int) -> list[int]:
        """哪些通道当前选中的就是 USER<slot>。"""
        if slot not in USER_SLOTS:
            raise ValueError(f"USER slot must be one of {USER_SLOTS}")
        target = f"USER{slot}"
        holders = []
        with self._lock:
            for channel in (1, 2):
                try:
                    if self.read_waveform(channel) == target:
                        holders.append(channel)
                except AfgError as exc:
                    # 占用状态**未知**时不能继续：跳过这一路会让上传
                    # 覆盖一个可能正在被它使用的槽。
                    raise AfgError(
                        f"Could not read CH{channel}'s waveform, so its "
                        f"use of USER{slot} is unknown; refusing to "
                        f"overwrite that slot: {exc}") from exc
        return holders

    def upload_waveform(self, samples, *, slot: int = 1,
                        verify: bool = True,
                        on_progress=None) -> WaveformData:
        """把一维数组**按峰值归一化**后上传。

        这是模板 / CSV / NPY 的路径：数组只表达形状，幅度由仪器的 Vpp
        设置决定。

        **不打开输出** —— 选择波形、应用参数之后由调用方显式开启。
        """
        wave = normalise_waveform(samples)
        return self._upload_transaction(
            wave, slot=slot, verify=verify, on_progress=on_progress)

    def upload_calibrated(self, built, *, slot: int = 1,
                          verify: bool = True,
                          on_progress=None) -> WaveformData:
        """上传**已按电压标定**的数据，**不再按峰值归一化**。

        ``built`` 是 ``core.afg_waveform.BuiltWaveform``：它的 DAC 码来自
        "按定义电压范围映射"，所以上传后重建出来的电压就是用户填的值。

        Ramp 的终点可能落在采样数组之外、段间也可能有跳变，因此数组
        未必达到 ±1。再除以峰值会把用户的电平改掉 —— 这条路径不做。

        事务与 ``upload_waveform`` 完全一样（关输出 → 上传 → 回读 →
        复制 → 查错），只是不经过归一化。
        """
        dac = [int(value) for value in built.dac]
        if not dac:
            raise ValueError("The waveform has no points to upload.")
        wave = WaveformData(dac=dac, points=len(dac), peak=None,
                            scale=DAC_MAX / 2.0)
        return self._upload_transaction(
            wave, slot=slot, verify=verify, on_progress=on_progress)

    def _upload_transaction(self, wave: WaveformData, *, slot: int,
                            verify: bool,
                            on_progress=None) -> WaveformData:
        """真正的事务：校验槽、关占用通道、上传、回读、复制。

        两条上传路径共用它，所以验证逻辑不会分叉。
        """
        if slot not in USER_SLOTS:
            raise ValueError(f"USER slot must be one of {USER_SLOTS}")
        progress = on_progress or (lambda _m: None)

        with self._lock:
            holders = self.user_slot_holders(slot)
            if holders:
                progress(f"USER{slot} is in use by CH"
                         f"{', CH'.join(str(c) for c in holders)}; "
                         f"switching those outputs off first")
                # **逐个确认真的关了**：只发 OFF 命令不够 —— 回读仍为 ON
                # 时覆盖这个槽就等于在不知道实际输出的情况下改动它。
                for channel in holders:
                    self.set_output(channel, False)
                    if self.read_output(channel):
                        raise AfgError(
                            f"CH{channel} is using USER{slot} and did not "
                            f"turn off; refusing to overwrite that slot.")

            progress(f"Uploading {wave.points} points to EMEM…")
            self._upload_binary(wave.dac)
            self.wait_complete()
            errors = self.check_error()
            if errors:
                raise AfgError(
                    f"Upload reported errors: {'; '.join(errors)}")

            if verify:
                progress("Reading back EMEM for verification…")
                readback = self._readback_binary()
                if len(readback) != wave.points:
                    raise AfgError(
                        f"Readback length mismatch: sent {wave.points}, "
                        f"got {len(readback)}")
                if list(readback) != wave.dac:
                    differing = sum(
                        1 for a, b in zip(readback, wave.dac) if a != b)
                    raise AfgError(
                        f"Readback content mismatch: {differing} of "
                        f"{wave.points} points differ")

            progress(f"Copying EMEM to USER{slot}…")
            self._write(f"DATA:COPY USER{slot},EMEMory")
            self.wait_complete()
            errors = self.check_error()
            if errors:
                raise AfgError(
                    f"DATA:COPY reported errors: {'; '.join(errors)}")
            progress(f"USER{slot} ready ({wave.points} points)")
            return wave

    def _upload_binary(self, dac: list[int]) -> None:
        writer = getattr(self.transport, "write_binary_values", None)
        if not callable(writer):
            raise AfgError(
                "This transport cannot send binary blocks; "
                "arbitrary waveform upload needs a VISA transport")
        try:
            writer("DATA:DATA EMEMory,", dac,
                   datatype="H", is_big_endian=True)
        except Exception as exc:                     # noqa: BLE001
            raise AfgError(f"Binary upload failed: {exc}") from exc

    def _readback_binary(self) -> list[int]:
        reader = getattr(self.transport, "query_binary_values", None)
        if not callable(reader):
            raise AfgError(
                "This transport cannot read binary blocks; "
                "arbitrary waveform verification needs a VISA transport")
        try:
            values = reader("DATA:DATA? EMEMory",
                            datatype="H", is_big_endian=True)
        except Exception as exc:                     # noqa: BLE001
            raise AfgError(f"Binary readback failed: {exc}") from exc
        return [int(v) for v in values]

    def select_user_waveform(self, channel: int, slot: int) -> None:
        """让一个通道输出 USER<slot>。不打开输出。"""
        channel = _check_channel(channel)
        if slot not in USER_SLOTS:
            raise ValueError(f"USER slot must be one of {USER_SLOTS}")
        with self._lock:
            self._write(f"SOUR{channel}:FUNC:SHAP USER{slot}")
            errors = self.check_error()
            if errors:
                raise AfgError(
                    f"Selecting USER{slot} on CH{channel} reported: "
                    f"{'; '.join(errors)}")


# ----------------------------------------------------------------------
class PlaceholderAFG3102:
    """没有硬件时的替身。**同样的方法、同样的返回值**，不碰真实仪器。

    状态存在内存里，``connect()`` 永远成功，``*IDN?`` 返回一个合法的
    Tektronix 标识，便于在没有 AFG 的机器上把整个界面流程走一遍。

    它**不假装**是真实测量：``describe()`` 明确写着 simulated。
    """

    def __init__(self, *, timeout_ms: int = 5000) -> None:
        self.timeout_ms = int(timeout_ms)
        self.idn = "TEKTRONIX,AFG3102,SIM0001,3.0.0"
        self.model = "AFG3102"
        self.firmware = "3.0.0"
        self.serial = "SIM0001"
        self._lock = threading.RLock()
        self._connected = False
        self._states = {1: ChannelState(channel=1), 2: ChannelState(channel=2)}
        #: 模拟的 EMEM 与 USER1..4
        self._emem: list[int] = []
        self._user_slots: dict[int, list[int]] = {}
        #: 让测试可以注入通信失败
        self.fail_next = 0
        self.closed = False
        self.close_note: str | None = None

    def connect(self) -> "PlaceholderAFG3102":
        self._connected = True
        self.closed = False
        return self

    def close(self) -> None:
        self.close_note = None
        if self._connected:
            try:
                self.all_outputs_off()
            except Exception as exc:                 # noqa: BLE001
                self.close_note = (
                    f"Could not turn outputs off before disconnecting: "
                    f"{exc}. The output state is UNKNOWN.")
        self._connected = False
        self.closed = True

    @property
    def is_open(self) -> bool:
        return self._connected

    def describe(self) -> str:
        return "AFG3102 (simulated)  S/N SIM0001  fw 3.0.0"

    def _tick(self, command: str) -> None:
        if self.fail_next > 0:
            self.fail_next -= 1
            raise AfgError(f"{command} failed: simulated communication error")

    def _state(self, channel: int) -> ChannelState:
        return self._states[_check_channel(channel)]

    # ---- 设置 --------------------------------------------------------
    def set_waveform(self, channel: int, shape: str) -> None:
        shape = str(shape).strip().upper()
        if not is_valid_waveform(shape):
            raise ValueError(f"Unsupported waveform {shape!r}")
        self._tick("FUNC")
        self._state(channel).waveform = shape

    def set_frequency(self, channel: int, frequency_hz: float) -> None:
        value = _finite(frequency_hz, "Frequency")
        if value <= 0:
            raise ValueError("Frequency must be positive")
        self._tick("FREQ")
        self._state(channel).frequency_hz = value

    def set_amplitude_vpp(self, channel: int, amplitude_vpp: float) -> None:
        value = _finite(amplitude_vpp, "Amplitude")
        if value < 0:
            raise ValueError("Amplitude must be >= 0")
        self._tick("VOLT")
        self._state(channel).amplitude_vpp = value

    def set_offset(self, channel: int, offset_v: float) -> None:
        self._tick("OFFS")
        self._state(channel).offset_v = _finite(offset_v, "Offset")

    def set_load(self, channel: int, load_ohm: float | None) -> None:
        if load_ohm is not None:
            value = _finite(load_ohm, "Load")
            if not (1.0 <= value <= 10000.0):
                raise ValueError("Load must be 1..10000 Ω or High Z")
            load_ohm = value
        self._tick("IMP")
        self._state(channel).load_ohm = load_ohm

    def set_phase(self, channel: int, phase_deg: float) -> None:
        self._tick("PHAS")
        self._state(channel).phase_deg = _finite(phase_deg, "Phase")

    def set_output(self, channel: int, enabled: bool) -> None:
        self._tick("OUTP")
        self._state(channel).output_on = bool(enabled)

    # ---- 回读 --------------------------------------------------------
    def read_waveform(self, channel: int) -> str:
        return self._state(channel).waveform

    def read_frequency(self, channel: int) -> float:
        return self._state(channel).frequency_hz

    def read_amplitude_vpp(self, channel: int) -> float:
        return self._state(channel).amplitude_vpp

    def read_offset(self, channel: int) -> float:
        return self._state(channel).offset_v

    def read_load(self, channel: int) -> float | None:
        return self._state(channel).load_ohm

    def read_phase_deg(self, channel: int) -> float:
        return self._state(channel).phase_deg

    def read_output(self, channel: int) -> bool:
        return self._state(channel).output_on

    def read_channel_state(self, channel: int) -> ChannelState:
        state = self._state(channel)
        return ChannelState(**vars(state))

    def apply_channel(self, channel: int, state: ChannelState) -> ChannelState:
        with self._lock:
            self.set_waveform(channel, state.waveform)
            self.set_frequency(channel, state.frequency_hz)
            self.set_load(channel, state.load_ohm)
            self.set_amplitude_vpp(channel, state.amplitude_vpp)
            self.set_offset(channel, state.offset_v)
            if state.waveform not in ("DC", "PRN", "PULS"):
                self.set_phase(channel, state.phase_deg)
            return self.read_channel_state(channel)

    def all_outputs_off(self) -> None:
        with self._lock:
            for channel in (1, 2):
                self.set_output(channel, False)

    def outputs_off_confirmed(self) -> bool:
        return not self.read_output(1) and not self.read_output(2)

    def check_error(self) -> list[str]:
        return []

    def clear_error_queue(self) -> None:
        return None

    # ---- 任意波形（内存里模拟）--------------------------------------
    def wait_complete(self, timeout_s: float = 10.0) -> None:
        return None

    def user_slot_holders(self, slot: int) -> list[int]:
        if slot not in USER_SLOTS:
            raise ValueError(f"USER slot must be one of {USER_SLOTS}")
        target = f"USER{slot}"
        holders = []
        with self._lock:
            for channel in (1, 2):
                try:
                    if self.read_waveform(channel) == target:
                        holders.append(channel)
                except AfgError as exc:
                    # 与真实驱动同一契约：状态未知就中止
                    raise AfgError(
                        f"Could not read CH{channel}'s waveform, so its "
                        f"use of USER{slot} is unknown; refusing to "
                        f"overwrite that slot: {exc}") from exc
        return holders

    def upload_waveform(self, samples, *, slot: int = 1,
                        verify: bool = True,
                        on_progress=None) -> WaveformData:
        """归一化路径：数组只表达形状，幅度由 Vpp 设置决定。"""
        wave = normalise_waveform(samples)
        return self._store(wave, slot=slot, verify=verify,
                           on_progress=on_progress)

    def upload_calibrated(self, built, *, slot: int = 1,
                          verify: bool = True,
                          on_progress=None) -> WaveformData:
        """电压标定路径：DAC 码已经按定义范围算好，不再归一化。"""
        dac = [int(value) for value in built.dac]
        if not dac:
            raise ValueError("The waveform has no points to upload.")
        wave = WaveformData(dac=dac, points=len(dac), peak=None,
                            scale=DAC_MAX / 2.0)
        return self._store(wave, slot=slot, verify=verify,
                           on_progress=on_progress)

    def _store(self, wave: WaveformData, *, slot: int, verify: bool,
               on_progress=None) -> WaveformData:
        if slot not in USER_SLOTS:
            raise ValueError(f"USER slot must be one of {USER_SLOTS}")
        progress = on_progress or (lambda _m: None)
        with self._lock:
            holders = self.user_slot_holders(slot)
            for channel in holders:
                progress(f"USER{slot} in use by CH{channel}; output off")
                self.set_output(channel, False)
                # 与真实驱动一致：必须确认真的关了才覆盖这个槽
                if self.read_output(channel):
                    raise AfgError(
                        f"CH{channel} is using USER{slot} and did not turn "
                        f"off; refusing to overwrite that slot.")
            progress(f"Simulating upload of {wave.points} points to EMEM")
            # 让测试能注入传输失败
            self.fail_next = getattr(self, "fail_next", 0)
            if self.fail_next > 0:
                self.fail_next -= 1
                raise AfgError("upload failed: simulated communication error")
            self._emem = list(wave.dac)
            if verify and len(self._emem) != wave.points:
                raise AfgError(
                    f"Readback length mismatch: {wave.points} vs "
                    f"{len(self._emem)}")
            progress(f"Copying EMEM to USER{slot}")
            self._user_slots[slot] = list(wave.dac)
            progress(f"USER{slot} ready ({wave.points} points)")
            return wave

    def select_user_waveform(self, channel: int, slot: int) -> None:
        channel = _check_channel(channel)
        if slot not in USER_SLOTS:
            raise ValueError(f"USER slot must be one of {USER_SLOTS}")
        if slot not in getattr(self, "_user_slots", {}):
            raise AfgError(f"USER{slot} has not been uploaded yet")
        self._state(channel).waveform = f"USER{slot}"

    def user_slot_contents(self, slot: int) -> list[int] | None:
        return list(getattr(self, "_user_slots", {}).get(slot) or []) or None


# ----------------------------------------------------------------------
def make_afg(kind: str, transport: Transport | None = None, **options):
    """按 ``core/devices.py`` 里的型号 key 造一个 AFG。"""
    if kind == "tektronix_afg3102":
        if transport is None:
            raise AfgError("A real AFG3102 needs a VISA transport")
        return AFG3102(transport, **options)
    if kind == "placeholder":
        return PlaceholderAFG3102(**options)
    raise AfgError(f"Unknown AFG model: {kind!r}")
