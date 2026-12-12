"""Types shared by the Heliotis C4 backend.

No Qt, no vendor SDK. These are the objects the session hands to the UI and to a
future Experiment runner.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

import numpy as np

#: Fixed by the low-level intensity mode (from the supplied driver).
N_PERIODS = 100
T_EXP2 = 1
T_DEAD1 = 1
N_FRAMES = 4
CROP_PIXELS = 5

MIN_REF_FREQUENCY = 305
MAX_REF_FREQUENCY = 135_000
DEFAULT_REF_FREQUENCY = 7_000

MIN_EXPOSURE_US = 1
MAX_POSSIBLE_EXPOSURE_US = 327_866

#: **Not** the driver's 140 000. At the default 7 kHz / 100 periods the frame
#: is 14 283.71 µs, so the driver default is rejected by its own check; the
#: widget passes 14 000 instead. One validated default is the point.
DEFAULT_EXPOSURE_US = 14_000

DEFAULT_IP = "192.168.2.78"
DEFAULT_DEVICE_NAME = "DiaphusTL_DEV_192.168.2.78"


class CameraError(RuntimeError):
    """Anything the caller needs to be told about."""


class CameraStateError(CameraError):
    """Operation not allowed in the current state."""


# ----------------------------------------------------------------------
@dataclass(frozen=True)
class IntensityConfig:
    """One intensity-mode configuration.

    Frozen: a running acquisition captures a snapshot, and a later edit must not
    silently change what is being acquired. Use ``.replace(...)``.
    """

    ref_frequency_hz: int = DEFAULT_REF_FREQUENCY
    exposure_us: int = DEFAULT_EXPOSURE_US
    n_periods: int = N_PERIODS
    n_frames: int = N_FRAMES
    ip_address: str = DEFAULT_IP

    def __post_init__(self) -> None:
        for name, value in (
            ("ref_frequency_hz", self.ref_frequency_hz),
            ("exposure_us", self.exposure_us),
            ("n_periods", self.n_periods),
            ("n_frames", self.n_frames),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise CameraError(f"{name} must be an integer, got {value!r}.")
        if self.n_periods < 1:
            raise CameraError("n_periods must be at least 1.")
        if self.n_frames < 4:
            raise CameraError(
                "n_frames must be at least 4: the intensity mode differences "
                "frames 1 and -2, so fewer frames cannot produce an image.")

    @property
    def frame_duration_us(self) -> float:
        return self.n_periods / self.ref_frequency_hz * 1e6

    @property
    def max_exposure_us(self) -> float:
        """Largest exposure that still fits in one frame."""
        return self.frame_duration_us - T_EXP2 - T_DEAD1

    @property
    def dead_time_us(self) -> float:
        """Remainder of the frame after the exposure and the fixed times."""
        return self.frame_duration_us - self.exposure_us - T_EXP2 - T_DEAD1

    def describe(self) -> str:
        return (
            f"{self.ref_frequency_hz} Hz, {self.exposure_us} µs exposure, "
            f"{self.n_periods} periods, {self.n_frames} frames "
            f"(frame {self.frame_duration_us:.2f} µs, "
            f"max exposure {self.max_exposure_us:.2f} µs)"
        )


@dataclass(frozen=True)
class TimingPlan:
    """What actually gets written to the S4DevFloat registers."""

    ref_frequency_hz: int
    texp1_us: int
    tdead2_us: int
    frame_duration_us: float

    @property
    def register_values(self) -> tuple[float, float, float, float]:
        """``(tdead1, texp1, tdead2, texp2)`` in selector order 1..4."""
        return (T_DEAD1, float(self.texp1_us), float(self.tdead2_us), T_EXP2)


# ----------------------------------------------------------------------
@dataclass(frozen=True)
class AcquisitionPacket:
    """One complete acquisition result.

    Every array is owned here — the SDK buffer is requeued before the packet is
    returned, so nothing points into vendor memory.

    The revision fields exist so a slow UI can discard a packet that a newer
    configuration or a newer burst has already superseded.
    """

    #: Which mode produced it.
    mode: str
    #: Configuration the packet was acquired with.
    config: IntensityConfig
    #: Session generation at capture time.
    session_revision: int
    #: Monotonic burst counter within this session.
    burst_id: int
    #: ``(rows, cols)`` after cropping.
    shape: tuple[int, int]
    #: Cropped intensity image, float64, arbitrary units.
    image: np.ndarray
    #: Host arrival time (time.time()) — **not** a hardware timestamp.
    host_time_s: float
    #: Hardware frame ids when the producer supplies them, else None.
    frame_ids: tuple[int, ...] | None = None
    #: True when the image is the raw difference before any calibration.
    uncorrected: bool = True
    #: Free-form notes shown with the data (crop, rotation, dtypes).
    notes: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.image.shape != self.shape:
            raise CameraError(
                f"image shape {self.image.shape} does not match the declared "
                f"{self.shape}.")
        if self.image.dtype != np.float64:
            raise CameraError(
                f"image must be float64, got {self.image.dtype}.")
        if not np.all(np.isfinite(self.image)):
            raise CameraError("image contains non-finite values.")

    def superseded_by(self, other: "AcquisitionPacket") -> bool:
        """True if ``other`` is newer in the same session."""
        return (other.session_revision > self.session_revision
                or (other.session_revision == self.session_revision
                    and other.burst_id > self.burst_id))

    def summary(self) -> str:
        finite = self.image[np.isfinite(self.image)]
        return (
            f"{self.mode} burst {self.burst_id} "
            f"{self.shape[0]}x{self.shape[1]} "
            f"[{finite.min():.4g}, {finite.max():.4g}] a.u.")


def crop_centre(array: np.ndarray, pixels: int = CROP_PIXELS) -> np.ndarray:
    """The single crop definition.

    The supplied code crops the driver result and then crops again for display,
    which is the mismatch the report flags. This is the only place a crop
    happens; the display transform is separate and must not crop again.
    """
    if pixels <= 0:
        return array
    if array.shape[0] <= 2 * pixels:
        raise CameraError(
            f"cannot crop {pixels} rows from a {array.shape[0]}-row array.")
    return array[pixels:-pixels, :]


def intensity_image(burst: np.ndarray, pixels: int = CROP_PIXELS) -> np.ndarray:
    """Difference two frames of a burst into one float64 image.

    The supplied driver does this on ``uint16``: ``10 - 20`` becomes 65 526.
    Converting to a signed type first is the whole fix — the report reproduces
    it, and the test here pins it.
    """
    if burst.ndim != 3:
        raise CameraError(
            f"expected a (frames, rows, cols) burst, got {burst.shape}.")
    if burst.shape[0] < 4:
        raise CameraError(
            "a burst needs at least 4 frames to difference frames 1 and -2.")
    a = burst[1].astype(np.int32)
    b = burst[-2].astype(np.int32)
    return (a - b).astype(np.float64)
