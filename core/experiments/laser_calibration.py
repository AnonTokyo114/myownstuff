"""User-supplied wetlab P(V) fit, with an explicit increasing-branch inverse.

Pure calculations only: importing this module never opens an instrument.
The fit predicts watts; it is not a measurement or a laser power guarantee.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

CALIBRATION_ID = "wetlab-user-piecewise-v1"
SEGMENTS = (
    (0.95, 1.50, (1.5347, -3.0204, 1.4876)),
    (1.50, 2.00, (1.245, -1.474)),
    (2.00, 2.05, (4.606, -8.196)),
    (2.05, 2.30, (1.606, -2.046)),
    (2.30, 2.35, (-1.791, 5.767)),
    (2.35, 2.95, (3.015, -5.527)),
    (2.95, 3.00, (-1.045, 6.450)),
    (3.00, 3.70, (2.278, -3.519)),
    (3.70, 3.75, (-1.447, 10.264)),
    (3.75, 4.15, (1.919, -2.359)),
    (4.15, 4.20, (-6.142, 31.095)),
    (4.20, 4.664, (4.8647, -15.134)),
    (4.664, 5.00, (7.557,)),
)
# Keep the old script's conservative settable floor, not the quadratic minimum.
MIN_TARGET_W = 1.5347 * .95**2 - 3.0204 * .95 + 1.4876
_VERTEX = 3.0204 / (2 * 1.5347)
# Merge only continuous, positive-slope neighbours (1.5--2.3 V).
BRANCHES = ((_VERTEX, 1.5), (1.5, 2.3), (2.35, 2.95),
            (3.0, 3.7), (3.75, 4.15), (4.2, 4.664))


def _finite(value: float) -> float:
    if isinstance(value, bool):
        raise ValueError("Use a finite number, not a boolean.")
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Use a finite number.") from exc
    if not math.isfinite(value):
        raise ValueError("Use a finite number.")
    return value


def predicted_power(voltage: float) -> float:
    """Evaluate the supplied fit; 0 V means the separate OFF command."""
    voltage = _finite(voltage)
    if voltage == 0:
        return 0.0
    for low, high, coefficients in SEGMENTS:
        if low <= voltage < high or voltage == high == 5.0:
            return _polynomial(coefficients, voltage)
    raise ValueError("The fit is valid only at 0.95--5 V (or the 0 V OFF command).")


def _polynomial(coefficients, voltage):
    result = 0.0
    for coefficient in coefficients:
        result = result * voltage + coefficient
    return result


def slope_at(voltage: float) -> float:
    voltage = _finite(voltage)
    for low, high, coefficients in SEGMENTS:
        if low <= voltage < high:
            if len(coefficients) == 3:
                a, b, _ = coefficients
                return 2 * a * voltage + b
            if len(coefficients) == 2:
                return coefficients[0]
            return 0.0
    raise ValueError("No calibrated slope at this voltage.")


@dataclass(frozen=True)
class FitSetting:
    voltage_v: float
    branch_low_v: float
    branch_high_v: float  # inclusive, one float below the next segment


def setting_for_power(power_w: float) -> FitSetting:
    """Lowest exact positive-slope solution; never interpolate across a jump.

    Falling segments and the flat 7.557 W plateau are not adjustable branches.
    Unreachable targets are rejected rather than silently rounded or clamped.
    """
    power_w = _finite(power_w)
    if power_w < MIN_TARGET_W:
        raise ValueError(f"Target must be at least {MIN_TARGET_W:.9g} W.")
    candidates = []
    for low, high, coefficients in SEGMENTS:
        if len(coefficients) == 3:
            a, b, c = coefficients
            discriminant = b*b - 4*a*(c-power_w)
            if discriminant < 0:
                continue
            roots = [(-b + math.sqrt(discriminant)) / (2*a)]
        elif len(coefficients) == 2 and coefficients[0] > 0:
            roots = [(power_w-coefficients[1]) / coefficients[0]]
        else:
            continue
        for voltage in roots:
            if low <= voltage < high and slope_at(voltage) > 0:
                for branch_low, branch_high in BRANCHES:
                    if branch_low <= voltage < branch_high:
                        candidates.append(FitSetting(
                            voltage, branch_low,
                            math.nextafter(branch_high, branch_low)))
                        break
    if not candidates:
        raise ValueError(
            f"{power_w:g} W has no adjustable increasing-branch solution in "
            "this calibration (the 7.557 W plateau is not trimmable).")
    return min(candidates, key=lambda item: item.voltage_v)
