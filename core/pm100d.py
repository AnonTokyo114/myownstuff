"""Thorlabs PM100D 功率计的适配层。

**内部单位统一为 W**；界面显示可以换成 mW，但模型和 CSV 里存的是 W。

这一层只做"连接、设置、读功率、关闭"，不含任何 Qt。独立控制窗口和
Experiment 执行器**共用**这里的同一个对象，不各自复制 SCPI 命令 ——
否则两边对同一个仪器的状态判断会不一致。

命令取自用户提供的 PM100D 控制代码（对应手册 17654-D02 第 5.4 节）：

    *IDN?                     仪器身份
    SYST:SENS:IDN?            探头身份
    *CLS                      清错误队列
    CONF:POW                  配置为功率测量（默认单位 W）
    MEAS:POW?                 读一次功率
    SENS:CORR:WAV? / MIN / MAX   波长及其范围
    SENS:AVER:COUNT?          平均次数
    SENS:POW:RANG:AUTO?       自动量程
    SENS:POW:RANG:UPP?        手动量程上限
    SENS:CORR:LOSS:INP:MAGN?  输入衰减
    INP:PDI:FILT:LPAS:STAT    低带宽（15 Hz）滤波
    SYST:LFR?                 市电频率设置
    SYST:ERR?                 错误队列
    SENS:CORR:COLL:ZERO:INIT  零点校准（命令，不是查询）
    SENS:CORR:COLL:ZERO:STAT? 校准是否结束
    SENS:CORR:COLL:ZERO:MAGN? 校准得到的偏置
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

from core.transport import Transport, TransportError


class MeterError(RuntimeError):
    """功率计通信或设置失败。"""


@dataclass(frozen=True)
class PowerReading:
    """一次功率读数。

    ``ok`` 为 False 时 ``watts`` **没有意义**，调用方不能把它当成 0 W
    加进平均 —— 过载、无效、通信超时都属于这种情况。
    """

    watts: float
    #: 读数的有效性；False 时 watts 不可用
    ok: bool = True
    #: 失败原因（ok 为 False 时）
    error: str | None = None
    #: 读数时间（monotonic 秒），用于稳定判定的漂移拟合
    timestamp: float = 0.0

    @property
    def usable(self) -> bool:
        return self.ok and math.isfinite(self.watts)


def format_power(watts: float) -> tuple[str, str]:
    """把瓦数换成（数字字符串, 单位），自动选 SI 前缀。"""
    value = abs(watts)
    for scale, unit in ((1.0, "W"), (1e-3, "mW"), (1e-6, "µW"),
                        (1e-9, "nW"), (1e-12, "pW")):
        if value >= scale:
            return f"{watts / scale:.3f}", unit
    return f"{watts / 1e-12:.3f}", "pW"


# ----------------------------------------------------------------------
class PowerMeter:
    """功率计的最小接口。真实实现和 Placeholder 都满足它。"""

    def measure(self) -> PowerReading:
        raise NotImplementedError

    def set_wavelength_nm(self, nm: float) -> float:
        raise NotImplementedError

    def wavelength_nm(self) -> float:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    # 可选能力（没有实现时调用方应跳过）
    def describe(self) -> str:
        return type(self).__name__


# ----------------------------------------------------------------------
class Pm100dMeter(PowerMeter):
    """通过 VISA transport 访问真实的 PM100D。

    所有 SCPI 细节都在这一层；上层只看到 ``measure()`` 之类的语义方法。
    读数失败时返回 ``ok=False`` 的 :class:`PowerReading`，**不**返回 0 W。
    """

    #: 平均次数每次采样约 3 ms，超时按它放大
    MS_PER_AVERAGE = 3

    def __init__(self, transport: Transport, *,
                 base_timeout_ms: int = 2000) -> None:
        self.transport = transport
        self.base_timeout_ms = int(base_timeout_ms)
        self.idn = ""
        self.sensor_idn = ""
        self.wl_min = 0.0
        self.wl_max = 0.0
        self._connected = False

    # ---- 连接 --------------------------------------------------------
    def connect(self) -> "Pm100dMeter":
        try:
            # Match the user's working script: native text query, default
            # PyVISA terminations, and recovery only for the first IDN query.
            for attempt in range(3):
                if not self.transport.is_open:
                    try:
                        self.transport.open()
                    except TransportError as exc:
                        raise MeterError(f"Could not open PM100D: {exc}") from exc
                configure = getattr(self.transport, "configure_scpi", None)
                if callable(configure):
                    configure(read_termination=None, write_termination="\r\n")
                self.transport.set_timeout(self.base_timeout_ms / 1000.0)
                try:
                    self.idn = self._query("*IDN?")
                    break
                except MeterError as exc:
                    self.transport.close()
                    if attempt == 2:
                        raise MeterError(
                            f"PM100D *IDN? failed after 3 attempts: {exc}") from exc
                    time.sleep(1.0)

            self.sensor_idn = self._query("SYST:SENS:IDN?")
            self._write("*CLS")
            self._write("CONF:POW")
            try:
                self.wl_min = float(self._query("SENS:CORR:WAV? MIN"))
                self.wl_max = float(self._query("SENS:CORR:WAV? MAX"))
            except (MeterError, ValueError):
                # 有些固件不支持 MIN/MAX；不因此拒绝连接
                self.wl_min, self.wl_max = 0.0, 0.0
        except Exception:
            self.close()
            raise
        self._connected = True
        return self

    def close(self) -> None:
        self._connected = False
        try:
            self.transport.close()
        except Exception:                            # noqa: BLE001
            pass

    @property
    def is_open(self) -> bool:
        return self._connected

    def describe(self) -> str:
        sensor = self.sensor_idn.split(",")[0].strip('" ') if self.sensor_idn else "?"
        return f"{self.idn} | sensor: {sensor}"

    # ---- 底层 SCPI ---------------------------------------------------
    def _query(self, command: str) -> str:
        try:
            query = getattr(self.transport, "query_text", None)
            if callable(query):
                return query(command).strip()
            # Byte-oriented transports remain usable in tests/adapters.
            # Do not clear the USB device before each SCPI query.
            self.transport.write((command + "\r\n").encode("ascii"))
            raw = self.transport.read_until(b"\n")
        except Exception as exc:                     # noqa: BLE001
            raise MeterError(f"{command} 失败：{exc}") from exc
        return raw.decode("ascii", errors="replace").strip()

    def _write(self, command: str) -> None:
        try:
            write = getattr(self.transport, "write_text", None)
            if callable(write):
                write(command)
            else:
                self.transport.write((command + "\r\n").encode("ascii"))
        except Exception as exc:                     # noqa: BLE001
            raise MeterError(f"{command} 失败：{exc}") from exc

    def _query_float(self, command: str) -> float:
        text = self._query(command)
        try:
            return float(text)
        except ValueError as exc:
            raise MeterError(f"{command} 返回的不是数字：{text!r}") from exc

    # ---- 设置 --------------------------------------------------------
    def wavelength_nm(self) -> float:
        return self._query_float("SENS:CORR:WAV?")

    def set_wavelength_nm(self, nm: float) -> float:
        value = float(nm)
        if not math.isfinite(value) or value <= 0:
            raise MeterError(f"波长必须是正数，得到 {nm!r}")
        if (self.wl_min and self.wl_max
                and not self.wl_min <= value <= self.wl_max):
            raise MeterError(
                f"波长 {value:g} nm 超出探头范围 "
                f"{self.wl_min:g}-{self.wl_max:g} nm")
        self._write(f"SENS:CORR:WAV {value:g}")
        return self.wavelength_nm()

    def average_count(self) -> int:
        return int(float(self._query("SENS:AVER:COUNT?")))

    def set_average_count(self, count: int) -> int:
        """平均次数越高，一次读数耗时越长，超时按 3 ms/次放大。"""
        value = int(count)
        if value < 1:
            raise MeterError(f"平均次数至少为 1，得到 {count!r}")
        self._write(f"SENS:AVER:COUNT {value}")
        self.transport.set_timeout(
            (self.base_timeout_ms + value * self.MS_PER_AVERAGE) / 1000.0)
        return self.average_count()

    def auto_range(self) -> bool:
        return bool(int(float(self._query("SENS:POW:RANG:AUTO?"))))

    def set_auto_range(self, on: bool) -> None:
        self._write(f"SENS:POW:RANG:AUTO {'ON' if on else 'OFF'}")

    def power_range_w(self) -> float:
        return self._query_float("SENS:POW:RANG:UPP?")

    def set_power_range_w(self, watts: float) -> None:
        self._write(f"SENS:POW:RANG:UPP {float(watts):g}")

    def attenuation_db(self) -> float:
        return self._query_float("SENS:CORR:LOSS:INP:MAGN?")

    def set_attenuation_db(self, db: float) -> None:
        self._write(f"SENS:CORR:LOSS:INP:MAGN {float(db):g}")

    def low_bandwidth(self) -> bool:
        return bool(int(float(self._query("INP:PDI:FILT:LPAS:STAT?"))))

    def set_low_bandwidth(self, low: bool) -> None:
        self._write(f"INP:PDI:FILT:LPAS:STAT {'ON' if low else 'OFF'}")

    def line_frequency(self) -> int:
        return int(float(self._query("SYST:LFR?")))

    def errors(self, max_entries: int = 20) -> list[str]:
        """清空仪器错误队列；返回非零条目。"""
        out: list[str] = []
        for _ in range(max_entries):
            text = self._query("SYST:ERR?")
            head = text.split(",")[0]
            try:
                code = int(float(head))
            except ValueError:
                break
            if code == 0:
                break
            out.append(text)
        return out

    # ---- 测量 --------------------------------------------------------
    def measure(self) -> PowerReading:
        """读一次功率（W）。失败时返回 ok=False，绝不返回 0 W 冒充读数。"""
        now = time.monotonic()
        if not self._connected:
            return PowerReading(0.0, ok=False, error="未连接", timestamp=now)
        try:
            text = self._query("MEAS:POW?")
        except MeterError as exc:
            return PowerReading(0.0, ok=False, error=str(exc), timestamp=now)
        try:
            watts = float(text)
        except ValueError:
            return PowerReading(0.0, ok=False,
                                error=f"读数不是数字：{text!r}", timestamp=now)
        if not math.isfinite(watts):
            return PowerReading(0.0, ok=False,
                                error=f"读数非有限：{text!r}", timestamp=now)
        return PowerReading(watts, ok=True, timestamp=now)

    def measure_current(self) -> float:
        return self._query_float("MEAS:CURR?")

    def measure_frequency(self) -> float:
        return self._query_float("MEAS:FREQ?")

    # ---- 零点 --------------------------------------------------------
    def zero(self, timeout_s: float = 10.0) -> float:
        """零点校准。调用前必须挡住探头。"""
        self._write("SENS:CORR:COLL:ZERO:INIT")
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if not bool(int(float(
                    self._query("SENS:CORR:COLL:ZERO:STAT?")))):
                return self._query_float("SENS:CORR:COLL:ZERO:MAGN?")
            time.sleep(0.1)
        raise MeterError(f"零点校准在 {timeout_s:g} s 内没有结束")


# ----------------------------------------------------------------------
class PlaceholderPowerMeter(PowerMeter):
    """没有硬件时的模拟功率计。

    ``curve`` 是功率（W）关于控制电压的函数；执行器把当前 AO 电压传进来
    就能得到一条可预期的曲线，便于验证均值、SD 和横轴记录。

    它**不假装**是真实测量：``describe()`` 明确写着 Placeholder，
    执行器会把这一点记进 config.json 和 events.log。
    """

    def __init__(self, *, curve=None, noise_w: float = 1e-6,
                 wavelength_nm: float = 633.0) -> None:
        self._curve = curve or (lambda v: 1e-3 * max(0.0, v - 0.9))
        self._noise_w = float(noise_w)
        self._wavelength = float(wavelength_nm)
        import random
        self._rng = random.Random(20261201)
        #: 执行器每次设置电压后写入，模拟"当前光功率"
        self.control_voltage = 0.0
        #: 让测试可以强制某些读数无效（过载、超时……）
        self.fail_next = 0
        self.overload = False
        self.closed = False

    def set_simulation_curve(self, curve) -> None:
        """Explicitly choose the simulated P(V) model for an experiment."""
        if not callable(curve):
            raise ValueError("The simulated power curve must be callable.")
        self._curve = curve

    # ------------------------------------------------------------------
    def measure(self) -> PowerReading:
        now = time.monotonic()
        if self.closed:
            return PowerReading(0.0, ok=False, error="meter is closed",
                                timestamp=now)
        if self.fail_next > 0:
            self.fail_next -= 1
            return PowerReading(0.0, ok=False, error="simulated read failure",
                                timestamp=now)
        if self.overload:
            return PowerReading(0.0, ok=False, error="overload",
                                timestamp=now)
        base = self._curve(self.control_voltage)
        noise = self._rng.gauss(0.0, self._noise_w) if self._noise_w else 0.0
        return PowerReading(base + noise, ok=True, timestamp=now)

    def set_wavelength_nm(self, nm: float) -> float:
        value = float(nm)
        if not math.isfinite(value) or value <= 0:
            raise MeterError(f"波长必须是正数，得到 {nm!r}")
        self._wavelength = value
        return value

    def wavelength_nm(self) -> float:
        return self._wavelength

    def describe(self) -> str:
        return "Placeholder PM100D (simulated)"

    def close(self) -> None:
        self.closed = True


# ----------------------------------------------------------------------
def make_meter(kind: str, transport: Transport | None = None, **options):
    """按型号 key 造一个功率计。

    ``kind`` 是 ``core/devices.py`` 里 DEVICES["pm100d"] 的 key。
    """
    if kind == "thorlabs_pm100d":
        if transport is None:
            raise MeterError("真实 PM100D 需要一个 VISA 连接")
        return Pm100dMeter(transport, **options).connect()
    if kind == "placeholder":
        return PlaceholderPowerMeter(**options)
    raise MeterError(f"不认识的 PM100D 型号：{kind!r}")
