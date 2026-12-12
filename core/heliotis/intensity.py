"""The intensity-mode register sequence.

Ported from the supplied ``Heliotis_C4`` driver, with the node access isolated
so the same code runs against the fake node map and against a real camera.

Everything here is a method on a strategy object that the session owns; the
strategy never starts threads and never touches Qt.
"""

from __future__ import annotations

import numpy as np

from core.heliotis.models import (
    N_FRAMES,
    N_PERIODS,
    CameraError,
    TimingPlan,
)
from core.heliotis.timing import timing_plan


class IntensityStrategy:
    """Writes the intensity-mode registers and fetches a burst."""

    def __init__(self, node_map) -> None:
        self._node = node_map
        self._initialised = False

    # ------------------------------------------------------------------
    def initial_setup(self) -> None:
        """Register the camera runs with; written once while idle."""
        if self._initialised:
            return
        node = self._node

        node.TransferQueueMaxBlockCount.value = 2
        for trigger in ("RecordingStart", "FrameStart", "AcquisitionStart"):
            node.TriggerSelector.value = trigger
            node.TriggerMode.value = "Off"

        node.ReverseX.value = False
        node.ReverseY.value = True
        node.Rotation.value = 270

        node.DeviceOperationMode.value = "LockInCam"
        node.Scan3dExtractionMethod.value = "rawIQ"
        node.LowLevelMode.value = "On"

        for index, value in enumerate([1, 1, 1, 2]):
            node.S4DevU32Selector.value = index
            node.S4DevU32Value.value = value

        if node.SensorPixelWidth.value == 12:
            node.DAC0Selector.value = 7
            node.DAC0Value.value = int(1.02 / 3.3 * 4096)
            node.DAC0Selector.value = 5
            node.DAC0Value.value = int(0.75 / 3.3 * 4096)
        else:
            node.DAC0Selector.value = 4
            node.DAC0Value.value = int(1.7 / 3.3 * 4096)

        node.LockInTargetTimeConstantNPeriods.value = N_PERIODS
        node.AcquisitionBurstFrameCount.value = N_FRAMES
        self._initialised = True

    # ------------------------------------------------------------------
    def apply_timing(self, ref_frequency_hz: int,
                     exposure_us: int) -> TimingPlan:
        """Validate and write the four timing registers."""
        self.initial_setup()
        plan = timing_plan(ref_frequency_hz, exposure_us)
        node = self._node
        node.LockInTargetReferenceFrequency.value = plan.ref_frequency_hz
        for index, value in enumerate(plan.register_values, start=1):
            node.S4DevFloatSelector.value = index
            node.S4DevFloatValue.value = value
        return plan

    # ------------------------------------------------------------------
    def sensor_shape(self) -> tuple[int, int]:
        node = self._node
        return int(node.Height.value), int(node.Width.value)

    def acquire_burst(self, camera, timeout: float) -> np.ndarray:
        """Fetch one burst as ``(frames, rows, cols)`` of raw codes.

        The packed decoding (``% 2**15 // 4``) is the driver's and is kept; the
        *difference* between frames is where the signedness bug lived, and that
        is done in ``models.intensity_image``.
        """
        rows, cols = self.sensor_shape()
        with camera.fetch(timeout=timeout) as buffer:
            components = buffer.payload.components
            if len(components) < 4:
                raise CameraError(
                    f"expected at least 4 payload components, got "
                    f"{len(components)}.")
            frames = [
                component.data % 2 ** 15 // 4
                for component in components[:4]
            ]
        burst = np.array(frames)
        if burst.ndim != 3 or burst.shape[0] < 4:
            raise CameraError(f"malformed payload shape {burst.shape}.")
        if burst.shape[1:] != (rows, cols):
            raise CameraError(
                f"payload {burst.shape[1:]} does not match the node map "
                f"({rows}, {cols}).")
        return burst
