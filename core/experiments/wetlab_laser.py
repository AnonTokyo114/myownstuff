"""Wetlab Laser — Power vs Voltage 的类型注册与参数校验。

这是**第一个**注册实验，也是框架的示例。它声明自己需要的仪器角色
（一个模拟输出 + 一台功率计）、参数结构和运行能力；框架本身不认识
"DAQ"或"功率计"这些词。

参数结构::

    sweep:
        start_v / stop_v / step_v        范围扫描，step_v 必须为正
        voltage_points_v   [float, ...]  旧格式/自定义列表；存在时优先使用
        final_voltage_v    float          结束时归零前先回到这里（可选）

    settling:
        minimum_wait_s             float  >= 0
        window_readings            int    >= 2
        relative_std_tolerance     float  >= 0
        absolute_std_tolerance_w   float | null
        relative_drift_tolerance   float  >= 0
        absolute_drift_tolerance_w float | null
        consecutive_stable_windows int    >= 1
        timeout_s                  float  > 0

    acquisition:
        valid_readings_per_point   int    >= 1
        read_interval_s            float | null  >= 0
        monitor_stability_during_acquisition  bool
"""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Any

from core.experiments.laser_power_curve import StabilitySettings, SweepPlan
from core.experiments.registry import ExperimentType, InstrumentRole, register

TYPE_KEY = "wetlab_laser_power_vs_voltage"
MAX_SWEEP_POINTS = 100_000


def _require(mapping: dict[str, Any], key: str, where: str) -> Any:
    if key not in mapping:
        raise ValueError(f"{where} 缺少字段 {key!r}。")
    return mapping[key]


def _number(value: Any, where: str, *, minimum: float | None = None,
            positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{where} 必须是数字，得到 {value!r}。")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{where} 必须是有限数，得到 {value!r}。")
    if positive and value <= 0:
        raise ValueError(f"{where} 必须为正，得到 {value!r}。")
    if minimum is not None and value < minimum:
        raise ValueError(f"{where} 不能小于 {minimum}，得到 {value!r}。")
    return value


def _optional_number(value: Any, where: str) -> float | None:
    if value is None:
        return None
    return _number(value, where, minimum=0.0)


