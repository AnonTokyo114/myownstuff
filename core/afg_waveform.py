"""AFG3102 分段波形编辑器：分段、量化、电压映射。

**纯逻辑** —— 不含 Qt，不做任何 I/O。界面只负责收集分段时间和电压、
预览结果、把构建好的波形交给驱动的上传路径。

约定的核心是三条：

1. **Points 是一个完整周期的等间隔采样点数**（不是周期数、不是脉冲数）。
   ``T = sum(duration)``、``f = 1/T``、``Δt = T/N``、``t[k] = k·Δt``。

2. **段边界按累计时长量化**。逐段独立 round 会让总点数不等于 N
   （N=10、时长 [1.4,1.4,1.4,5.8] µs 时独立 round 得到 1+1+1+6=9）。
   这里用 ``b[i] = floor(N·cum/T + 0.5)``、``b[last] = N``。

3. **电压按定义范围映射，不按数组峰值归一化**。Ramp 的终点可能不在
   采样数组里、段间也可能有跳变，所以采样出来的数据未必达到 ±1。
   再除以峰值会改变用户填写的电平。这里的 DAC 映射只除 ``Vpp/2``。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

#: 配置文件格式版本
SCHEMA_VERSION = 1

#: 配置文件的类型标识
KIND = "afg3102_piecewise"

#: 支持的段类型
MODES = ("hold", "ramp")

#: 显示用时间单位 -> 秒
TIME_UNITS = {"ns": 1e-9, "us": 1e-6, "ms": 1e-3, "s": 1.0}
DEFAULT_TIME_UNIT = "us"

#: 点数范围（与驱动保持一致）
MIN_POINTS = 2
MAX_POINTS = 131_072

#: DAC 编码范围（沿用驱动的手册示例范围）
DAC_MIN = 0
DAC_MAX = 16_382

#: 浮点比较的容差（电压在 [-1, 1] 归一化空间里）
_EPS = 1e-9


class WaveformError(ValueError):
    """分段定义、量化或电压映射不合法。消息面向用户。"""


@dataclass(frozen=True)
class Segment:
    """一段：在 duration_s 内保持或从一个电压线性过渡到另一个。"""

    duration_s: float
    start_v: float
    end_v: float
    mode: str = "hold"

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise WaveformError(
                f"Unknown segment mode {self.mode!r}; use one of {MODES}.")
        for name, value in (("duration_s", self.duration_s),
                            ("start_v", self.start_v),
                            ("end_v", self.end_v)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise WaveformError(f"{name} must be a number, got {value!r}.")
            if not math.isfinite(float(value)):
                raise WaveformError(f"{name} must be finite, got {value!r}.")
        if self.duration_s <= 0:
            raise WaveformError(
                f"Segment duration must be positive, got {self.duration_s!r}.")
        if self.mode == "hold" and self.end_v != self.start_v:
            raise WaveformError(
                "A hold segment has equal start and end voltage; use ramp "
                f"instead (got {self.start_v} → {self.end_v}).")

    @property
    def min_v(self) -> float:
        return min(self.start_v, self.end_v)

    @property
    def max_v(self) -> float:
        return max(self.start_v, self.end_v)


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
            "segments": [
                {
                    "duration_s": segment.duration_s,
                    "start_v": segment.start_v,
                    "end_v": segment.end_v,
                    "mode": segment.mode,
                }
                for segment in self.segments
            ],
        }

    @classmethod
    def from_dict(cls, data) -> "Recipe":
        if not isinstance(data, dict):
            raise WaveformError("The configuration must be a JSON object.")
        version = data.get("schema_version")
        if version != SCHEMA_VERSION:
            raise WaveformError(
                f"Unsupported schema_version {version!r}; this build reads "
                f"version {SCHEMA_VERSION}.")
        kind = data.get("kind")
        if kind != KIND:
            raise WaveformError(
                f"Unsupported kind {kind!r}; expected {KIND!r}.")
        points = data.get("points")
        raw_segments = data.get("segments")
        if not isinstance(raw_segments, list):
            raise WaveformError("segments must be a list.")
        segments = []
        for index, item in enumerate(raw_segments, start=1):
            if not isinstance(item, dict):
                raise WaveformError(f"Segment {index} must be an object.")
            for key in ("duration_s", "start_v", "end_v", "mode"):
                if key not in item:
                    raise WaveformError(
                        f"Segment {index} is missing {key!r}.")
            segments.append(Segment(
                duration_s=item["duration_s"],
                start_v=item["start_v"],
                end_v=item["end_v"],
                mode=item["mode"],
            ))
        return cls(points=points, segments=segments,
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


@dataclass
class BuiltWaveform:
    """构建结果：可直接预览和上传。"""

    recipe: Recipe
    #: 每点的电压（V），长度 = points
    voltages: np.ndarray
    #: 每段实际分配到的点数
    segment_points: list[int]
    #: 每段量化后的实际时长（秒）
    segment_actual_s: list[float]
    #: 段边界索引，长度 = 段数 + 1，首 0 尾 N
    boundaries: list[int]
    #: DAC 码，长度 = points
    dac: list[int]
    #: 周期边界处是否跳变，以及跳变量
    wrap_jump_v: float
    #: 段间跳变：[(段索引, 跳变前的电压, 跳变后的电压), ...]
    segment_jumps: list[tuple[int, float, float]] = field(default_factory=list)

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
        """给界面显示的一组只读摘要。"""
        lines = [
            f"Period T = {self.period_s * 1e6:.6g} µs   "
            f"f = {self.frequency_hz:.6g} Hz",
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
            lines.append(
                f"  seg {index}: {count} pts, {shown:.6g} µs{delta}")
        if abs(self.wrap_jump_v) > _EPS:
            lines.append(
                f"  period boundary jumps {self.wrap_jump_v:+g} V")
        for index, before, after in self.segment_jumps:
            lines.append(
                f"  jump before seg {index + 1}: {before:g} → {after:g} V")
        return lines


# ----------------------------------------------------------------------
def quantise_boundaries(recipe: Recipe) -> list[int]:
    """把每段时长换算成点索引，累计量化以保证总数恰好为 N。

    ``b[i] = floor(N·cum/T + 0.5)``，最后一段强制到 N。
    任何一段分配到的点数不满足最小值（Hold ≥ 1、Ramp ≥ 2）就报错 ——
    不偷偷删段、不把零点段改成 1 点、也不改变总周期。
    """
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

    for position, segment in enumerate(recipe.segments):
        count = boundaries[position + 1] - boundaries[position]
        minimum = 2 if segment.mode == "ramp" else 1
        if count < minimum:
            needed = ("a ramp needs at least 2 points" if minimum == 2
                      else "a hold needs at least 1 point")
            raise WaveformError(
                f"Segment {position + 1} ({segment.mode}, "
                f"{segment.duration_s * 1e6:.6g} µs) got {count} of "
                f"{minimum} required points — {needed}. Increase Points "
                f"or lengthen that segment.")
    if boundaries != sorted(set(boundaries)):
        raise WaveformError(
            "The segment boundaries are not strictly increasing; the "
            "durations are too close for this many points.")
    return boundaries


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
    dt = recipe.dt_s

    for position, segment in enumerate(recipe.segments):
        start, stop = boundaries[position], boundaries[position + 1]
        count = stop - start
        segment_points.append(count)
        segment_actual.append(count * dt)
        if segment.mode == "hold":
            voltages[start:stop] = segment.start_v
        else:
            j = np.arange(count, dtype=float)
            span = segment.end_v - segment.start_v
            # 半开区间：j 取 0..m-1，终点电压落在下一段的边界时间上，
            # 不额外插入一个终点样本
            voltages[start:stop] = segment.start_v + span * j / count

    if not np.all(np.isfinite(voltages)):
        raise WaveformError("The generated waveform contains non-finite values.")

    segment_jumps: list[tuple[int, float, float]] = []
    for position in range(len(recipe.segments) - 1):
        before = recipe.segments[position].end_v
        after = recipe.segments[position + 1].start_v
        if abs(before - after) > _EPS:
            segment_jumps.append((position, before, after))
    wrap_jump = recipe.segments[0].start_v - recipe.segments[-1].end_v

    dac = _voltages_to_dac(voltages, recipe.vmin_v, recipe.vmax_v,
                           recipe.offset_v)
    return BuiltWaveform(
        recipe=recipe, voltages=voltages, segment_points=segment_points,
        segment_actual_s=segment_actual, boundaries=boundaries, dac=dac,
        wrap_jump_v=wrap_jump, segment_jumps=segment_jumps,
    )


def _voltages_to_dac(voltages: np.ndarray, vmin: float, vmax: float,
                     offset: float) -> list[int]:
    """按定义范围把电压映射到 DAC 码。

    **不按数组峰值归一化**：``s`` 只除 ``Vpp/2``，所以用户填的绝对电压
    就是上传后重建出来的电压。允许浮点舍入量级的越界，真越界就报错，
    不静默截断。
    """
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
