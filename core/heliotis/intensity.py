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
    def initial_setup(self, n_periods: int | None = None,
                      n_frames: int | None = None) -> None:
        """Register the camera runs with; written once while idle.

        ``n_periods`` and ``n_frames`` come from the configuration. The first
        version wrote the module constants here and accepted any config, so a
        caller asking for 200 periods / 8 frames got 100 / 4 on the hardware
        while the packet recorded 200 / 8.
        """
        if self._initialised:
            return
        periods = N_PERIODS if n_periods is None else int(n_periods)
        frames = N_FRAMES if n_frames is None else int(n_frames)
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

        node.LockInTargetTimeConstantNPeriods.value = periods
        node.AcquisitionBurstFrameCount.value = frames
        self._initialised = True

    # ------------------------------------------------------------------
    def set_frame_shape(self, n_periods: int, n_frames: int) -> None:
        """Write the periods/frames registers (idle only).

        Kept separate from ``initial_setup`` so ``configure()`` can change them
        without redoing the whole mode setup — but it does have to happen, or
        the node keeps 100/4 while the config says otherwise.
        """
        node = self._node
        node.LockInTargetTimeConstantNPeriods.value = int(n_periods)
        node.AcquisitionBurstFrameCount.value = int(n_frames)

    def apply_timing(self, ref_frequency_hz: int, exposure_us: int,
                     n_periods: int | None = None) -> TimingPlan:
        """Validate and write the four timing registers.

        ``n_periods`` must match what is in the node, because the frame
        duration is ``N / f``. Computing with the module default while the
        register holds 200 produced a 283 µs dead time instead of 14 569 µs.
        """
        self.initial_setup()
        plan = timing_plan(ref_frequency_hz, exposure_us,
                           n_periods if n_periods is not None else N_PERIODS)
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
            # **用完整载荷**。固定 [:4] 时，配置 8 帧的相机只看到前 4 帧，
            # "第 1 帧减倒数第 2 帧"就变成了第 1 减第 3，结果完全不对。
            frames = []
            for component in components:
                data = component.data
                # **Harvesters 给的是展平的一维缓冲**，长度为
                # width*height。直接 np.array 会得到 (4, 5120)，然后被
                # 下面的形状检查拒绝。模拟器提供二维数组，掩盖了这一点。
                flat = np.asarray(data).reshape(-1)
                if flat.size != rows * cols:
                    raise CameraError(
                        f"payload component has {flat.size} values, but the "
                        f"node map says {rows}x{cols} = {rows * cols}.")
                frames.append(
                    (flat % 2 ** 15 // 4).reshape(rows, cols))
        burst = np.array(frames)
        if burst.ndim != 3 or burst.shape[0] < 4:
            raise CameraError(f"malformed payload shape {burst.shape}.")
        if burst.shape[0] != len(components):
            raise CameraError(
                f"stacked {burst.shape[0]} frames from "
                f"{len(components)} components.")
        if burst.shape[1:] != (rows, cols):
            raise CameraError(
                f"payload {burst.shape[1:]} does not match the node map "
                f"({rows}, {cols}).")
        return burst
