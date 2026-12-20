"""Bounded wetlab power trim: fit -> rest -> measure -> adjust AO.

Qt-free runner. All device calls occur in the caller's worker thread. The
voltage remains on one increasing branch of the supplied calibration; a noisy
batch never relaxes the target-error tolerance. Completion/Stop attempts 0 V.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
import time
from typing import Any

from core.experiments.laser_calibration import CALIBRATION_ID, setting_for_power, slope_at
from core.experiments.laser_power_curve import (
    LaserPowerRunner, PointFailed, PointResult, StabilityJudge,
    StabilitySettings, SweepPlan, _Paused, _sample_std,
)
from core.experiments.registry import ExperimentType, InstrumentRole, register
from core.experiments.results import RAW_HEADER, ResultWriter

TYPE_KEY = "wetlab_laser_power_trim"


@dataclass
class PowerTrimPlan:
    calibration_id: str = CALIBRATION_ID
    targets_w: tuple[float, ...] = (1.0,)
    rest_period_s: float = 30.0
    rest_after_trim_s: float = 15.0
    readings_per_pass: int = 20
    read_interval_s: float = 1.0
    relative_power_tolerance: float = .01
    absolute_power_tolerance_w: float = .001
    relative_std_tolerance: float = .02
    absolute_std_tolerance_w: float = 1e-5
    relative_drift_tolerance: float = .02
    absolute_drift_tolerance_w: float = 1e-5
    gain: float = .5
    max_iterations: int = 5
    max_voltage_step_v: float = .01
    max_voltage_trim_v: float = .05
    min_voltage_v: float = .95
    max_voltage_v: float = 4.664
    timeout_s: float = 300.0

    def __post_init__(self):
        if self.calibration_id != CALIBRATION_ID:
            raise ValueError(f"Unsupported calibration_id; expected {CALIBRATION_ID!r}.")
        if not isinstance(self.targets_w, (list, tuple)) or not 1 <= len(self.targets_w) <= 1000:
            raise ValueError("targets_w must contain 1--1000 powers in W.")
        self.targets_w = tuple(_number(p, "target power") for p in self.targets_w)
        for name, maximum, minimum in (("readings_per_pass", 10000, 2),
                                       ("max_iterations", 1000, 1)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
                raise ValueError(f"{name} must be an integer in [{minimum}, {maximum}].")
        for name in self.__dataclass_fields__:
            if name in ("calibration_id", "targets_w", "readings_per_pass", "max_iterations"):
                continue
            value = _number(getattr(self, name), name)
            if value < 0:
                raise ValueError(f"{name} must be non-negative.")
            setattr(self, name, value)
        if not 0 < self.gain <= 1:
            raise ValueError("gain must be in (0, 1].")
        if min(self.max_voltage_step_v, self.max_voltage_trim_v, self.timeout_s) <= 0:
            raise ValueError("Voltage step, trim window and timeout must be positive.")
        if not 0 <= self.min_voltage_v < self.max_voltage_v <= 5:
            raise ValueError("Require 0 <= min_voltage_v < max_voltage_v <= 5.")
        for target in self.targets_w:
            fit = setting_for_power(target)
            if not self.min_voltage_v <= fit.voltage_v <= self.max_voltage_v:
                raise ValueError(f"The fit for {target:g} W is outside your voltage bounds.")

    def voltage_bounds(self, target):
        fit = setting_for_power(target)
        return (max(self.min_voltage_v, fit.branch_low_v,
                    fit.voltage_v - self.max_voltage_trim_v),
                min(self.max_voltage_v, fit.branch_high_v,
                    fit.voltage_v + self.max_voltage_trim_v))


def _number(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    try:
        value = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite number.") from exc
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number.")
    return value


def plan_from(parameters: dict[str, Any]) -> PowerTrimPlan:
    try:
        return PowerTrimPlan(**parameters)
    except TypeError as exc:
        raise ValueError(f"Unknown or invalid power-trim parameter: {exc}") from exc


def validate_parameters(parameters):
    plan_from(parameters)


DEFAULT_PARAMETERS = asdict(PowerTrimPlan())
DEFAULT_PARAMETERS["targets_w"] = list(DEFAULT_PARAMETERS["targets_w"])


@dataclass
class PowerTrimResult(PointResult):
    target_power_w: float = 0.0
    iteration: int = 0
    initial_voltage_v: float = 0.0
    error_w: float = math.nan
    recorded: bool = False

    def as_row(self):
        row = super().as_row()
        row.update(target_power_w=self.target_power_w, iteration=self.iteration,
                   initial_voltage_v=self.initial_voltage_v, error_w=self.error_w,
                   attempt=self.restarts, message=self.message)
        return row


class PowerTrimWriter(ResultWriter):
    """Each summary row is one iteration, not one completed target."""
    raw_header = RAW_HEADER + ["target_power_w", "iteration"]
    summary_header = ["point_index", "attempt", "target_power_w", "iteration",
                      "initial_voltage_v", "voltage_v", "mean_power_w",
                      "sd_power_w", "error_w", "valid_n", "status", "duration_s",
                      "message"]

    def raw(self, *, point, voltage, power, phase, status="ok", attempt=0,
            target_power_w, iteration):
        self._raw_writer.writerow([
            time.strftime("%Y-%m-%dT%H:%M:%S"), f"{self.elapsed():.6f}", point,
            attempt, f"{voltage:.12g}", f"{power:.12g}", phase, status,
            f"{target_power_w:.12g}", iteration])
        self._raw_file.flush()

    def iteration(self, result):
        row = result.as_row()
        self._summary_writer.writerow([row[name] for name in self.summary_header])
        self._summary_file.flush()


class LaserPowerTrimRunner(LaserPowerRunner):
    """Reuse existing stop/pause/zero semantics and device interfaces.

    Pause zeros AO; Resume restarts this target from the fit and a fresh rest
    period. The final voltage is recorded but is NOT left on after completion.
    """
    def __init__(self, *, daq, meter, writer, plan: PowerTrimPlan,
                 on_iteration=None, **callbacks):
        self.trim_plan = plan
        self.on_iteration = on_iteration
        self._deadline = None
        self._pause_zero_ok = None
        stability = StabilitySettings(
            window_readings=plan.readings_per_pass,
            relative_std_tolerance=plan.relative_std_tolerance,
            absolute_std_tolerance_w=plan.absolute_std_tolerance_w,
            relative_drift_tolerance=plan.relative_drift_tolerance,
            absolute_drift_tolerance_w=plan.absolute_drift_tolerance_w,
            consecutive_stable_windows=1, timeout_s=plan.timeout_s,
            minimum_wait_s=plan.rest_period_s)
        sweep = SweepPlan([setting_for_power(p).voltage_v for p in plan.targets_w],
                          valid_readings_per_point=plan.readings_per_pass,
                          read_interval_s=plan.read_interval_s)
        super().__init__(daq=daq, meter=meter, writer=writer, plan=sweep,
                         stability=stability, **callbacks)

    def _run_point_with_pause(self, index, voltage):
        result = super()._run_point_with_pause(index, voltage)
        if not isinstance(result, PowerTrimResult):
            fields = vars(result).copy()
            fields["voltage_v"] = 0.0 if self._pause_zero_ok is True else math.nan
            result = PowerTrimResult(
                **fields, target_power_w=self.trim_plan.targets_w[index-1],
                initial_voltage_v=voltage)
        return result

    def _zero_after_pause(self):
        zeroed = super()._zero_after_pause()
        self._pause_zero_ok = zeroed
        if zeroed is not True:
            self.cancel.set()  # do not resume AO after an unconfirmed shutdown
        return zeroed

    def _write_summary(self, result):
        if not result.recorded:
            self._record(result)

    def _record(self, result):
        if self.writer is not None:
            self.writer.iteration(result)
        result.recorded = True
        if self.on_iteration is not None:
            self.on_iteration(result)

    def _check_control(self):
        super()._check_control()
        if self._deadline is not None and time.monotonic() >= self._deadline:
            raise PointFailed("target timeout")

    def _sleep(self, seconds):
        self._check_control()
        remaining = self._deadline - time.monotonic() if self._deadline is not None else seconds
        finished = super()._sleep(min(seconds, max(0, remaining)))
        self._check_control()
        return finished

    def _run_point(self, index, voltage):
        target = self.trim_plan.targets_w[index-1]
        settings = self.trim_plan
        initial = voltage
        requested = initial
        voltage = math.nan  # no AO write has been confirmed for this target yet
        low, high = settings.voltage_bounds(target)
        started = time.monotonic()
        self._deadline = started + settings.timeout_s
        mean, sd, count, iteration = math.nan, math.nan, 0, 0

        def result(status, message=""):
            return PowerTrimResult(
                index, voltage, mean, sd, count, status,
                time.monotonic()-started, message, self._attempt,
                target_power_w=target, iteration=iteration,
                initial_voltage_v=initial,
                error_w=mean-target if math.isfinite(mean) else math.nan)
        try:
            for iteration in range(1, settings.max_iterations+1):
                mean, sd, count = math.nan, math.nan, 0
                self._check_control()
                self._status(f"Target {index}: {target:g} W, iteration {iteration}, "
                             f"requesting {requested:.6g} V")
                applied = self._write_voltage(requested, index)
                if applied is None:
                    return result("failed", "voltage write failed")
                voltage = applied
                if not math.isfinite(applied) or not math.isclose(applied, requested, abs_tol=1e-9, rel_tol=0):
                    return result("failed", "DAQ did not accept the requested voltage")
                self._sleep(settings.rest_period_s if iteration == 1
                            else settings.rest_after_trim_s)
                values, verdict = self._sample_batch(index, target, iteration, voltage)
                count = len(values)
                mean, sd = sum(values)/count, _sample_std(values)
                self._check_control()
                if not verdict.stable:
                    return result("unstable", verdict.reason)
                error = target - mean
                allowed = max(settings.absolute_power_tolerance_w,
                              settings.relative_power_tolerance * target)
                if abs(error) <= allowed:
                    return result("ok", "stable and within target tolerance")
                if iteration == settings.max_iterations:
                    return result("max_iterations", "target tolerance not reached")
                slope = slope_at(voltage)
                if slope <= 0:
                    return result("limit", "no positive calibrated slope")
                delta = settings.gain * error / slope
                delta = max(-settings.max_voltage_step_v,
                            min(settings.max_voltage_step_v, delta))
                candidate = max(low, min(high, voltage + delta))
                if abs(candidate-voltage) <= 1e-12:
                    return result("limit", "branch, voltage or trim-window limit reached")
                self._record(result("adjusting", f"next voltage {candidate:.12g} V"))
                requested = candidate
        except _Paused:
            mean, sd, count = math.nan, math.nan, 0
            self._record(result("paused", "partial batch; restarted on Resume"))
            raise
        except PointFailed as exc:
            mean, sd, count = math.nan, math.nan, 0
            return result("cancelled" if self.cancel.is_set() else "timeout", str(exc))
        except Exception as exc:
            mean, sd, count = math.nan, math.nan, 0
            return result("failed", f"{type(exc).__name__}: {exc}")
        finally:
            self._deadline = None

    def _sample_batch(self, index, target, iteration, voltage):
        values = []
        judge = StabilityJudge(self.stability)
        invalid = 0
        while len(values) < self.trim_plan.readings_per_pass:
            self._check_control()
            reading = self._read()
            self._check_control()  # cancellation/timeout during a blocking query
            if reading is None:
                invalid += 1
                if invalid >= 5:
                    raise RuntimeError("5 invalid meter readings in a row")
                self._sleep(.01)
                continue
            invalid = 0
            values.append(reading.watts)
            judge.add(reading.watts, time.monotonic())
            self._emit(reading, voltage, "power trim")
            if self.writer is not None:
                self.writer.raw(point=index, voltage=voltage, power=reading.watts,
                                phase="acquisition", attempt=self._attempt,
                                target_power_w=target, iteration=iteration)
            if len(values) < self.trim_plan.readings_per_pass:
                self._sleep(self.trim_plan.read_interval_s)
        return values, judge.last


register(ExperimentType(
    key=TYPE_KEY, title="Wetlab Laser — Target Power Trim",
    description="Use the calibrated voltage as a starting point, rest, measure "
                "PM100D power, then make bounded voltage corrections.",
    instruments=(InstrumentRole("daq", "DAQ (analog output)"),
                 InstrumentRole("power_meter", "Power meter (PM100D)")),
    default_parameters=DEFAULT_PARAMETERS, supports=("pause_resume",),
    help_path="experiments/wetlab_power_trim/README.md",
    validator=validate_parameters,
))
