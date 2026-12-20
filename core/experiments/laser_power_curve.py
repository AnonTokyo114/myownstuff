"""Wetlab Laser：平均光功率 vs AO 控制电压。

每个电压点的流程（需求第 6 节）：

  a. 检查取消/暂停和设备会话
  b. 写入本点电压，确认成功，记录驱动返回的**实际下发**电压
  c. 等最低 settling 时间（期间允许 Stop，显示实时功率）
  d. 持续读数，用滚动窗口判断稳定（短时波动 + 缓慢漂移）
  e. 连续 N 个窗口达标后，开始一批**新的**正式采样
  f. 算平均与样本标准差，记录 N、时长和状态
  g. 立即落盘，进入下一点

几条容易做错的边界，这里都显式处理：

  * **稳定判据必须有绝对容差底限**。近零功率时相对容差永远满足不了，
    只用相对误差会一直等到超时。
  * **正式采样的读数必须是稳定之后的新读数**。把稳定判断阶段的读数
    也算进平均值，等于把改电压之前的缓存读数混进结果。
  * **暂停必须先归零，恢复必须重新开始这一点**。只把 pause 标志传进
    读数循环、不归零也不重设电压，会让"1 V 的读数"和"手动调到 0.2 V
    之后的读数"混进同一个平均值，而记录上还是 1 V。
  * **正式采样期间失稳不能记成 ok**。数据显示变了就是数据变了。
  * **原始数据和汇总必须用同一个点号**，否则重测同一电压时无法对应。
  * **两个阶段都要按配置的读数节拍**。稳定判断阶段连续轰炸仪器，会在
    极短的时间里填满窗口 —— 而那只是调用次数，不是独立的测量。

横轴是**设定并成功下发的电压**，不是独立实测的端子电压。
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from core.experiments.results import ResultWriter
from core.pm100d import MeterError, PowerMeter, PowerReading

#: 读数无效时的退避间隔（秒）。太短会忙等，太长会拖慢超时判断。
_INVALID_READ_BACKOFF_S = 0.01

#: 暂停/取消轮询间隔
_CONTROL_POLL_S = 0.02


class RunError(RuntimeError):
    """执行器无法继续（不是单点失败，而是整体条件不满足）。"""


class PointFailed(RuntimeError):
    """当前电压点失败（超时、读数持续无效等）。"""


class _Paused(Exception):
    """暂停信号：中断当前点的执行，由 run() 统一处理归零与恢复。"""


# ----------------------------------------------------------------------
@dataclass
class StabilitySettings:
    """稳定判定参数。

    容差形式（需求第 7 节）::

        allowed_std = max(absolute_std_w, relative_std * |window_mean|)
        allowed_drift = max(absolute_drift_w, relative_drift * |window_mean|)
        std(window) <= allowed_std
        |slope| * window_duration <= allowed_drift

    绝对容差留 None 时按 ``0`` 处理 —— 那是"没有底限"，近零功率会一直
    不稳定。真实使用时应当按探头噪声设定。
    """

    window_readings: int = 20
    relative_std_tolerance: float = 0.01
    absolute_std_tolerance_w: float | None = None
    relative_drift_tolerance: float = 0.01
    absolute_drift_tolerance_w: float | None = None
    consecutive_stable_windows: int = 3
    timeout_s: float = 30.0
    minimum_wait_s: float = 1.0

    def __post_init__(self) -> None:
        if self.window_readings < 2:
            raise ValueError("window_readings 至少为 2。")
        if self.consecutive_stable_windows < 1:
            raise ValueError("consecutive_stable_windows 至少为 1。")
        if self.timeout_s <= 0:
            raise ValueError("timeout_s 必须为正。")
        for name in ("relative_std_tolerance", "relative_drift_tolerance"):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} 必须是非负有限数，得到 {value!r}。")


@dataclass
class StabilityVerdict:
    """一次窗口判定的结果，用于界面显示和日志。"""

    stable: bool
    mean_w: float
    std_w: float
    allowed_std_w: float
    drift_w: float
    allowed_drift_w: float
    reason: str = ""


class StabilityJudge:
    """滚动窗口 + 线性漂移拟合。

    只喂**稳定判断阶段**的读数；正式采样的数据不经过这里。
    """

    def __init__(self, settings: StabilitySettings) -> None:
        self.settings = settings
        self.reset()

    def reset(self) -> None:
        self._samples: list[tuple[float, float]] = []
        self._consecutive = 0
        self.last: StabilityVerdict | None = None

    # ------------------------------------------------------------------
    def add(self, watts: float, timestamp: float) -> StabilityVerdict | None:
        """加一条读数；窗口满时返回本窗口的判定，否则返回 None。"""
        self._samples.append((float(timestamp), float(watts)))
        if len(self._samples) < self.settings.window_readings:
            return None

        window = self._samples[-self.settings.window_readings:]
        self._samples = window          # 只保留一个窗口
        verdict = self._judge(window)
        self.last = verdict
        if verdict.stable:
            self._consecutive += 1
        else:
            self._consecutive = 0
        return verdict

    @property
    def consecutive_stable_windows(self) -> int:
        return self._consecutive

    @property
    def ready(self) -> bool:
        return self._consecutive >= self.settings.consecutive_stable_windows

    # ------------------------------------------------------------------
    def _judge(self, window: list[tuple[float, float]]) -> StabilityVerdict:
        times = [t for t, _ in window]
        values = [v for _, v in window]
        mean = sum(values) / len(values)
        std = _sample_std(values)
        magnitude = abs(mean)

        allowed_std = max(self.settings.absolute_std_tolerance_w or 0.0,
                          self.settings.relative_std_tolerance * magnitude)
        allowed_drift = max(self.settings.absolute_drift_tolerance_w or 0.0,
                            self.settings.relative_drift_tolerance * magnitude)

        slope = _linear_slope(times, values)
        duration = max(times[-1] - times[0], 0.0)
        drift = abs(slope) * duration

        stable = std <= allowed_std and drift <= allowed_drift
        if stable:
            reason = "ok"
        elif std > allowed_std:
            reason = f"std {std:.3e} W > {allowed_std:.3e} W"
        else:
            reason = f"drift {drift:.3e} W > {allowed_drift:.3e} W"
        return StabilityVerdict(stable=stable, mean_w=mean, std_w=std,
                                allowed_std_w=allowed_std, drift_w=drift,
                                allowed_drift_w=allowed_drift, reason=reason)


# ----------------------------------------------------------------------
@dataclass
class PointResult:
    """一个电压点的汇总。"""

    index: int
    voltage_v: float
    mean_power_w: float
    sd_power_w: float
    valid_n: int
    status: str                 # ok / failed / timeout / unstable / skipped
    duration_s: float
    message: str = ""
    #: 这一点被暂停重启过几次
    restarts: int = 0

    def as_row(self) -> dict[str, Any]:
        return {
            "point_index": self.index,
            "voltage_v": self.voltage_v,
            "mean_power_w": self.mean_power_w,
            "sd_power_w": self.sd_power_w,
            "valid_n": self.valid_n,
            "status": self.status,
            "duration_s": self.duration_s,
        }


@dataclass
class SweepPlan:
    """扫描点与采样参数。"""

    voltages: list[float]
    valid_readings_per_point: int = 200
    read_interval_s: float = 0.0
    monitor_stability_during_acquisition: bool = True

    def __post_init__(self) -> None:
        if not self.voltages:
            raise ValueError("扫描至少需要一个电压点。")
        for value in self.voltages:
            if not math.isfinite(value):
                raise ValueError(f"电压必须是有限数，得到 {value!r}。")
        if self.valid_readings_per_point < 1:
            raise ValueError("每点有效读数至少为 1。")


# ----------------------------------------------------------------------
class LaserPowerRunner:
    """按电压点执行"设压 → 稳定 → 采样 → 汇总"。

    所有 I/O 都在调用 ``run()`` 的那个线程里发生，执行器自己不创建线程；
    界面层负责把它放进后台任务。``cancel`` 和 ``pause`` 由界面控制。

    暂停语义：``pause`` 置位后，当前点在下一个检查点中断、AO 归零、
    未完成的原始数据保留；``pause`` 清除后，**重新设定本点电压、重建
    稳定判断和超时计时、重新采满 N 个读数**，之前的半批采样作废。
    """

    def __init__(self, *, daq, meter: PowerMeter, writer: ResultWriter,
                 plan: SweepPlan, stability: StabilitySettings,
                 on_reading: Callable[[PowerReading, float, str], None] | None = None,
                 on_point: Callable[[PointResult], None] | None = None,
                 on_status: Callable[[str], None] | None = None) -> None:
        self.daq = daq
        self.meter = meter
        self.writer = writer
        self.plan = plan
        self.stability = stability
        self.on_reading = on_reading
        self.on_point = on_point
        self.on_status = on_status
        self.cancel = threading.Event()
        self.pause = threading.Event()
        self.results: list[PointResult] = []
        self._invalid_streak = 0
        #: 当前点的第几次尝试；暂停重测时递增
        self._attempt = 0
        #: 退出时归零的结果：True 成功 / False 失败 / None 不可判定
        self.exit_zero_ok: bool | None = None

    # ------------------------------------------------------------------
    def run(self) -> list[PointResult]:
        """跑到结束、取消或出错。返回已完成的点。"""
        self._status(f"Scanning {len(self.plan.voltages)} point(s)")
        try:
            for index, voltage in enumerate(self.plan.voltages, start=1):
                if self.cancel.is_set():
                    self._status("Cancelled")
                    break
                result = self._run_point_with_pause(index, voltage)
                self.results.append(result)
                if self.on_point is not None:
                    self.on_point(result)
                self._write_summary(result)
                if result.status not in ("ok",):
                    self._status(f"Point {index} failed: {result.message}")
                    break
        finally:
            self._zero_and_report()
        return self.results

    def _write_summary(self, result) -> None:
        if self.writer is not None:
            self.writer.summary(
                point=result.index, voltage=result.voltage_v,
                mean=result.mean_power_w, sd=result.sd_power_w,
                n=result.valid_n, status=result.status,
                duration=result.duration_s,
                attempt=result.restarts)

    # ------------------------------------------------------------------
    def _run_point_with_pause(self, index: int, voltage: float
                              ) -> PointResult:
        """跑一个点；遇到暂停就归零、等恢复、然后**重新开始这一点**。"""
        # attempt 属于**当前点**：进入新点必须归零，否则上一点的批次号
        # 会串到这一点，raw 与 summary 对不上。
        self._attempt = 0
        restarts = 0
        while True:
            try:
                result = self._run_point(index, voltage)
                result.restarts = restarts
                return result
            except _Paused:
                restarts += 1
                self._attempt = restarts
                zeroed = self._zero_after_pause()
                if zeroed is True:
                    self._status(f"Paused: point {index} incomplete, output zeroed")
                elif zeroed is False:
                    # 归零失败：状态是 UNKNOWN，不能宣布"已归零"
                    self._status(
                        f"Paused: point {index} incomplete; zero on pause "
                        f"failed, output state UNKNOWN")
                else:
                    self._status(f"Paused: point {index} incomplete")
                self._wait_for_resume()
                if self.cancel.is_set():
                    return PointResult(index, voltage, 0.0, 0.0, 0,
                                       "skipped", 0.0, "cancelled after pause",
                                       restarts)
                self._status(f"Resuming: restarting point {index}")

    # ------------------------------------------------------------------
    def _run_point(self, index: int, voltage: float) -> PointResult:
        started = time.monotonic()

        if self.cancel.is_set():
            return PointResult(index, voltage, 0.0, 0.0, 0, "skipped",
                               0.0, "cancelled")

        applied = self._write_voltage(voltage, index)
        if applied is None:
            return PointResult(index, voltage, 0.0, 0.0, 0, "failed",
                               time.monotonic() - started, "failed to write voltage")
        voltage = applied

        if not self._sleep(self.stability.minimum_wait_s):
            return PointResult(index, voltage, 0.0, 0.0, 0, "skipped",
                               time.monotonic() - started, "cancelled")

        try:
            self._wait_stable(voltage, index)
        except PointFailed as exc:
            return PointResult(index, voltage, 0.0, 0.0, 0, "timeout",
                               time.monotonic() - started, str(exc))

        try:
            mean, sd, n, unstable = self._acquire(voltage, index)
        except PointFailed as exc:
            return PointResult(index, voltage, 0.0, 0.0, 0, "failed",
                               time.monotonic() - started, str(exc))

        if unstable:
            # 数据在正式采样期间变了：保留数值，但状态不能是 ok
            return PointResult(index, voltage, mean, sd, n, "unstable",
                               time.monotonic() - started,
                               "unstable during acquisition")

        return PointResult(index, voltage, mean, sd, n, "ok",
                           time.monotonic() - started)

    # ------------------------------------------------------------------
    def _write_voltage(self, voltage: float, index: int) -> float | None:
        """写电压并返回驱动确认的实际值；失败返回 None（不冒充成功）。"""
        self._check_control()
        try:
            applied = self.daq.write_voltage(voltage)
        except Exception as exc:                     # noqa: BLE001
            self._status(f"Failed to write {voltage:g} V: {exc}")
            if self.writer is not None:
                self.writer.log(
                    f"point {index}: write failed for {voltage:g} V: {exc}")
            return None
        applied = float(applied)
        if self.writer is not None:
            self.writer.log(
                f"point {index}: applied {applied:g} V "
                f"(requested {voltage:g} V)")
        if hasattr(self.meter, "control_voltage"):
            self.meter.control_voltage = applied
        return applied

    # ------------------------------------------------------------------
    def _wait_stable(self, voltage: float, index: int) -> None:
        judge = StabilityJudge(self.stability)
        deadline = time.monotonic() + self.stability.timeout_s
        while True:
            self._check_control()
            if time.monotonic() > deadline:
                # 先取原因再抛：judge.last 是**上一次**窗口的判定，
                # 之前这里先 reset() 再读，等于把原因清空了，
                # 日志只剩"超时"看不出是 SD 还是 drift 超标。
                reason = judge.last.reason if judge.last else ""
                raise PointFailed(
                    f"did not settle within {self.stability.timeout_s:g} s"
                    + (f" ({reason})" if reason else ""))

            reading = self._read()
            if reading is None:
                # 读不到数据时不能空转：忙等会把 CPU 打满，也会在极短
                # 时间里消耗掉大量重试次数。
                if not self._sleep(_INVALID_READ_BACKOFF_S):
                    raise PointFailed("cancelled")
                continue
            judge.add(reading.watts, reading.timestamp)
            self._emit(reading, voltage, "stability")
            if self.writer is not None:
                self.writer.raw(point=index, voltage=voltage,
                                power=reading.watts, phase="stability",
                                attempt=self._attempt)
            if judge.ready:
                return
            # 两个阶段都按配置的节拍；稳定判断阶段连续轰炸只会在极短
            # 时间里填满窗口，那不是 N 次独立测量。
            if self.plan.read_interval_s:
                if not self._sleep(self.plan.read_interval_s):
                    raise PointFailed("cancelled")

    # ------------------------------------------------------------------
    def _acquire(self, voltage: float, index: int
                 ) -> tuple[float, float, int, bool]:
        """正式采样。返回 (mean, sd, n, unstable)。"""
        values: list[float] = []
        target = self.plan.valid_readings_per_point
        judge = (StabilityJudge(self.stability)
                 if self.plan.monitor_stability_during_acquisition else None)
        unstable = False
        gave_up = 0
        while len(values) < target:
            self._check_control()
            reading = self._read()
            if reading is None:
                gave_up += 1
                if gave_up >= 5:
                    raise PointFailed("5 invalid readings in a row")
                if not self._sleep(_INVALID_READ_BACKOFF_S):
                    raise PointFailed("cancelled")
                continue
            gave_up = 0
            values.append(reading.watts)
            self._emit(reading, voltage, "acquisition")
            if self.writer is not None:
                self.writer.raw(point=index, voltage=voltage,
                                power=reading.watts, phase="acquisition",
                                attempt=self._attempt)
            if judge is not None:
                verdict = judge.add(reading.watts, reading.timestamp)
                if verdict is not None and not verdict.stable:
                    if not unstable:
                        unstable = True
                        self._status(
                            f"{voltage:g} V unstable during acquisition: {verdict.reason}")
            if self.plan.read_interval_s:
                if not self._sleep(self.plan.read_interval_s):
                    raise PointFailed("cancelled during acquisition")
        mean = sum(values) / len(values)
        return mean, _sample_std(values), len(values), unstable

    # ------------------------------------------------------------------
    def _read(self) -> PowerReading | None:
        """读一次功率；无效读数返回 None，**不**当成 0 W。

        失败信息限流：连续无效时不能每读一次就刷一条状态。
        """
        try:
            reading = self.meter.measure()
        except MeterError as exc:
            self._note_invalid(f"read failed: {exc}")
            return None
        if not reading.usable:
            self._note_invalid(f"invalid reading: {reading.error or 'unknown'}")
            return None
        self._invalid_streak = 0
        return reading

    def _note_invalid(self, message: str) -> None:
        self._invalid_streak += 1
        count = self._invalid_streak
        if count in (1, 5, 20) or count % 100 == 0:
            self._status(f"{message} ({count} in a row)")

    def _emit(self, reading: PowerReading, voltage: float,
              phase: str) -> None:
        if self.on_reading is not None:
            self.on_reading(reading, voltage, phase)

    # ------------------------------------------------------------------
    def _check_control(self) -> None:
        """取消 -> PointFailed；暂停 -> _Paused。两个都要能打断当前点。"""
        if self.cancel.is_set():
            raise PointFailed("cancelled")
        if self.pause.is_set():
            raise _Paused()

    def _sleep(self, seconds: float) -> bool:
        """可中断的等待；返回 False 表示被取消。

        暂停期间抛 _Paused，让"最低等待"这类阶段也能被打断。
        """
        deadline = time.monotonic() + max(seconds, 0.0)
        while time.monotonic() < deadline:
            if self.cancel.is_set():
                return False
            if self.pause.is_set():
                raise _Paused()
            time.sleep(min(_CONTROL_POLL_S,
                           max(deadline - time.monotonic(), 0.0)))
        if self.cancel.is_set():
            return False
        if self.pause.is_set():
            raise _Paused()
        return True

    def _wait_for_resume(self) -> None:
        """暂停期间阻塞，直到 pause 被清除或 cancel 置位。"""
        while self.pause.is_set() and not self.cancel.is_set():
            time.sleep(_CONTROL_POLL_S)

    # ------------------------------------------------------------------
    def _zero_after_pause(self) -> bool | None:
        """暂停时归零。

        返回 ``True`` 表示确认写入 0 V，``False`` 表示归零失败（状态未知），
        ``None`` 表示没有 DAQ 或结果不可判定。调用者必须据此决定文案 ——
        先报"失败"再报"已归零"是自相矛盾的。
        """
        if self.daq is None:
            return None
        try:
            result = self.daq.stop()
        except Exception as exc:                     # noqa: BLE001
            self._status(f"Zero on pause failed (state unknown): {exc}")
            if self.writer is not None:
                self.writer.log(f"pause zero failed: {exc}")
            return False
        zeroed = getattr(result, "zeroed", None)
        if zeroed is True:
            if self.writer is not None:
                self.writer.log("zeroed on pause")
            return True
        if zeroed is False:
            if self.writer is not None:
                self.writer.log(
                    f"pause zero failed: {getattr(result, 'error', None)}")
            return False
        return None

    def zero_output(self) -> bool | None:
        """显式走一次退出归零，并返回结果。

        供调用方在**没能进入 run()** 的路径上使用（例如仪器准备失败）：
        那些路径没有 run() 的 finally，但输出状态同样需要收尾。
        返回 True 表示确认写入 0 V，False 表示失败，None 表示不可判定。
        """
        self._zero_and_report()
        return self.exit_zero_ok

    def _zero_and_report(self) -> None:
        """收尾：归零并如实记录成功或 UNKNOWN。"""
        if self.daq is None:
            return
        try:
            result = self.daq.stop()
        except Exception as exc:                     # noqa: BLE001
            self._status(f"Zero on exit failed (state unknown): {exc}")
            if self.writer is not None:
                self.writer.log(f"zero on exit failed: {exc}")
            return
        zeroed = getattr(result, "zeroed", None)
        self.exit_zero_ok = zeroed if zeroed in (True, False) else None
        if zeroed is True:
            self._status("Output zeroed")
            if self.writer is not None:
                self.writer.log("zeroed on exit")
        elif zeroed is False:
            self._status("Zero on exit failed, output state UNKNOWN")
            if self.writer is not None:
                self.writer.log(
                    f"zero on exit failed: {getattr(result, 'error', None)}")
        else:
            self._status("Output state UNKNOWN")

    def _status(self, message: str) -> None:
        if self.on_status is not None:
            self.on_status(message)


# ----------------------------------------------------------------------
def _sample_std(values: list[float]) -> float:
    """样本标准差（n-1）。少于两个点时返回 0。"""
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1))


def _linear_slope(times: list[float], values: list[float]) -> float:
    """最小二乘斜率（单位/秒）。时间跨度为零时返回 0。"""
    n = len(times)
    if n < 2:
        return 0.0
    mean_t = sum(times) / n
    mean_v = sum(values) / n
    denom = sum((t - mean_t) ** 2 for t in times)
    if denom == 0:
        return 0.0
    num = sum((t - mean_t) * (v - mean_v) for t, v in zip(times, values))
    return num / denom