def voltage_points_from(sweep: dict[str, Any]) -> list[float]:
    """展开电压计划，范围扫描始终包含终点，最后一步可小于 step。

    显式列表优先：旧文件经默认值合并后可能同时带有范围默认值，
    不能因此把用户原有的非均匀/往返扫描替换掉。
    用十进制生成点，避免 arange 的端点超调和浮点累计误差。
    """
    if not isinstance(sweep, dict):
        raise ValueError("parameters.sweep must be an object.")
    if "voltage_points_v" in sweep:
        points = sweep["voltage_points_v"]
        if not isinstance(points, list) or not points:
            raise ValueError("sweep.voltage_points_v must be a non-empty list.")
        if len(points) > MAX_SWEEP_POINTS:
            raise ValueError(f"Use at most {MAX_SWEEP_POINTS:,} voltage points.")
        return [_number(point, f"Voltage point {index}")
                for index, point in enumerate(points, start=1)]

    values = {}
    for key in ("start_v", "stop_v", "step_v"):
        if key not in sweep:
            raise ValueError(f"sweep.{key} is required for a voltage range.")
        try:
            values[key] = _number(sweep[key], f"sweep.{key}",
                                  positive=(key == "step_v"))
        except ValueError as exc:
            required = "a positive finite number" if key == "step_v" else "a finite number"
            raise ValueError(f"sweep.{key} must be {required}.") from exc
    with localcontext() as context:
        context.prec = 40
        start = Decimal(str(values["start_v"]))
        stop = Decimal(str(values["stop_v"]))
        step = Decimal(str(values["step_v"]))
        span = abs(stop - start)
        if span / step > MAX_SWEEP_POINTS - 1:
            raise ValueError(
                f"The range exceeds {MAX_SWEEP_POINTS:,} points. "
                "Increase the voltage step.")
        full_steps = int(span // step)
        direction = Decimal(1) if stop >= start else Decimal(-1)
        points = [float(start + direction * step * index)
                  for index in range(full_steps + 1)]
        if start + direction * step * full_steps != stop:
            points.append(values["stop_v"])
    if any((b <= a if direction > 0 else b >= a)
           for a, b in zip(points, points[1:])):
        raise ValueError("The voltage step is too small to produce distinct values.")
    return points


def validate_parameters(parameters: dict[str, Any]) -> None:
    """校验 wetlab laser 的 parameters。消息面向用户。"""
    sweep = _require(parameters, "sweep", "parameters")
    if not isinstance(sweep, dict):
        raise ValueError("parameters.sweep 必须是对象。")
    voltage_points_from(sweep)

    settling = parameters.get("settling", {})
    if not isinstance(settling, dict):
        raise ValueError("parameters.settling 必须是对象。")
    if "minimum_wait_s" in settling:
        _number(settling["minimum_wait_s"], "settling.minimum_wait_s",
                minimum=0.0)
    if "window_readings" in settling:
        window = _number(settling["window_readings"],
                         "settling.window_readings", minimum=2)
        if int(window) != window:
            raise ValueError("settling.window_readings 必须是整数。")
    if "consecutive_stable_windows" in settling:
        count = _number(settling["consecutive_stable_windows"],
                        "settling.consecutive_stable_windows", minimum=1)
        if int(count) != count:
            raise ValueError(
                "settling.consecutive_stable_windows 必须是整数。")
    if "timeout_s" in settling:
        _number(settling["timeout_s"], "settling.timeout_s", positive=True)
    for name in ("relative_std_tolerance", "relative_drift_tolerance"):
        if name in settling:
            _number(settling[name], f"settling.{name}", minimum=0.0)
    for name in ("absolute_std_tolerance_w", "absolute_drift_tolerance_w"):
        if name in settling:
            _optional_number(settling[name], f"settling.{name}")

    acquisition = parameters.get("acquisition", {})
    if not isinstance(acquisition, dict):
        raise ValueError("parameters.acquisition 必须是对象。")
    if "valid_readings_per_point" in acquisition:
        count = _number(acquisition["valid_readings_per_point"],
                        "acquisition.valid_readings_per_point", minimum=1)
        if int(count) != count:
            raise ValueError(
                "acquisition.valid_readings_per_point 必须是整数。")
    if "read_interval_s" in acquisition:
        _optional_number(acquisition["read_interval_s"],
                         "acquisition.read_interval_s")


DEFAULT_PARAMETERS: dict[str, Any] = {
    "sweep": {
        "start_v": 0.95,
        "stop_v": 5.0,
        "step_v": 0.05,
        "final_voltage_v": 0.0,
    },
    "settling": {
        "minimum_wait_s": 1.0,
        "window_readings": 20,
        "relative_std_tolerance": 0.01,
        "absolute_std_tolerance_w": 1e-5,
        "relative_drift_tolerance": 0.01,
        "absolute_drift_tolerance_w": 1e-5,
        "consecutive_stable_windows": 3,
        "timeout_s": 30.0,
    },
    "acquisition": {
        "valid_readings_per_point": 200,
        "read_interval_s": None,
        "monitor_stability_during_acquisition": True,
    },
}


def stability_from(parameters: dict[str, Any]) -> StabilitySettings:
    """从 parameters 构造稳定判定设置（缺省用默认值）。"""
    settling = parameters.get("settling", {})
    defaults = DEFAULT_PARAMETERS["settling"]
    return StabilitySettings(
        window_readings=int(settling.get("window_readings",
                                         defaults["window_readings"])),
        relative_std_tolerance=float(
            settling.get("relative_std_tolerance",
                         defaults["relative_std_tolerance"])),
        absolute_std_tolerance_w=settling.get(
            "absolute_std_tolerance_w", defaults["absolute_std_tolerance_w"]),
        relative_drift_tolerance=float(
            settling.get("relative_drift_tolerance",
                         defaults["relative_drift_tolerance"])),
        absolute_drift_tolerance_w=settling.get(
            "absolute_drift_tolerance_w",
            defaults["absolute_drift_tolerance_w"]),
        consecutive_stable_windows=int(
            settling.get("consecutive_stable_windows",
                         defaults["consecutive_stable_windows"])),
        timeout_s=float(settling.get("timeout_s", defaults["timeout_s"])),
        minimum_wait_s=float(settling.get("minimum_wait_s",
                                          defaults["minimum_wait_s"])),
    )


def sweep_from(parameters: dict[str, Any]) -> SweepPlan:
    """从 parameters 构造扫描计划。"""
    sweep = parameters.get("sweep", {})
    acquisition = parameters.get("acquisition", {})
    defaults = DEFAULT_PARAMETERS["acquisition"]
    return SweepPlan(
        voltages=voltage_points_from(sweep),
        valid_readings_per_point=int(
            acquisition.get("valid_readings_per_point",
                            defaults["valid_readings_per_point"])),
        read_interval_s=(None if acquisition.get("read_interval_s") is None
                         else float(acquisition["read_interval_s"])),
        monitor_stability_during_acquisition=bool(
            acquisition.get("monitor_stability_during_acquisition",
                            defaults["monitor_stability_during_acquisition"])),
    )


# ----------------------------------------------------------------------
register(ExperimentType(
    key=TYPE_KEY,
    title="Wetlab Laser — Power vs Voltage",
    description=(
        "逐个电压点设置 DAQ 的模拟输出，等读数稳定后采集一批功率读数，"
        "得到平均光功率随控制电压变化的曲线。"),
    instruments=(
        InstrumentRole(
            key="daq", label="DAQ (analog output)",
            required=True,
            hint="提供控制电压的模拟输出通道"),
        InstrumentRole(
            key="power_meter", label="Power meter (PM100D)",
            required=True,
            hint="读取光功率"),
    ),
    default_parameters=DEFAULT_PARAMETERS,
    supports=("pause_resume",),
    help_path="experiments/wetlab_laser/README.md",
    validator=validate_parameters,
))

