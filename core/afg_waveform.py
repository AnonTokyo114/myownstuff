"""AFG3102 分段波形编辑器：分段、量化、电压映射。

**纯逻辑** —— 不含 Qt，不做任何 I/O。

一段可以是：

  hold      保持一个恒定电压
  ramp      从一个电压线性过渡到另一个
  square    周期方波（Low/High + Duty + Cycles + Phase）
  triangle  周期对称三角波（Low/High + Cycles + Phase）
  sine      周期正弦（Low/High + Cycles + Phase）

三条核心规则：

1. **Points 是一个完整周期的等间隔采样点数**（不是周期数）。
   ``T = sum(duration)``、``f_repeat = 1/T``、``Δt = T/N``。

2. **段边界按累计时长量化**。逐段独立 round 会让总点数不等于 N。

3. **电压按定义范围映射，不按数组峰值归一化**。周期段的定义范围取
   Low/High —— 不是只读的 Start/End，也不是离散样本的极值。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

#: 当前写出的配置文件版本
SCHEMA_VERSION = 2
#: 仍然能读的旧版本
SUPPORTED_VERSIONS = (1, 2)

#: 配置文件的类型标识
KIND = "afg3102_piecewise"

#: 全部段类型
MODES = ("hold", "ramp", "square", "triangle", "sine")
#: 周期段
PERIODIC_MODES = ("square", "triangle", "sine")

#: 每种周期模式的默认相位（度）
DEFAULT_PHASE = {"sine": -90.0, "square": 0.0, "triangle": 0.0}

#: 显示用时间单位 -> 秒
TIME_UNITS = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0}
DEFAULT_TIME_UNIT = "us"

#: 点数范围（与驱动保持一致）
MIN_POINTS = 2
MAX_POINTS = 131_072

#: 每周期最少采样点数。这是**产品门槛**，不是"仪器能完美重建方波"
#: 的保证；局部 Nyquist 另有 m > 2·cycles 的硬性检查。
MIN_POINTS_PER_CYCLE = 8

#: DAC 编码范围（沿用驱动的手册示例范围）
DAC_MIN = 0
DAC_MAX = 16_382

_EPS = 1e-9


class WaveformError(ValueError):
    """分段定义、量化或电压映射不合法。消息面向用户。"""


def _finite(value, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WaveformError(f"{what} must be a number, got {value!r}.")
    number = float(value)
    if not math.isfinite(number):
        raise WaveformError(f"{what} must be finite, got {value!r}.")
    return number


def _positive_int(value, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise WaveformError(f"{what} must be an integer, got {value!r}.")
    if value < 1:
        raise WaveformError(f"{what} must be a positive integer, got {value}.")
    return value


# ----------------------------------------------------------------------
@dataclass(frozen=True)
class Segment:
    """一段波形。

     hold / ramp 用 ``start_v``/``end_v``；周期段用 ``low_v``/``high_v``。
     ``start_v``/``end_v`` 保持在前四个位置参数里，所以旧的
     ``Segment(duration, start, end, mode)`` 写法继续有效。
    """

    duration_s: float
    start_v: float | None = None
    end_v: float | None = None
    mode: str = "hold"
    low_v: float | None = None
    high_v: float | None = None
    cycles: int = 1
    phase_deg: float = 0.0
    duty: float = 0.5

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise WaveformError(
                f"Unknown segment mode {self.mode!r}; use one of {MODES}.")
        duration = _finite(self.duration_s, "Segment duration")
        if duration <= 0:
            raise WaveformError(
                f"Segment duration must be positive, got {duration!r}.")
        object.__setattr__(self, "duration_s", duration)

        if self.mode in ("hold", "ramp"):
            if self.start_v is None:
                raise WaveformError(
                    f"A {self.mode} segment needs start_v.")
            start = _finite(self.start_v, "start_v")
            if self.mode == "hold":
                end = start if self.end_v is None else \
                    _finite(self.end_v, "end_v")
                if end != start:
                    raise WaveformError(
                        "A hold segment has equal start and end voltage; "
                        f"use ramp instead (got {start} → {end}).")
            else:
                if self.end_v is None:
                    raise WaveformError("A ramp segment needs end_v.")
                end = _finite(self.end_v, "end_v")
            object.__setattr__(self, "start_v", start)
            object.__setattr__(self, "end_v", end)
            return

        # 周期段
        if self.low_v is None or self.high_v is None:
            raise WaveformError(
                f"A {self.mode} segment needs low_v and high_v.")
        low = _finite(self.low_v, "low_v")
        high = _finite(self.high_v, "high_v")
        if high <= low:
            raise WaveformError(
                f"high_v must be greater than low_v (got {low} → {high}). "
                f"For a constant level use a hold segment.")
        object.__setattr__(self, "low_v", low)
        object.__setattr__(self, "high_v", high)
        object.__setattr__(self, "cycles", _positive_int(self.cycles,
                                                         "cycles"))
        object.__setattr__(self, "phase_deg",
                           _finite(self.phase_deg, "phase_deg"))
        if self.mode == "square":
            duty = _finite(self.duty, "duty")
            if not (0.0 < duty < 1.0):
                raise WaveformError(
                    f"duty must be strictly between 0 and 1, got {duty!r}. "
                    f"Use a hold segment for a constant level.")
            object.__setattr__(self, "duty", duty)
        else:
            object.__setattr__(self, "duty", 0.5)

    # ---- 派生 --------------------------------------------------------
    @property
    def is_periodic(self) -> bool:
        return self.mode in PERIODIC_MODES

    @property
    def level_v(self) -> float | None:
        """Hold 的电平（v2 用 level_v 表示）。"""
        return self.start_v if self.mode == "hold" else None

    @property
    def min_v(self) -> float:
        if self.is_periodic:
            return float(self.low_v)
        return min(float(self.start_v), float(self.end_v))

    @property
    def max_v(self) -> float:
        if self.is_periodic:
            return float(self.high_v)
        return max(float(self.start_v), float(self.end_v))

    # ---- 边界电压 ----------------------------------------------------
    def start_voltage(self) -> float:
        """段起点（t = 0⁺）的电压。"""
        if not self.is_periodic:
            return float(self.start_v)
        sample = _periodic_voltages(self, 1, offset=0)
        return float(sample[0])

    def end_voltage(self) -> float:
        """段结束前的**左极限**电压。

        Square 尤其要注意：不能拿 ``u = 1`` 处的值 —— 那是下一周期的
        右侧值。这里取一个"刚好在终点之前"的相位来算左极限。
        """
        if not self.is_periodic:
            return float(self.end_v)
        # 用一个远离边界的极小偏移采样最后一点之前的位置
        u = 1.0 - 1e-12
        q = self.cycles * u + self.phase_deg / 360.0
        r = q - math.floor(q)
        mid = (float(self.high_v) + float(self.low_v)) / 2.0
        half = (float(self.high_v) - float(self.low_v)) / 2.0
        if self.mode == "sine":
            return float(mid + half * math.sin(2.0 * math.pi * q))
        if self.mode == "square":
            return float(self.high_v if r < self.duty else self.low_v)
        return float(self.low_v + (float(self.high_v) - float(self.low_v))
                     * (1.0 - abs(2.0 * r - 1.0)))


def _periodic_voltages(segment: Segment, count: int,
                       offset: int = 0) -> np.ndarray:
    """按 j/count 的段内相位生成周期段电压。"""
    j = np.arange(offset, offset + count, dtype=float)
    u = j / count
    q = segment.cycles * u + segment.phase_deg / 360.0
    r = q - np.floor(q)
    low = float(segment.low_v)
    high = float(segment.high_v)
    mid = (high + low) / 2.0
    half = (high - low) / 2.0
    if segment.mode == "sine":
        return mid + half * np.sin(2.0 * np.pi * q)
    if segment.mode == "square":
        return np.where(r < segment.duty, high, low)
    return low + (high - low) * (1.0 - np.abs(2.0 * r - 1.0))


@dataclass
class Recipe:
    """一份可保存、可编辑的波形定义（秒与伏特是固定单位）。"""

    points: int
    segments: list[Segment]
    display_time_unit: str = DEFAULT_TIME_UNIT

    def __post_init__(self) -> None:
        if isinstance(self.points, bool) or not isinstance(self.points, int):
            raise WaveformError(
                f"points must be an integer, got {self.points!r}.")
        if not (MIN_POINTS <= self.points <= MAX_POINTS):
            raise WaveformError(
                f"Points must be between {MIN_POINTS} and {MAX_POINTS:,}, "
                f"got {self.points}.")
        if not self.segments:
            raise WaveformError("A waveform needs at least one segment.")
        if self.display_time_unit not in TIME_UNITS:
            raise WaveformError(
                f"Unknown time unit {self.display_time_unit!r}; use one of "
                f"{tuple(TIME_UNITS)}.")

    # ---- 派生量 ------------------------------------------------------
    @property
    def period_s(self) -> float:
        return sum(segment.duration_s for segment in self.segments)

    @property
    def frequency_hz(self) -> float:
        return 1.0 / self.period_s

    @property
    def dt_s(self) -> float:
        return self.period_s / self.points

    @property
    def vmin_v(self) -> float:
        return min(segment.min_v for segment in self.segments)

    @property
    def vmax_v(self) -> float:
        return max(segment.max_v for segment in self.segments)

    @property
    def vpp_v(self) -> float:
        return self.vmax_v - self.vmin_v

    @property
    def offset_v(self) -> float:
        return (self.vmax_v + self.vmin_v) / 2.0

    # ---- 序列化 ------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "kind": KIND,
            "points": self.points,
            "display_time_unit": self.display_time_unit,
            "segments": [_segment_to_dict(s) for s in self.segments],
        }

    @classmethod
    def from_dict(cls, data) -> "Recipe":
        if not isinstance(data, dict):
            raise WaveformError("The configuration must be a JSON object.")
        version = data.get("schema_version")
        if version not in SUPPORTED_VERSIONS:
            raise WaveformError(
                f"Unsupported schema_version {version!r}; this build reads "
                f"versions {SUPPORTED_VERSIONS}.")
        kind = data.get("kind")
        if kind != KIND:
            raise WaveformError(
                f"Unsupported kind {kind!r}; expected {KIND!r}.")
        raw_segments = data.get("segments")
        if not isinstance(raw_segments, list):
            raise WaveformError("segments must be a list.")
        segments = [_segment_from_dict(item, version, index)
                    for index, item in enumerate(raw_segments, start=1)]
        return cls(points=data.get("points"), segments=segments,
                   display_time_unit=data.get("display_time_unit",
                                               DEFAULT_TIME_UNIT))

    def save(self, path) -> None:
        Path(path).write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")

    @classmethod
    def load(cls, path) -> "Recipe":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise WaveformError(f"Not valid JSON: {exc}") from exc
        return cls.from_dict(data)


# v2 里每种模式允许（且必需）的字段
_V2_REQUIRED = {
    "hold": ("duration_s", "level_v"),
    "ramp": ("duration_s", "start_v", "end_v"),
    "square": ("duration_s", "low_v", "high_v", "cycles", "phase_deg",
               "duty"),
    "triangle": ("duration_s", "low_v", "high_v", "cycles", "phase_deg"),
    "sine": ("duration_s", "low_v", "high_v", "cycles", "phase_deg"),
}
_V2_OPTIONAL = {
    "hold": (),
    "ramp": (),
    "square": (),
    "triangle": (),
    "sine": (),
}


def _segment_to_dict(segment: Segment) -> dict:
    if segment.mode == "hold":
        return {"mode": "hold", "duration_s": segment.duration_s,
                "level_v": float(segment.start_v)}
    if segment.mode == "ramp":
        return {"mode": "ramp", "duration_s": segment.duration_s,
                "start_v": float(segment.start_v),
                "end_v": float(segment.end_v)}
    out = {
        "mode": segment.mode,
        "duration_s": segment.duration_s,
        "low_v": float(segment.low_v),
        "high_v": float(segment.high_v),
        "cycles": int(segment.cycles),
        "phase_deg": float(segment.phase_deg),
    }
    if segment.mode == "square":
        out["duty"] = float(segment.duty)
    return out


def _segment_from_dict(item, version: int, index: int) -> Segment:
    if not isinstance(item, dict):
        raise WaveformError(f"Segment {index} must be an object.")
    mode = item.get("mode")
    if mode not in MODES:
        raise WaveformError(
            f"Segment {index}: unknown mode {mode!r}.")

    if version == 1:
        # v1 只有 hold / ramp。不接受新模式挤进旧格式。
        if mode not in ("hold", "ramp"):
            raise WaveformError(
                f"Segment {index}: mode {mode!r} needs schema_version 2.")
        for key in ("duration_s", "start_v", "end_v"):
            if key not in item:
                raise WaveformError(
                    f"Segment {index} is missing {key!r}.")
        return Segment(duration_s=item["duration_s"],
                       start_v=item["start_v"], end_v=item["end_v"],
                       mode=mode)

    # v2
    required = _V2_REQUIRED[mode]
    allowed = set(required) | {"mode"}
    for key in required:
        if key not in item:
            raise WaveformError(
                f"Segment {index} ({mode}) is missing {key!r}.")
    unknown = set(item) - allowed
    if unknown:
        raise WaveformError(
            f"Segment {index} ({mode}) has field(s) that do not belong to "
            f"this mode: {sorted(unknown)}. Remove them or fix the spelling.")

    if mode == "hold":
        return Segment(duration_s=item["duration_s"],
                       start_v=item["level_v"], mode="hold")
    if mode == "ramp":
        return Segment(duration_s=item["duration_s"],
                       start_v=item["start_v"], end_v=item["end_v"],
                       mode="ramp")
    return Segment(
        duration_s=item["duration_s"], mode=mode,
        low_v=item["low_v"], high_v=item["high_v"],
        cycles=item["cycles"], phase_deg=item["phase_deg"],
        duty=item.get("duty", 0.5),
    )


# ----------------------------------------------------------------------
@dataclass
class BuiltWaveform:
    """构建结果：可直接预览和上传。"""

    recipe: Recipe
    voltages: np.ndarray
    segment_points: list[int]
    segment_actual_s: list[float]
    boundaries: list[int]
    dac: list[int]
    wrap_jump_v: float
    segment_jumps: list[tuple[int, float, float]] = field(default_factory=list)
    #: 每段的段内频率（Hz）；Hold/Ramp 为 None
    segment_frequency_hz: list[float | None] = field(default_factory=list)
    #: 每段的每周期点数（可能不是整数）；非周期段为 None
    segment_points_per_cycle: list[float | None] = field(default_factory=list)
    #: 方波的实际采样高电平比例；其它为 None
    segment_high_fraction: list[float | None] = field(default_factory=list)

    @property
    def period_s(self) -> float:
        return self.recipe.period_s

    @property
    def frequency_hz(self) -> float:
        return self.recipe.frequency_hz

    @property
    def dt_s(self) -> float:
        return self.recipe.dt_s

    @property
    def vpp_v(self) -> float:
        return self.recipe.vpp_v

    @property
    def offset_v(self) -> float:
        return self.recipe.offset_v

    @property
    def vmin_v(self) -> float:
        return self.recipe.vmin_v

    @property
    def vmax_v(self) -> float:
        return self.recipe.vmax_v

    @property
    def points(self) -> int:
        return self.recipe.points

    @property
    def sample_min_v(self) -> float:
        return float(np.min(self.voltages))

    @property
    def sample_max_v(self) -> float:
        return float(np.max(self.voltages))

    def summary_lines(self) -> list[str]:
        lines = [
            f"Period T = {self.period_s * 1e6:.6g} µs   "
            f"f_repeat = {self.frequency_hz:.6g} Hz",
            f"Points N = {self.points}   "
            f"Δt = {self.dt_s * 1e6:.6g} µs",
            f"Defined range {self.vmin_v:g} … {self.vmax_v:g} V   "
            f"Vpp = {self.vpp_v:g} V   Offset = {self.offset_v:g} V",
            f"Sampled range {self.sample_min_v:.6g} … "
            f"{self.sample_max_v:.6g} V   "
            f"(samples need not reach the defined endpoints)",
        ]
        for index, (segment, count, actual) in enumerate(
                zip(self.recipe.segments, self.segment_points,
                    self.segment_actual_s), start=1):
            requested = segment.duration_s * 1e6
            shown = actual * 1e6
            delta = "" if abs(requested - shown) < 1e-12 else \
                f"   (requested {requested:.6g} µs)"
            line = (f"  seg {index} ({segment.mode}): {count} pts, "
                    f"{shown:.6g} µs{delta}")
            frequency = self.segment_frequency_hz[index - 1]
            if frequency is not None:
                per_cycle = self.segment_points_per_cycle[index - 1]
                line += (f", {segment.cycles} cyc, "
                         f"f_seg = {frequency:.6g} Hz, "
                         f"{per_cycle:.6g} pts/cycle")
            fraction = self.segment_high_fraction[index - 1]
            if fraction is not None:
                line += (f", sampled high {fraction * 100:.4g}% "
                         f"(requested {segment.duty * 100:.4g}%)")
            lines.append(line)
        if abs(self.wrap_jump_v) > _EPS:
            lines.append(f"  period boundary jumps {self.wrap_jump_v:+g} V")
        for index, before, after in self.segment_jumps:
            lines.append(
                f"  jump before seg {index + 1}: {before:g} → {after:g} V")
        return lines


# ----------------------------------------------------------------------
def quantise_boundaries(recipe: Recipe) -> list[int]:
    """把每段时长换算成点索引，累计量化以保证总数恰好为 N。"""
    total = recipe.period_s
    if not math.isfinite(total) or total <= 0:
        raise WaveformError("The total period must be a positive finite value.")
    n = recipe.points
    boundaries = [0]
    cumulative = 0.0
    for segment in recipe.segments[:-1]:
        cumulative += segment.duration_s
        index = int(math.floor(n * cumulative / total + 0.5))
        boundaries.append(index)
    boundaries.append(n)
    if boundaries != sorted(set(boundaries)):
        raise WaveformError(
            "The segment boundaries are not strictly increasing; the "
            "durations are too close for this many points.")
    return boundaries


def _check_sampling(recipe: Recipe, boundaries: list[int],
                    voltages: np.ndarray) -> None:
    """逐段检查采样质量。**先分配点数，再检查**。"""
    for index, segment in enumerate(recipe.segments):
        count = boundaries[index + 1] - boundaries[index]
        minimum = 2 if segment.mode == "ramp" else 1
        if count < minimum:
            needed = ("a ramp needs at least 2 points" if minimum == 2
                      else "a hold needs at least 1 point")
            raise WaveformError(
                f"Segment {index + 1} ({segment.mode}, "
                f"{segment.duration_s * 1e6:.6g} µs) got {count} of "
                f"{minimum} required points — {needed}. Increase Points "
                f"or lengthen that segment.")

        if not segment.is_periodic:
            continue

        cycles = segment.cycles
        if count <= 2 * cycles:
            raise WaveformError(
                f"Segment {index + 1} ({segment.mode}) has {count} points "
                f"for {cycles} cycle(s); that fails the Nyquist condition "
                f"(points > 2 × cycles). Increase Points or reduce Cycles.")
        actual_duration = count * recipe.dt_s
        per_cycle = count / cycles
        if per_cycle < MIN_POINTS_PER_CYCLE:
            raise WaveformError(
                f"Segment {index + 1} ({segment.mode}) gets {per_cycle:.3g} "
                f"points per cycle, but at least {MIN_POINTS_PER_CYCLE} are "
                f"required. Increase Points, reduce Cycles, or lengthen the "
                f"segment.")

        if segment.mode == "square":
            # 高／低电平时长必须各能容纳至少一个采样间隔。否则边沿
            # 会被采样量化成一整格 —— 请求 0.1 % 占空比会变成 1 %，
            # 波形与填写值完全不是一回事。
            cycle_duration = actual_duration / cycles
            dt = recipe.dt_s
            high_s = segment.duty * cycle_duration
            low_s = (1.0 - segment.duty) * cycle_duration
            if high_s < dt - 1e-18 or low_s < dt - 1e-18:
                raise WaveformError(
                    f"Segment {index + 1} (square): duty {segment.duty:.4g} "
                    f"gives a high level of {high_s * 1e6:.4g} µs and a low "
                    f"level of {low_s * 1e6:.4g} µs, but one sample interval "
                    f"is {dt * 1e6:.4g} µs. Both levels must span at least "
                    f"one sample. Increase Points, reduce Cycles, or adjust "
                    f"Duty.")
            block = voltages[boundaries[index]:boundaries[index + 1]]
            high_count = int(np.sum(block >= float(segment.high_v) - _EPS))
            low_count = int(block.size - high_count)
            if high_count < 1 or low_count < 1:
                raise WaveformError(
                    f"Segment {index + 1} (square) does not sample both "
                    f"levels: {high_count} high, {low_count} low. Increase "
                    f"Points, reduce Cycles, or adjust Duty.")


def build(recipe: Recipe) -> BuiltWaveform:
    """把 recipe 展开成逐点电压、DAC 码和摘要。"""
    if recipe.vpp_v <= 0:
        raise WaveformError(
            "Every segment sits at the same voltage, so Vpp is 0. Use the "
            "channel's DC output instead of an arbitrary waveform.")

    boundaries = quantise_boundaries(recipe)
    n = recipe.points
    voltages = np.empty(n, dtype=float)
    segment_points: list[int] = []
    segment_actual: list[float] = []
    segment_freq: list[float | None] = []
    segment_per_cycle: list[float | None] = []
    segment_high: list[float | None] = []
    dt = recipe.dt_s

    for position, segment in enumerate(recipe.segments):
        start, stop = boundaries[position], boundaries[position + 1]
        count = stop - start
        segment_points.append(count)
        segment_actual.append(count * dt)
        if segment.mode == "hold":
            voltages[start:stop] = float(segment.start_v)
            segment_freq.append(None)
            segment_per_cycle.append(None)
            segment_high.append(None)
        elif segment.mode == "ramp":
            j = np.arange(count, dtype=float)
            span = float(segment.end_v) - float(segment.start_v)
            voltages[start:stop] = float(segment.start_v) + span * j / count
            segment_freq.append(None)
            segment_per_cycle.append(None)
            segment_high.append(None)
        else:
            block = _periodic_voltages(segment, count)
            voltages[start:stop] = block
            actual_duration = count * dt
            segment_freq.append(segment.cycles / actual_duration)
            segment_per_cycle.append(count / segment.cycles)
            if segment.mode == "square":
                high_count = int(np.sum(
                    block >= float(segment.high_v) - _EPS))
                segment_high.append(high_count / count)
            else:
                segment_high.append(None)

    if not np.all(np.isfinite(voltages)):
        raise WaveformError("The generated waveform contains non-finite values.")

    _check_sampling(recipe, boundaries, voltages)

    segment_jumps: list[tuple[int, float, float]] = []
    for position in range(len(recipe.segments) - 1):
        before = recipe.segments[position].end_voltage()
        after = recipe.segments[position + 1].start_voltage()
        if abs(before - after) > _EPS:
            segment_jumps.append((position, before, after))
    wrap_jump = (recipe.segments[0].start_voltage()
                 - recipe.segments[-1].end_voltage())

    dac = _voltages_to_dac(voltages, recipe.vmin_v, recipe.vmax_v,
                           recipe.offset_v)
    return BuiltWaveform(
        recipe=recipe, voltages=voltages, segment_points=segment_points,
        segment_actual_s=segment_actual, boundaries=boundaries, dac=dac,
        wrap_jump_v=wrap_jump, segment_jumps=segment_jumps,
        segment_frequency_hz=segment_freq,
        segment_points_per_cycle=segment_per_cycle,
        segment_high_fraction=segment_high,
    )


def _voltages_to_dac(voltages: np.ndarray, vmin: float, vmax: float,
                     offset: float) -> list[int]:
    """按定义范围把电压映射到 DAC 码（不按数组峰值归一化）。"""
    vpp = vmax - vmin
    if vpp <= 0:
        raise WaveformError("Vpp must be positive to map voltages to DAC codes.")
    scaled = (voltages - offset) / (vpp / 2.0)
    tolerance = 1e-6
    if float(np.min(scaled)) < -1.0 - tolerance or \
            float(np.max(scaled)) > 1.0 + tolerance:
        raise WaveformError(
            "A sample lies outside the defined voltage range "
            f"[{vmin:g}, {vmax:g}] V; the mapping cannot represent it.")
    scaled = np.clip(scaled, -1.0, 1.0)
    codes = np.rint((scaled + 1.0) * (DAC_MAX / 2.0))
    return [int(value) for value in np.clip(codes, DAC_MIN, DAC_MAX)]


# ----------------------------------------------------------------------
def voltages_from_dac(dac, vmin: float, vmax: float) -> np.ndarray:
    """把 DAC 码还原成电压 —— 用于核对回读内容。"""
    vpp = vmax - vmin
    offset = (vmax + vmin) / 2.0
    codes = np.asarray(dac, dtype=float)
    scaled = codes / (DAC_MAX / 2.0) - 1.0
    return offset + (vpp / 2.0) * scaled


def default_recipe() -> Recipe:
    """默认示例：0 V 100 µs、1 V 200 µs、0 V 700 µs，1000 点。"""
    return Recipe(points=1000, segments=[
        Segment(100e-6, 0.0, 0.0, "hold"),
        Segment(200e-6, 1.0, 1.0, "hold"),
        Segment(700e-6, 0.0, 0.0, "hold"),
    ])
