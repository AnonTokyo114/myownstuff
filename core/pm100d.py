"""Thorlabs PM100D 功率计的适配层。

**内部单位统一为 W**；界面显示可以换成 mW，但模型和 CSV 里存的是 W。

这一层只做"连接、设置、读功率、关闭"，不含任何 Qt。独立控制窗口和
Experiment 执行器**共用**这里的同一个对象，不各自复制 SCPI 命令 ——
否则两边对同一个仪器的状态判断会不一致。

当前文件包含：

  * :class:`PowerReading` —— 一次读数的语义（含状态，而不只是一个 float）
  * :class:`PowerMeter`   —— 接口约定
  * :class:`PlaceholderPowerMeter` —— 无硬件时的模拟实现

真实 PM100D 的驱动（PyVISA + SCPI）在用户提供的代码接入时补充为
:class:`Pm100dMeter`；本文件先不虚构它的命令细节。
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass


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
        self._rng = random.Random(20261201)
        #: 执行器每次设置电压后写入，模拟"当前光功率"
        self.control_voltage = 0.0
        #: 让测试可以强制某些读数无效（过载、超时……）
        self.fail_next = 0
        self.overload = False
        self.closed = False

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
