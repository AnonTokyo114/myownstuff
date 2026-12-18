"""Lock-in acquisition strategy (stage 3, milestone 1).

Port of the legacy ``Heliotis_C4_lockin`` node sequence and burst path. It is
separate from the intensity strategy and is selected by passing a
``LockInConfig`` to the session; Hardware/Simulated is orthogonal and stays a
choice of the caller, not of this module.

**The lock-in profile has not been validated on camera hardware yet.** The
legacy path expects the same blocked rawIQ layout as intensity: 2 channel
blocks x ``burst_frames`` logical frames, decoded by the same bit unpacking.
That assumption is recorded in every packet and is what
``tools/heliotis_check.py --lockin`` is meant to confirm. The intensity fixture
does not by itself prove the lock-in configuration is correct.

The strategy never starts a thread and never touches Qt.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import numpy as np

from core.heliotis.models import (
    CROP_PIXELS,
    CameraError,
    CameraStopError,
    LockInConfig,
    LockInOffsetMap,
    LockInPacket,
    decode_rawiq_blocks,
)

#: Firmware up to and including this version masks two leading frames in each
#: burst (legacy driver rule; both Heliotis reference examples discard them).
_FIRMWARE_WITH_EMPTY_LEADING = (1, 9, 2)

#: The legacy offset estimator keeps only this selected frame pair per capture.
OFFSET_FRAME_POLICY = "last_retained_frame_per_capture"

#: Config fields that must match for an offset map to be reusable.
OFFSET_MATCH_FIELDS = (
    "time_constant_periods",
    "coupling",
    "burst_frames",
    "reference_source_type",
    "reference_source_signal",
    "reference_frequency_scaler",
    "measurement_initiation_mode",
    "measurement_trigger_source",
    "crop_pixels",
)


def leading_frames_for_firmware(version) -> int:
    """Leading frames to discard for this firmware version.

    Legacy rule: ``firmware <= 1.9.2`` → 2 masked leading frames, newer → 0.
    The **complete** version is compared: ``1.9.2.1`` is newer than 1.9.2 and
    must not discard frames (truncating to three components got this wrong).
    An absent/unparseable version falls back to 0, as the legacy driver did.
    """
    if version is None:
        return 0
    text = str(version).strip()
    if not text:
        return 0
    try:
        from packaging.version import parse as parse_version
    except Exception:                                # noqa: BLE001
        parse_version = None
    if parse_version is not None:
        try:
            limit = parse_version("%d.%d.%d" % _FIRMWARE_WITH_EMPTY_LEADING)
            return 2 if parse_version(text) <= limit else 0
        except Exception:                            # noqa: BLE001
            return 0
    # Fallback without ``packaging``: compare every numeric component,
    # padding only the shorter tuple (so 1.9.2.1 > 1.9.2 is preserved).
    parts = [int(part) for part in re.findall(r"\d+", text)]
    if not parts:
        return 0
    limit = _FIRMWARE_WITH_EMPTY_LEADING
    length = max(len(parts), len(limit))
    padded = tuple(parts + [0] * (length - len(parts)))
    padded_limit = tuple(list(limit) + [0] * (length - len(limit)))
    return 2 if padded <= padded_limit else 0


def prepare_iq(blocks, *, leading_frames: int = 0,
               crop_pixels: int = CROP_PIXELS) -> np.ndarray:
    """Turn decoded blocks ``(2, n_frames, rows, cols)`` into the owned I/Q.

    Leading frames are discarded **before** cropping, and the same row crop is
    applied once to both I and Q. The result is float64 with shape
    ``(2, kept_frames, rows - 2*crop, cols)``. **All** remaining frames are
    kept — never just the final frame.
    """
    blocks = np.asarray(blocks)
    if blocks.ndim != 4 or blocks.shape[0] != 2:
        raise CameraError(
            f"expected (2, frames, rows, cols), got {blocks.shape}.")
    if (isinstance(leading_frames, bool)
            or not isinstance(leading_frames, int)
            or leading_frames < 0):
        raise CameraError(
            f"leading_frames must be a non-negative integer, got "
            f"{leading_frames!r}.")
    if leading_frames >= blocks.shape[1]:
        raise CameraError(
            f"discarding {leading_frames} leading frames would remove the "
            f"whole {blocks.shape[1]}-frame burst.")
    if (isinstance(crop_pixels, bool) or not isinstance(crop_pixels, int)
            or crop_pixels < 0):
        raise CameraError(
            f"crop_pixels must be a non-negative integer, got "
            f"{crop_pixels!r}.")
    i_stack = blocks[0, leading_frames:]
    q_stack = blocks[1, leading_frames:]
    if crop_pixels:
        rows = blocks.shape[2]
        if rows <= 2 * crop_pixels:
            raise CameraError(
                f"crop of {crop_pixels} rows would remove the whole "
                f"{rows}-row image.")
        # Crop the row axis of every frame, once, identically for I and Q.
        # (crop_centre works on a 2-D image; a stack's first axis is time.)
        i_stack = i_stack[:, crop_pixels:-crop_pixels, :]
        q_stack = q_stack[:, crop_pixels:-crop_pixels, :]
    return np.stack([i_stack, q_stack]).astype(np.float64, copy=True)


# ----------------------------------------------------------------------
# Offset estimation, correction and derived views (pure functions).
# ----------------------------------------------------------------------
def offset_map_differences(offset_map: LockInOffsetMap, config,
                           *, camera_identity=None, raw_shape=None,
                           cropped_shape=None, readback=None) -> dict:
    """Fields where an offset map no longer matches the current lock-in state.

    Returns an empty dict when the map is compatible. Tolerances follow the
    legacy ``is_offset_map_stale``: 1 Hz reference frequency, 0.01 sensitivity,
    1.0 LED amplitude/offset percent; time constant, coupling, burst geometry
    and reference-source/trigger settings must match exactly.
    """
    differences: dict = {}
    if not isinstance(config, LockInConfig):
        differences["mode"] = ("lockin", None)
        return differences
    applied = dict(offset_map.applied_config or {})

    def compare(name, acquired, current, *, tolerance=0.0):
        if acquired is None or current is None:
            if acquired != current:
                differences[name] = (acquired, current)
            return
        if tolerance:
            if abs(float(acquired) - float(current)) > tolerance:
                differences[name] = (acquired, current)
        elif acquired != current:
            differences[name] = (acquired, current)

    compare("ref_frequency_hz", applied.get("ref_frequency_hz"),
            config.ref_frequency_hz, tolerance=1.0)
    compare("sensitivity", applied.get("sensitivity"),
            config.sensitivity, tolerance=0.01)
    compare("expected_frequency_deviation",
            applied.get("expected_frequency_deviation"),
            config.expected_frequency_deviation, tolerance=1e-9)
    for field in OFFSET_MATCH_FIELDS:
        compare(field, applied.get(field), getattr(config, field))

    if offset_map.camera_identity != camera_identity:
        differences["camera_identity"] = (offset_map.camera_identity,
                                          camera_identity)
    if raw_shape is not None and offset_map.raw_shape is not None:
        if tuple(offset_map.raw_shape) != tuple(raw_shape):
            differences["raw_shape"] = (offset_map.raw_shape,
                                        tuple(raw_shape))
    if cropped_shape is not None:
        if tuple(offset_map.shape) != tuple(cropped_shape):
            differences["cropped_shape"] = (offset_map.shape,
                                            tuple(cropped_shape))

    map_readback = offset_map.readback or {}
    current_readback = readback or {}
    map_fw = map_readback.get("firmware_version")
    current_fw = current_readback.get("firmware_version")
    if map_fw is not None and current_fw is not None and \
            str(map_fw) != str(current_fw):
        differences["firmware_version"] = (map_fw, current_fw)
    map_led = offset_map.led_settings or {}
    current_led = current_readback.get("led_settings") or {}
    for key in ("amplitude", "offset"):
        acquired = map_led.get(key)
        current = current_led.get(key)
        if acquired is not None and current is not None:
            compare(f"led_{key}", acquired, current, tolerance=1.0)
    return differences


def offset_map_packet_differences(offset_map: LockInOffsetMap, packet,
                                  *, camera_identity=None) -> dict:
    """Compatibility of an offset map with a **specific acquisition packet**.

    Evaluating against the session's current config is not enough: after an
    applied setting change an older packet can still be cached/displayed while
    the session map matches the new settings. This checks the packet's own
    config/readback/geometry/identity so a new map can never be applied to
    old data.
    """
    if not isinstance(packet, LockInPacket):
        return {"mode": ("lockin", getattr(packet, "mode", None))}
    config = packet.config
    if not isinstance(config, LockInConfig):
        return {"config": ("lockin", type(config).__name__)}
    crop = int(config.crop_pixels)
    rows, cols = int(packet.shape[1]), int(packet.shape[2])
    raw_shape = (rows + 2 * crop if crop else rows, cols)
    return offset_map_differences(
        offset_map, config,
        camera_identity=camera_identity,
        raw_shape=raw_shape,
        cropped_shape=(rows, cols),
        readback=packet.readback)


def select_lockin_frame(iq, channel: str, frame_index: int = -1) -> np.ndarray:
    """Return an owned copy of one raw I or Q frame (2-D, float64)."""
    if channel not in ("I", "Q"):
        raise CameraError(f"channel must be 'I' or 'Q', got {channel!r}.")
    array = np.asarray(iq)
    if array.ndim != 4 or array.shape[0] != 2:
        raise CameraError(
            f"expected I/Q stack (2, frames, rows, cols), got {array.shape}.")
    index = 0 if channel == "I" else 1
    try:
        frame = array[index][frame_index]
    except IndexError as exc:
        raise CameraError(
            f"frame index {frame_index} is outside the {array.shape[1]}-frame "
            f"stack.") from exc
    return np.array(frame, dtype=np.float64, copy=True)


def apply_offset_correction(iq, offset_map: LockInOffsetMap) -> np.ndarray:
    """Subtract a per-pixel offset map from every I/Q frame (owned copy).

    The raw stack is never modified. Each 2-D map applies to its own channel
    (``offset_i`` to I, ``offset_q`` to Q), identical on every retained frame.
    """
    array = np.asarray(iq)
    if array.ndim != 4 or array.shape[0] != 2:
        raise CameraError(
            f"expected I/Q stack (2, frames, rows, cols), got {array.shape}.")
    if tuple(offset_map.shape) != tuple(array.shape[2:]):
        raise CameraError(
            f"offset map shape {offset_map.shape} does not match the I/Q "
            f"frame geometry {array.shape[2:]}. Do not resize or transpose a "
            f"map from another profile; reacquire it.")
    i_corrected = (array[0].astype(np.float64, copy=True)
                   - offset_map.offset_i[np.newaxis, :, :])
    q_corrected = (array[1].astype(np.float64, copy=True)
                   - offset_map.offset_q[np.newaxis, :, :])
    return np.stack([i_corrected, q_corrected])


def corrected_channel_frame(iq, offset_map: LockInOffsetMap,
                            channel: str, frame_index: int = -1) -> np.ndarray:
    """One corrected I or Q frame, avoiding a full-stack corrected copy."""
    frame = select_lockin_frame(iq, channel, frame_index)
    offset = (offset_map.offset_i if channel == "I"
              else offset_map.offset_q)
    if frame.shape != offset.shape:
        raise CameraError(
            f"offset map shape {offset.shape} does not match the I/Q frame "
            f"geometry {frame.shape}; reacquire the map.")
    return frame - offset


def derive_amplitude_phase(i_frame, q_frame, *,
                           min_amplitude: float = 0.0
                           ) -> tuple[np.ndarray, np.ndarray]:
    """``hypot(I, Q)`` and ``atan2(Q, I)`` for one displayed frame.

    Both outputs are float64. Amplitude is in uncalibrated a.u. Phase is in
    radians in ``[-pi, pi]`` with the legacy ``atan2(Q, I)`` sign convention.
    Phase is set to NaN where amplitude is at or below ``min_amplitude``
    (default 0 masks only exact-zero amplitude); masked pixels are flagged by
    NaN in this derived display/export array only — the raw packet is never
    changed. Apply any offset correction before calling this function.
    """
    i = np.asarray(i_frame, dtype=np.float64)
    q = np.asarray(q_frame, dtype=np.float64)
    if i.shape != q.shape or i.ndim != 2:
        raise CameraError(
            f"I/Q frames must be 2-D with equal shape, got {i.shape} and "
            f"{q.shape}.")
    threshold = float(min_amplitude)
    if not np.isfinite(threshold) or threshold < 0:
        raise CameraError(
            f"min_amplitude must be a finite non-negative number, got "
            f"{min_amplitude!r}.")
    amplitude = np.hypot(i, q)
    phase = np.arctan2(q, i)
    phase = np.where(amplitude > threshold, phase, np.nan)
    return amplitude, phase


def select_offset_frame_pair(iq) -> tuple[np.ndarray, np.ndarray]:
    """The legacy per-capture offset sample: the last retained I/Q frame pair.

    Returns owned float64 2-D copies. Earlier frames of the burst are ignored
    by this estimator (they were already fetched, but only the final frame of
    each channel is averaged across captures).
    """
    array = np.asarray(iq)
    if array.ndim != 4 or array.shape[0] != 2 or array.shape[1] < 1:
        raise CameraError(
            f"expected I/Q stack (2, frames, rows, cols), got {array.shape}.")
    i_frame = np.array(array[0, -1], dtype=np.float64, copy=True)
    q_frame = np.array(array[1, -1], dtype=np.float64, copy=True)
    if i_frame.shape != q_frame.shape:
        raise CameraError(
            f"I/Q frame shapes differ: {i_frame.shape} vs {q_frame.shape}.")
    return i_frame, q_frame


class OffsetAccumulator:
    """Streaming sums for the legacy final-frame-per-capture offset estimator.

    One sample is added per **successful burst-capture attempt** (the final
    retained I/Q frame pair from that burst). The caller passes the totals to
    the session, which divides by ``successful`` to obtain the per-pixel maps.
    """

    def __init__(self) -> None:
        self._sum_i: np.ndarray | None = None
        self._sum_q: np.ndarray | None = None
        self.successful_captures = 0
        self.attempted_captures = 0

    def add_failure(self) -> None:
        self.attempted_captures += 1

    def add_sample(self, i_frame, q_frame) -> None:
        i = np.asarray(i_frame, dtype=np.float64)
        q = np.asarray(q_frame, dtype=np.float64)
        if i.shape != q.shape or i.ndim != 2:
            raise CameraError(
                f"I/Q frames must be 2-D with equal shape, got {i.shape} and "
                f"{q.shape}.")
        if not (np.all(np.isfinite(i)) and np.all(np.isfinite(q))):
            raise CameraError("offset sample contains non-finite values.")
        if self._sum_i is None:
            self._sum_i = np.zeros_like(i)
            self._sum_q = np.zeros_like(q)
        elif self._sum_i.shape != i.shape:
            raise CameraError(
                f"offset sample shape changed from {self._sum_i.shape} to "
                f"{i.shape}.")
        self._sum_i += i
        self._sum_q += q
        self.successful_captures += 1
        self.attempted_captures += 1

    def totals(self) -> tuple[np.ndarray | None, np.ndarray | None,
                              int, int]:
        return (None if self._sum_i is None else self._sum_i.copy(),
                None if self._sum_q is None else self._sum_q.copy(),
                self.successful_captures, self.attempted_captures)


@dataclass(frozen=True)
class LockInBurst:
    """One decoded lock-in burst plus the settings read back with it."""

    iq: np.ndarray
    raw_planes: int
    leading_frames_discarded: int
    readback: dict = field(default_factory=dict)


class LockInStrategy:
    """Writes the lock-in node sequence and fetches one burst per call.

    Node writes follow the legacy ``Heliotis_C4_lockin`` path, including the
    separation of the demodulation reference source from the RecordingStart
    trigger and the CSR0 calibration write. Written eagerly (no silent
    ``except`` fallbacks) so a missing node fails loudly instead of quietly
    leaving a different configuration. They still need auditing against the
    installed node map in the first hardware test.
    """

    def __init__(self, node_map) -> None:
        self._node = node_map
        self._initialised = False
        self.leading_frames_discarded = 0
        self.readback: dict = {}

    # ------------------------------------------------------------------
    def initial_setup(self) -> None:
        """Register sequence the legacy lock-in driver runs once while idle."""
        if self._initialised:
            return
        node = self._node
        node.TransferQueueMaxBlockCount.value = 2
        # RecordingStart is the burst-start trigger; FrameStart is software
        # triggered per burst. Both are separate from the demodulation
        # reference source configured in configure().
        node.TriggerSelector.value = "RecordingStart"
        node.TriggerMode.value = "Off"
        node.TriggerSelector.value = "FrameStart"
        node.TriggerMode.value = "On"
        node.TriggerSource.value = "Software"
        node.DeviceOperationMode.value = "LockInCam"
        node.Scan3dExtractionMethod.value = "rawIQ"
        for component, enabled in (("Intensity", True), ("Range", False),
                                   ("Reflectance", False), ("Phase", False)):
            node.ComponentSelector.value = component
            node.ComponentEnable.value = enabled
        # Legacy known-working capture wrote CSR0 selector 100 = 1 through
        # LowLevelMode. Its exact calibration effect is undocumented.
        node.LowLevelMode.value = "On"
        node.CSR0Selector.value = 100
        node.CSR0Value.value = 1
        node.LowLevelMode.value = "Off"
        self._initialised = True

    # ------------------------------------------------------------------
    def configure(self, config: LockInConfig) -> dict:
        """Write the lock-in settings and read back what the camera reports."""
        self.initial_setup()
        node = self._node
        node.LockInTargetReferenceFrequency.value = int(config.ref_frequency_hz)
        node.LockInSensitivity.value = float(config.sensitivity)
        node.LockInTargetTimeConstantNPeriods.value = int(
            config.time_constant_periods)
        node.LockInCoupling.value = config.coupling
        node.AcquisitionBurstFrameCount.value = int(config.burst_frames)

        if config.reference_source_type == "Internal":
            node.LockInReferenceSourceType.value = "Internal"
        else:
            node.LockInReferenceSourceType.value = "External"
            node.LockInReferenceSourceSignal.value = (
                config.reference_source_signal)
            node.LockInReferenceFrequencyScaler.value = (
                config.reference_frequency_scaler)
            node.LockInExpectedFrequencyDeviation.value = float(
                config.expected_frequency_deviation)

        # The recording-start trigger is separate from the reference above.
        node.TriggerSelector.value = "RecordingStart"
        if config.measurement_initiation_mode == "Internal":
            node.TriggerMode.value = "Off"
        else:
            node.TriggerMode.value = "On"
            node.TriggerSource.value = config.measurement_trigger_source

        readback: dict = {"configured_burst_frames": int(config.burst_frames)}
        try:
            actual = node.LockInActualReferenceFrequency.value
            readback["actual_ref_frequency_hz"] = (
                None if actual is None else float(actual))
        except Exception:                            # noqa: BLE001
            readback["actual_ref_frequency_hz"] = None
        try:
            rate = node.FrameRate.value
            readback["frame_rate_fps"] = None if rate is None else float(rate)
        except Exception:                            # noqa: BLE001
            readback["frame_rate_fps"] = None
        try:
            firmware = node.DeviceFirmwareVersion.value
        except Exception:                            # noqa: BLE001
            firmware = None
        readback["firmware_version"] = (
            None if firmware is None else str(firmware))
        discard = leading_frames_for_firmware(firmware)
        if discard >= int(config.burst_frames):
            discard = int(config.burst_frames) - 1
        readback["leading_frames_discarded"] = int(discard)
        readback["crop_pixels"] = int(config.crop_pixels)
        try:
            readback["led_settings"] = self.read_led_status()
        except Exception:                            # noqa: BLE001
            readback["led_settings"] = {}
        self.leading_frames_discarded = int(discard)
        self.readback = readback
        return dict(readback)

    # ------------------------------------------------------------------
    def read_modulation_mode(self) -> str:
        """Saved/restored around offset acquisition (owner thread only)."""
        value = self._node.SignalGeneratorModulationMode.value
        if not isinstance(value, str) or not value:
            raise CameraError(
                "The camera did not report SignalGeneratorModulationMode; "
                "cannot safely save/restore it for offset acquisition.")
        return value

    def set_modulation_mode(self, mode: str) -> None:
        if not isinstance(mode, str) or not mode:
            raise CameraError(
                f"Invalid SignalGeneratorModulationMode {mode!r}.")
        self._node.SignalGeneratorModulationMode.value = mode

    def read_led_status(self) -> dict:
        """Light-controller/signal-generator readbacks used for map matching."""
        node = self._node
        status: dict = {}
        try:
            status["on"] = (
                node.LightControllerSource.value == "SignalGenerator")
        except Exception:                            # noqa: BLE001
            status["on"] = None
        for key, node_name in (
                ("frequency", "SignalGeneratorFrequency"),
                ("amplitude", "SignalGeneratorAmplitude"),
                ("offset", "SignalGeneratorOffset"),
                ("mode", "SignalGeneratorModulationMode")):
            try:
                status[key] = getattr(node, node_name).value
            except Exception:                        # noqa: BLE001
                status[key] = None
        return status

    def refresh_led_readback(self) -> None:
        self.readback["led_settings"] = self.read_led_status()

    # ------------------------------------------------------------------
    def sensor_shape(self) -> tuple[int, int]:
        node = self._node
        return int(node.Height.value), int(node.Width.value)

    def acquire_burst(self, camera, config: LockInConfig,
                      timeout: float) -> LockInBurst:
        """Start, software-trigger, fetch and stop one lock-in burst.

        The legacy lock-in path does a self-contained start/trigger/fetch/stop
        cycle per burst (unlike the intensity path, where the session starts
        the camera and stops it explicitly). This method owns that cycle.
        """
        node = self._node
        primary_error: BaseException | None = None
        try:
            # start() itself can fail after the data stream has started (the
            # SDK starts the stream and then runs AcquisitionStart). Keep it
            # inside the protected region so stop() is still attempted.
            camera.start()
            node.TriggerSelector.value = "FrameStart"
            try:
                live = node.AcquisitionBurstFrameCount.value
            except Exception:                        # noqa: BLE001
                live = None
            if live is not None and int(live) != int(config.burst_frames):
                raise CameraError(
                    f"The camera reads AcquisitionBurstFrameCount={live}, but "
                    f"the configuration asks for {config.burst_frames} logical "
                    f"frames. Reconnect before acquiring.")
            node.TriggerSoftware.execute()
            with camera.fetch(timeout=timeout) as buffer:
                components = list(buffer.payload.components)
                rows, cols = self.sensor_shape()
                blocks = decode_rawiq_blocks(
                    [component.data for component in components],
                    n_frames=int(config.burst_frames), height=rows, width=cols)
            iq = prepare_iq(blocks,
                            leading_frames=self.leading_frames_discarded,
                            crop_pixels=config.crop_pixels)
            return LockInBurst(
                iq=iq,
                raw_planes=2 * int(config.burst_frames),
                leading_frames_discarded=self.leading_frames_discarded,
                readback=dict(self.readback),
            )
        except Exception as exc:                     # noqa: BLE001
            primary_error = exc
            raise
        finally:
            try:
                camera.stop()
            except Exception as stop_exc:            # noqa: BLE001
                if primary_error is None:
                    raise CameraStopError(
                        f"Fetched a lock-in burst but camera.stop() failed: "
                        f"{stop_exc}. The camera may still be acquiring; call "
                        f"stop() or close() and reconnect before acquiring "
                        f"again.") from stop_exc
                raise CameraStopError(
                    f"Lock-in acquisition failed ({primary_error}); "
                    f"camera.stop() also failed during cleanup: {stop_exc}. "
                    f"The camera may still be acquiring; call stop() or "
                    f"close() and reconnect before acquiring again."
                ) from primary_error
