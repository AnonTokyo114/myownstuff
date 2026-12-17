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
    decode_rawiq_blocks,
)

#: Firmware up to and including this version masks two leading frames in each
#: burst (legacy driver rule; both Heliotis reference examples discard them).
_FIRMWARE_WITH_EMPTY_LEADING = (1, 9, 2)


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
        self.leading_frames_discarded = int(discard)
        self.readback = readback
        return dict(readback)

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
