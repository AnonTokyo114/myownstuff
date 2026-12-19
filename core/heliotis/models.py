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


class CameraStopError(CameraError):
    """A burst was fetched but stopping acquisition failed.

    The camera may still be acquiring; the session blocks further acquisition
    until a successful stop() (or close/reconnect).
    """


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


def decode_rawiq_blocks(components, *, n_frames: int, height: int,
                        width: int) -> np.ndarray:
    """Decode the observed rawIQ layout into ``(2, n_frames, rows, cols)``.

    The low-level rawIQ profile delivers **2 * n_frames** Mono16 planes, not
    n_frames: block 0 is the legacy "I" stack and block 1 the "Q" stack, each
    with n_frames logical frames. Treating all eight planes as eight successive
    frames mixes the two blocks.

    The old intensity driver selected ``components[0:4]`` and then ``[1] - [-2]``.
    With four logical frames those are components 1 and 2. Using ``[-2]`` on the
    *whole* payload (eight planes) gives component 6 instead - a different
    measurement: uncropped sigma 9.44 vs 2.91 on the lab capture.

    These are the legacy bit-unpacked, signed values. No physical I/Q phase or
    gain calibration is implied.
    """
    for name, value in (("n_frames", n_frames), ("height", height),
                        ("width", width)):
        if (isinstance(value, bool) or not isinstance(value, int)
                or value <= 0):
            raise CameraError(f"{name} must be a positive integer, "
                              f"got {value!r}.")
    expected = 2 * n_frames
    if len(components) != expected:
        raise CameraError(
            f"rawIQ payload has {len(components)} components; expected "
            f"2 channels x {n_frames} frames = {expected}. This layout is the "
            f"observed low-level rawIQ profile; do not guess another one.")
    planes = []
    for index, component in enumerate(components):
        raw = np.asarray(component)
        if raw.dtype != np.uint16:
            raise CameraError(
                f"component {index}: expected uint16 Mono16, got "
                f"{raw.dtype}.")
        if raw.size != height * width:
            raise CameraError(
                f"component {index}: {raw.size} values, expected "
                f"{height * width}.")
        planes.append(
            (raw.reshape(height, width) % 32768 // 4).astype(np.int32))
    return np.stack(planes).reshape(2, n_frames, height, width)


def legacy_intensity_blocks(blocks: np.ndarray,
                            pixels: int = CROP_PIXELS) -> np.ndarray:
    """The old intensity extraction, from the decoded blocks.

    ``blocks[0, 1] - blocks[0, -2]``: **first block only**. With four logical
    frames that is block 0 frames 1 and 2, matching the supplied driver; with
    more frames it is still inside block 0 rather than reaching into block 1.

    The crop is applied once, here.
    """
    blocks = np.asarray(blocks)
    if blocks.ndim != 4 or blocks.shape[0] != 2 or blocks.shape[3] < 1:
        raise CameraError(
            f"expected (2, frames, rows, cols), got {blocks.shape}.")
    if blocks.shape[1] < 4:
        raise CameraError(
            "the intensity extraction needs at least 4 logical frames.")
    if pixels and blocks.shape[2] <= 2 * pixels:
        raise CameraError(
            f"crop of {pixels} rows would remove the whole "
            f"{blocks.shape[2]}-row image.")
    image = (blocks[0, 1].astype(np.int32)
             - blocks[0, -2].astype(np.int32))
    if pixels:
        image = image[pixels:-pixels, :]
    return image.astype(np.float64)


def intensity_image(blocks: np.ndarray,
                     pixels: int = CROP_PIXELS) -> np.ndarray:
    """Backwards-compatible name for :func:`legacy_intensity_blocks`."""
    return legacy_intensity_blocks(blocks, pixels)


# ----------------------------------------------------------------------
# Lock-in (stage 3, milestone 1). Defaults and ranges are from the legacy
# ``Heliotis_C4_lockin`` driver. The lock-in profile has not yet been
# validated on camera hardware; the payload layout assumption is recorded in
# every packet and reported by ``tools/heliotis_check.py --lockin``.
# ----------------------------------------------------------------------
LOCKIN_DEFAULT_REF_FREQUENCY = 10_000
LOCKIN_MIN_SENSITIVITY = 0.0
LOCKIN_MAX_SENSITIVITY = 1.0
LOCKIN_MIN_EXPECTED_FREQUENCY_DEVIATION = 0.0
LOCKIN_MAX_EXPECTED_FREQUENCY_DEVIATION = 100.0
LOCKIN_DEFAULT_SENSITIVITY = 0.5
LOCKIN_MIN_TIME_CONSTANT = 1
LOCKIN_MAX_TIME_CONSTANT = 200
LOCKIN_DEFAULT_TIME_CONSTANT = 10
LOCKIN_MIN_BURST_FRAMES = 4
LOCKIN_MAX_BURST_FRAMES = 900
LOCKIN_DEFAULT_BURST_FRAMES = 20
COUPLING_OPTIONS = ("DC", "AC")
DEFAULT_COUPLING = "DC"
REFERENCE_SOURCE_TYPES = ("Internal", "External")
REFERENCE_FREQUENCY_SCALERS = ("Off", "DivideBy4")
MEASUREMENT_INITIATION_MODES = ("Internal", "External")


@dataclass(frozen=True)
class LockInConfig:
    """One lock-in acquisition configuration.

    The demodulation reference (``reference_source_*``) and the recording-start
    trigger (``measurement_*``) are separate controls; do not merge them. The
    old driver also documents a hardware limit for an external
    ``RecordingStart`` signal: below 1 kHz. That is unrelated to the lock-in
    reference frequency and cannot be checked from a configuration value, so
    the diagnostic tool reports the readbacks instead.

    ``crop_pixels`` is the single row crop applied once to both I and Q after
    the leading-frame discard. Frozen: use ``.replace(...)``.
    """

    ref_frequency_hz: int = LOCKIN_DEFAULT_REF_FREQUENCY
    sensitivity: float = LOCKIN_DEFAULT_SENSITIVITY
    time_constant_periods: int = LOCKIN_DEFAULT_TIME_CONSTANT
    coupling: str = DEFAULT_COUPLING
    burst_frames: int = LOCKIN_DEFAULT_BURST_FRAMES
    reference_source_type: str = "Internal"
    reference_source_signal: str | None = None
    reference_frequency_scaler: str = "Off"
    expected_frequency_deviation: float = 1.0
    measurement_initiation_mode: str = "Internal"
    measurement_trigger_source: str | None = None
    crop_pixels: int = CROP_PIXELS
    ip_address: str = DEFAULT_IP

    def __post_init__(self) -> None:
        for name in ("ref_frequency_hz", "time_constant_periods",
                     "burst_frames", "crop_pixels"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise CameraError(f"{name} must be an integer, got {value!r}.")
        for name, value in (
                ("sensitivity", self.sensitivity),
                ("expected_frequency_deviation",
                 self.expected_frequency_deviation)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise CameraError(f"{name} must be a number, got {value!r}.")
            if not math.isfinite(float(value)):
                raise CameraError(f"{name} must be finite, got {value!r}.")
        if not (MIN_REF_FREQUENCY <= self.ref_frequency_hz
                <= MAX_REF_FREQUENCY):
            raise CameraError(
                f"Reference frequency {self.ref_frequency_hz} Hz is outside "
                f"{MIN_REF_FREQUENCY}-{MAX_REF_FREQUENCY} Hz.")
        if not (LOCKIN_MIN_SENSITIVITY <= self.sensitivity
                <= LOCKIN_MAX_SENSITIVITY):
            raise CameraError(
                f"Sensitivity {self.sensitivity} is outside "
                f"{LOCKIN_MIN_SENSITIVITY}-{LOCKIN_MAX_SENSITIVITY}.")
        if not (LOCKIN_MIN_TIME_CONSTANT <= self.time_constant_periods
                <= LOCKIN_MAX_TIME_CONSTANT):
            raise CameraError(
                f"Time constant {self.time_constant_periods} periods is "
                f"outside {LOCKIN_MIN_TIME_CONSTANT}-"
                f"{LOCKIN_MAX_TIME_CONSTANT}.")
        if not (LOCKIN_MIN_BURST_FRAMES <= self.burst_frames
                <= LOCKIN_MAX_BURST_FRAMES):
            raise CameraError(
                f"Burst frames {self.burst_frames} is outside "
                f"{LOCKIN_MIN_BURST_FRAMES}-{LOCKIN_MAX_BURST_FRAMES}.")
        if self.coupling not in COUPLING_OPTIONS:
            raise CameraError(
                f"Coupling {self.coupling!r} must be one of "
                f"{COUPLING_OPTIONS}.")
        if self.reference_source_type not in REFERENCE_SOURCE_TYPES:
            raise CameraError(
                f"reference_source_type {self.reference_source_type!r} must "
                f"be one of {REFERENCE_SOURCE_TYPES}.")
        if self.reference_source_type == "External" and \
                not self.reference_source_signal:
            raise CameraError(
                "reference_source_signal is required when "
                "reference_source_type is External (for example 'FI2' or "
                "'FI3', whichever pin the external reference is wired to).")
        if self.reference_frequency_scaler not in \
                REFERENCE_FREQUENCY_SCALERS:
            raise CameraError(
                f"reference_frequency_scaler "
                f"{self.reference_frequency_scaler!r} must be one of "
                f"{REFERENCE_FREQUENCY_SCALERS}.")
        if self.measurement_initiation_mode not in \
                MEASUREMENT_INITIATION_MODES:
            raise CameraError(
                f"measurement_initiation_mode "
                f"{self.measurement_initiation_mode!r} must be one of "
                f"{MEASUREMENT_INITIATION_MODES}.")
        if self.measurement_initiation_mode == "External" and \
                not self.measurement_trigger_source:
            raise CameraError(
                "measurement_trigger_source is required when "
                "measurement_initiation_mode is External (for example 'FI2' "
                "or 'FI3'). The external RecordingStart signal must be below "
                "1 kHz; that is separate from the lock-in reference "
                "frequency.")
        if self.crop_pixels < 0:
            raise CameraError(
                f"crop_pixels must be zero or positive, got "
                f"{self.crop_pixels}.")
        if not (LOCKIN_MIN_EXPECTED_FREQUENCY_DEVIATION
                <= self.expected_frequency_deviation
                <= LOCKIN_MAX_EXPECTED_FREQUENCY_DEVIATION):
            raise CameraError(
                "expected_frequency_deviation must be between "
                f"{LOCKIN_MIN_EXPECTED_FREQUENCY_DEVIATION:g} and "
                f"{LOCKIN_MAX_EXPECTED_FREQUENCY_DEVIATION:g}.")

    def describe(self) -> str:
        return (
            f"{self.ref_frequency_hz} Hz, sensitivity "
            f"{self.sensitivity}, time constant "
            f"{self.time_constant_periods} periods, coupling "
            f"{self.coupling}, {self.burst_frames} burst frames, "
            f"reference {self.reference_source_type}, trigger "
            f"{self.measurement_initiation_mode}")


@dataclass(frozen=True)
class LockInPacket:
    """One complete lock-in burst: the full I and Q stacks.

    ``iq`` is an owned float64 array with shape ``(2, frames, rows, cols)``:
    block 0 is I, block 1 is Q. ``shape`` is one channel's
    ``(frames, rows, cols)`` after the explicit leading-frame discard and the
    single crop applied to both channels. Every remaining frame is kept; the
    final frame is not silently used as "the" result.

    Values are raw decoded lock-in words in arbitrary units. No offset,
    phase/sign/gain calibration is applied. ``readback`` holds what the camera
    reported while configuring (actual reference frequency, frame rate,
    firmware, leading frames discarded).
    """

    mode: str
    config: LockInConfig
    session_revision: int
    burst_id: int
    shape: tuple[int, int, int]
    iq: np.ndarray
    host_time_s: float
    raw_planes: int = 0
    leading_frames_discarded: int = 0
    frame_ids: tuple[int, ...] | None = None
    uncorrected: bool = True
    readback: dict = field(default_factory=dict)
    notes: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not isinstance(self.iq, np.ndarray) or self.iq.dtype != np.float64:
            raise CameraError(
                f"iq must be a float64 ndarray, got "
                f"{type(self.iq).__name__}/"
                f"{getattr(self.iq, 'dtype', 'n/a')}.")
        if self.iq.ndim != 4 or self.iq.shape[0] != 2:
            raise CameraError(
                f"iq must have shape (2, frames, rows, cols), got "
                f"{self.iq.shape}.")
        if self.iq.shape[1:] != tuple(self.shape):
            raise CameraError(
                f"iq shape {self.iq.shape} does not match the declared "
                f"{(2, *self.shape)}.")
        if not np.all(np.isfinite(self.iq)):
            raise CameraError("iq contains non-finite values.")

    @property
    def i_stack(self) -> np.ndarray:
        return self.iq[0]

    @property
    def q_stack(self) -> np.ndarray:
        return self.iq[1]

    @property
    def n_frames(self) -> int:
        return int(self.shape[0])

    def superseded_by(self, other: "LockInPacket") -> bool:
        """True if ``other`` is newer in the same session."""
        return (other.session_revision > self.session_revision
                or (other.session_revision == self.session_revision
                    and other.burst_id > self.burst_id))

    def summary(self) -> str:
        finite = self.iq[np.isfinite(self.iq)]
        return (
            f"{self.mode} burst {self.burst_id} "
            f"I/Q {self.iq.shape[0]}x{self.shape[0]} frames "
            f"{self.shape[1]}x{self.shape[2]} "
            f"[{finite.min():.4g}, {finite.max():.4g}] a.u.")


@dataclass(frozen=True)
class LockInOffsetSample:
    """The last retained I/Q frame pair from one offset-calibration capture."""

    i_frame: np.ndarray
    q_frame: np.ndarray
    raw_planes: int = 0
    leading_frames_discarded: int = 0

    def __post_init__(self) -> None:
        for name in ("i_frame", "q_frame"):
            frame = getattr(self, name)
            if not isinstance(frame, np.ndarray) or frame.dtype != np.float64:
                raise CameraError(f"{name} must be a float64 ndarray.")
            if frame.ndim != 2:
                raise CameraError(f"{name} must be 2-D, got {frame.shape}.")
            if not np.all(np.isfinite(frame)):
                raise CameraError(f"{name} contains non-finite values.")
        if self.i_frame.shape != self.q_frame.shape:
            raise CameraError(
                f"I/Q frame shapes differ: {self.i_frame.shape} vs "
                f"{self.q_frame.shape}.")


@dataclass(frozen=True)
class LockInOffsetMap:
    """Per-pixel I/Q baseline estimated from offset-calibration captures.

    Default estimator (ported from the legacy lock-in driver): take the last
    retained I/Q frame pair from each successful burst-capture attempt, sum
    them per pixel separately for I and Q, and divide by the actual number of
    successful captures. Partial success is recorded honestly via the two
    capture counts.

    The map is a lock-in profile map only: it is not an intensity reference,
    not a phase/gain calibration, and never includes the camera's own
    leading-frame/crop logic. The arrays are full-frame cropped I/Q maps in
    arbitrary units.
    """

    map_id: str
    offset_i: np.ndarray
    offset_q: np.ndarray
    created_at_s: float
    attempted_captures: int
    successful_captures: int
    selected_frame_policy: str
    camera_identity: str | None
    applied_config: dict
    readback: dict = field(default_factory=dict)
    raw_shape: tuple[int, int] | None = None
    crop_pixels: int = CROP_PIXELS
    led_settings: dict = field(default_factory=dict)
    notes: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not isinstance(self.map_id, str) or not self.map_id:
            raise CameraError("map_id must be a non-empty string.")
        for name in ("offset_i", "offset_q"):
            array = getattr(self, name)
            if not isinstance(array, np.ndarray) or array.dtype != np.float64:
                raise CameraError(f"{name} must be a float64 ndarray.")
            if array.ndim != 2:
                raise CameraError(f"{name} must be 2-D, got {array.shape}.")
            if not np.all(np.isfinite(array)):
                raise CameraError(f"{name} contains non-finite values.")
        if self.offset_i.shape != self.offset_q.shape:
            raise CameraError(
                f"I/Q offset shapes differ: {self.offset_i.shape} vs "
                f"{self.offset_q.shape}.")
        if isinstance(self.successful_captures, bool) or \
                not isinstance(self.successful_captures, int) or \
                self.successful_captures < 1:
            raise CameraError("successful_captures must be at least 1.")
        if isinstance(self.attempted_captures, bool) or \
                not isinstance(self.attempted_captures, int) or \
                self.attempted_captures < self.successful_captures:
            raise CameraError(
                "attempted_captures must be an integer >= successful_captures.")
        if not isinstance(self.selected_frame_policy, str) or \
                not self.selected_frame_policy:
            raise CameraError("selected_frame_policy must be a non-empty string.")
        if self.raw_shape is not None:
            object.__setattr__(self, "raw_shape",
                               tuple(int(v) for v in self.raw_shape))

    @property
    def shape(self) -> tuple[int, int]:
        return (int(self.offset_i.shape[0]), int(self.offset_i.shape[1]))

    @property
    def partial(self) -> bool:
        return self.successful_captures < self.attempted_captures

    def metadata(self) -> dict:
        """JSON-friendly description without the pixel arrays."""
        return {
            "map_id": self.map_id,
            "created_at_s": self.created_at_s,
            "attempted_captures": self.attempted_captures,
            "successful_captures": self.successful_captures,
            "partial": self.partial,
            "selected_frame_policy": self.selected_frame_policy,
            "camera_identity": self.camera_identity,
            "applied_config": dict(self.applied_config),
            "readback": dict(self.readback),
            "raw_shape": (None if self.raw_shape is None
                          else list(self.raw_shape)),
            "cropped_shape": list(self.shape),
            "crop_pixels": self.crop_pixels,
            "led_settings": dict(self.led_settings),
            "notes": list(self.notes),
        }
