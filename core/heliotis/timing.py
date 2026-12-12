"""The exposure/frequency arithmetic, as pure functions.

Kept separate from the session so it can be tested without a camera, and so the
UI can show the limit while the user is still typing.

The supplied driver has this logic inline in ``apply_timing``. Extracted here,
the rules are the same, with one addition: the default exposure is validated
against the limit rather than being accepted until the node write fails.
"""

from __future__ import annotations

from core.heliotis.models import (
    MAX_POSSIBLE_EXPOSURE_US,
    MAX_REF_FREQUENCY,
    MIN_EXPOSURE_US,
    MIN_REF_FREQUENCY,
    N_PERIODS,
    T_DEAD1,
    T_EXP2,
    CameraError,
    TimingPlan,
)


def frame_duration_us(ref_frequency_hz: int,
                      n_periods: int = N_PERIODS) -> float:
    return n_periods / ref_frequency_hz * 1e6


def max_exposure_us(ref_frequency_hz: int,
                    n_periods: int = N_PERIODS) -> float:
    """Largest exposure that still fits, given the fixed times."""
    return frame_duration_us(ref_frequency_hz, n_periods) - T_EXP2 - T_DEAD1


def validate_timing(ref_frequency_hz: int, exposure_us: int,
                    n_periods: int = N_PERIODS) -> None:
    """Raise CameraError with an actionable message.

    Checks the frequency and the exposure against the *dynamic* limit, not just
    the static maximum. The driver's 140 000 µs default passes the static range
    (327 866) but fails at 7 kHz, which is exactly the trap this guards.
    """
    if not (MIN_REF_FREQUENCY <= ref_frequency_hz <= MAX_REF_FREQUENCY):
        raise CameraError(
            f"Reference frequency {ref_frequency_hz} Hz is outside "
            f"{MIN_REF_FREQUENCY}-{MAX_REF_FREQUENCY} Hz.")
    if not (MIN_EXPOSURE_US <= exposure_us <= MAX_POSSIBLE_EXPOSURE_US):
        raise CameraError(
            f"Exposure {exposure_us} µs is outside "
            f"{MIN_EXPOSURE_US}-{MAX_POSSIBLE_EXPOSURE_US} µs.")
    limit = max_exposure_us(ref_frequency_hz, n_periods)
    if exposure_us > limit:
        raise CameraError(
            f"Exposure {exposure_us} µs exceeds the {limit:.2f} µs limit at "
            f"{ref_frequency_hz} Hz ({n_periods} periods per frame). "
            f"Lower the exposure or the reference frequency.")


def timing_plan(ref_frequency_hz: int, exposure_us: int,
                n_periods: int = N_PERIODS) -> TimingPlan:
    """The four register values for this configuration."""
    validate_timing(ref_frequency_hz, exposure_us, n_periods)
    duration = frame_duration_us(ref_frequency_hz, n_periods)
    dead = duration - exposure_us - T_EXP2 - T_DEAD1
    # The driver truncates with int(); keep that, but never go negative — the
    # validation above already guarantees dead >= 0.
    return TimingPlan(
        ref_frequency_hz=ref_frequency_hz,
        texp1_us=int(exposure_us),
        tdead2_us=int(dead),
        frame_duration_us=duration,
    )


def safe_default_exposure(ref_frequency_hz: int,
                          n_periods: int = N_PERIODS) -> int:
    """A default that is valid at this frequency.

    At 7 kHz / 100 periods the frame is 14 283.71 µs, so 14 000 fits while the
    driver's 140 000 does not.
    """
    limit = max_exposure_us(ref_frequency_hz, n_periods)
    return int(min(14_000, max(MIN_EXPOSURE_US, limit - 100)))
