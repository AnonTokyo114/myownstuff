"""The SDK owner: one object that owns the camera handle.

Nothing here imports Harvesters at module level. A machine without the vendor
runtime can import this file, start the GUI and use every other device; the
import happens inside ``connect()`` and the failure names the missing package.

The session is not thread-safe by itself. The intended use, per the report, is
one owner thread: the UI submits commands and this object runs them. Stage 1
keeps it synchronous so it can be tested; the queueing and the Qt bridge come
with the page.
"""

from __future__ import annotations

import os
import re
import time
import uuid
from dataclasses import asdict
from enum import Enum

import numpy as np

from core.heliotis.intensity import IntensityStrategy
from core.heliotis.lockin import (
    OFFSET_FRAME_POLICY,
    LockInStrategy,
    offset_map_differences,
    select_offset_frame_pair,
)
from core.heliotis.models import (
    AcquisitionPacket,
    CameraError,
    CameraStateError,
    CameraStopError,
    IntensityConfig,
    LockInConfig,
    LockInOffsetMap,
    LockInOffsetSample,
    LockInPacket,
    intensity_image,
)
from core.heliotis.timing import timing_plan

#: Environment variable the vendor producer path is read from.
CTI_ENV_VAR = "DIAPHUS_GENTL64_FILE"

#: Enumeration timeout for the producer. The successful lab diagnostic used
#: 5000 ms; without a timeout a stuck producer blocks forever.
ENUMERATION_TIMEOUT_MS = 5000


def update_with_timeout(harvester) -> None:
    """Enumerate with an explicit timeout.

    **Harvesters 1.4.2 does not accept ``update(timeout=...)``.** It exposes
    ``timeout_for_update`` as an attribute, and calling ``update()`` without
    setting it falls back to the default 1000 ms — so a "fallback" that just
    calls ``update()`` silently loses the timeout we asked for.

    Set the attribute when it exists; keep the keyword as a fallback for
    versions that do take it.
    """
    if hasattr(harvester, "timeout_for_update"):
        try:
            harvester.timeout_for_update = ENUMERATION_TIMEOUT_MS
            harvester.update()
            return
        except Exception:                                # noqa: BLE001
            pass
    # 没有属性时试 keyword 形式。**不能先无参调用**：有些版本的
    # update(timeout=None) 会在默认参数下成功，我们就拿不到 5000 ms。
    try:
        harvester.update(timeout=ENUMERATION_TIMEOUT_MS)
    except TypeError:
        harvester.update()

DEFAULT_CONNECT_RETRIES = 3
DEFAULT_RETRY_DELAY_S = 0.0      # the driver waits 3 s; tests do not
DEFAULT_FETCH_TIMEOUT_S = 3.0


class SessionState(str, Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    IDLE = "idle"
    ACQUIRING = "acquiring"
    CALIBRATING = "calibrating"
    STOPPING = "stopping"
    ERROR = "error"


#: An IPv4 address embedded in a device identity.
_IP_PATTERN = re.compile(
    r"(?<!\d)(\d{1,3}(?:\.\d{1,3}){3})(?!\d)")

#: ``\b`` does not work here: the identity is
#: ``DiaphusTL_DEV_192.168.2.78`` and ``_`` is a word
#: character, so there is no boundary before the address.
#: Digit-based lookarounds are what actually isolate it.


def identity_matches(identity: str, requested: str) -> bool:
    """Does this device identity correspond to ``requested``?

    Exact string match, or an exact match of the IPv4 address inside it.

    **Not a substring test**: ``"192.168.2.7" in "DiaphusTL_DEV_192.168.2.78"``
    is True, so asking for .7 silently selected .78. Asking for the full
    identity still works.
    """
    identity = identity or ""
    requested = (requested or "").strip()
    if not requested:
        return False
    if identity == requested:
        return True
    if _IP_PATTERN.fullmatch(requested):
        return requested in _IP_PATTERN.findall(identity)
    return False


def _default_harvester_factory():
    """Build a **Harvester instance**, or explain why it is unavailable.

    This returns the instance, not the class. Returning ``Harvester`` itself
    made ``self._harvester_factory()`` produce the class object, so the next
    call (``harvester.add_file(cti)``) failed with "missing 1 required
    positional argument: self" — the vendor path could never connect.
    """
    try:
        from harvesters.core import Harvester            # noqa: PLC0415
    except ImportError as exc:
        raise CameraError(
            "Harvesters is not installed, so the Heliotis C4 cannot be "
            "opened. Install the camera extras from "
            "requirements-heliotis.txt on the camera computer. The rest of "
            "the application works without it.") from exc
    return Harvester()


class CameraSession:
    """Owns one camera handle and the strategy that talks to it."""

    def __init__(self, harvester_factory=None, *, connect_retries: int = 3,
                 retry_delay_s: float = DEFAULT_RETRY_DELAY_S,
                 fetch_timeout_s: float = DEFAULT_FETCH_TIMEOUT_S) -> None:
        self._harvester_factory = (
            harvester_factory or _default_harvester_factory)
        self._connect_retries = max(1, int(connect_retries))
        self._retry_delay_s = float(retry_delay_s)
        self._fetch_timeout_s = float(fetch_timeout_s)

        self._harvester = None
        self._camera = None
        self._strategy: IntensityStrategy | LockInStrategy | None = None
        self._config: IntensityConfig | LockInConfig | None = None
        self._state = SessionState.DISCONNECTED
        self._session_revision = 0
        self._burst_id = 0
        self._last_error: str | None = None
        self._running = False
        #: An acquisition burst could not be stopped; the camera may still be
        #: acquiring. Further acquisition is blocked until stop() succeeds.
        self._acquisition_stop_failed = False
        self._camera_identity: str | None = None
        self._raw_shape: tuple[int, int] | None = None
        self._offset_map: LockInOffsetMap | None = None
        self._offset_enabled = False
        self._offset_restore_pending = False
        self._offset_saved_modulation: str | None = None

    # ---- state -------------------------------------------------------
    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def config(self) -> IntensityConfig | LockInConfig | None:
        return self._config

    @property
    def mode(self) -> str | None:
        """``"intensity"``, ``"lockin"``, or None while disconnected."""
        if self._config is None:
            return None
        return "lockin" if isinstance(self._config, LockInConfig) \
            else "intensity"

    @property
    def session_revision(self) -> int:
        return self._session_revision

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def _config_snapshot(self) -> dict | None:
        config = self._config
        if config is None:
            return None
        if isinstance(config, LockInConfig):
            return {
                "mode": "lockin",
                "ref_frequency_hz": config.ref_frequency_hz,
                "sensitivity": config.sensitivity,
                "time_constant_periods": config.time_constant_periods,
                "coupling": config.coupling,
                "burst_frames": config.burst_frames,
                "reference_source_type": config.reference_source_type,
                "reference_source_signal": config.reference_source_signal,
                "reference_frequency_scaler":
                    config.reference_frequency_scaler,
                "expected_frequency_deviation":
                    config.expected_frequency_deviation,
                "measurement_initiation_mode":
                    config.measurement_initiation_mode,
                "measurement_trigger_source":
                    config.measurement_trigger_source,
                "crop_pixels": config.crop_pixels,
                "ip_address": config.ip_address,
            }
        return {
            "mode": "intensity",
            "ref_frequency_hz": config.ref_frequency_hz,
            "exposure_us": config.exposure_us,
            "n_periods": config.n_periods,
            "n_frames": config.n_frames,
            "frame_duration_us": config.frame_duration_us,
            "max_exposure_us": config.max_exposure_us,
            "ip_address": config.ip_address,
        }

    def status(self) -> dict:
        """A cached snapshot — the UI must read this, not the node map."""
        return {
            "state": self._state.value,
            "mode": self.mode,
            "config": self._config_snapshot(),
            "camera_identity": self._camera_identity,
            "readback": (
                dict(self._strategy.readback)
                if isinstance(self._strategy, LockInStrategy) else None),
            "offset": self._offset_status(),
            "session_revision": self._session_revision,
            "burst_id": self._burst_id,
            "last_error": self._last_error,
        }

    def _expected_lockin_shape(self) -> tuple[int, int]:
        if self._raw_shape is None:
            raise CameraStateError("The camera does not report a sensor shape.")
        rows, cols = self._raw_shape
        config = self._config
        if isinstance(config, LockInConfig) and config.crop_pixels:
            if rows <= 2 * config.crop_pixels:
                raise CameraError(
                    f"crop of {config.crop_pixels} rows would remove the "
                    f"whole {rows}-row image.")
            rows -= 2 * config.crop_pixels
        return (int(rows), int(cols))

    def _offset_differences(self, offset_map: LockInOffsetMap) -> dict:
        if not isinstance(self._config, LockInConfig) or \
                not isinstance(self._strategy, LockInStrategy):
            return {"mode": ("lockin", self.mode)}
        try:
            cropped_shape = self._expected_lockin_shape()
        except CameraError:
            cropped_shape = None
        return offset_map_differences(
            offset_map, self._config,
            camera_identity=self._camera_identity,
            raw_shape=self._raw_shape,
            cropped_shape=cropped_shape,
            readback=self._strategy.readback)

    def _offset_status(self) -> dict:
        offset_map = self._offset_map
        info = {
            "map_present": offset_map is not None,
            "enabled": bool(self._offset_enabled),
            "effective": False,
            "compatible": False,
            "differences": {},
            "restore_pending": bool(self._offset_restore_pending),
            "map": None,
        }
        if offset_map is not None:
            differences = self._offset_differences(offset_map)
            compatible = not differences
            info["compatible"] = compatible
            info["differences"] = differences
            info["map"] = offset_map.metadata()
            info["effective"] = bool(compatible and self._offset_enabled)
        return info

    def _require(self, allowed: tuple[SessionState, ...]) -> None:
        if self._state not in allowed:
            raise CameraStateError(
                f"Cannot do that while {self._state.value}; "
                f"expected one of {[s.value for s in allowed]}.")

    # ---- connect -----------------------------------------------------
    def connect(self, config: IntensityConfig | LockInConfig | None = None
                ) -> None:
        """Open the camera in the acquisition mode selected by ``config``.

        Passing ``IntensityConfig`` (the default) keeps the validated intensity
        profile. Passing ``LockInConfig`` selects the separate lock-in strategy.
        """
        if self._state is not SessionState.DISCONNECTED:
            raise CameraStateError(
                f"Already {self._state.value}; disconnect first.")
        config = config or IntensityConfig()
        self._state = SessionState.CONNECTING
        self._last_error = None
        self._acquisition_stop_failed = False
        self._camera_identity = None
        self._raw_shape = None
        self._offset_map = None
        self._offset_enabled = False
        self._offset_restore_pending = False
        self._offset_saved_modulation = None
        for attempt in range(1, self._connect_retries + 1):
            try:
                self._open(config)
            except Exception as exc:                     # noqa: BLE001
                self._cleanup_handles()
                if attempt >= self._connect_retries:
                    self._state = SessionState.ERROR
                    self._last_error = str(exc)
                    raise CameraError(
                        f"Could not connect to the camera at "
                        f"{config.ip_address}: {exc}") from exc
                if self._retry_delay_s:
                    time.sleep(self._retry_delay_s)
                continue
            self._config = config
            self._session_revision += 1
            self._burst_id = 0
            self._state = SessionState.IDLE
            return

    def _open(self, config: IntensityConfig | LockInConfig) -> None:
        cti_file = os.environ.get(CTI_ENV_VAR)
        if not cti_file:
            raise CameraError(
                f"Environment variable {CTI_ENV_VAR} is not set. It must "
                f"point at the vendor GenTL producer (.cti) file.")

        harvester = self._harvester_factory()
        # **一拿到就登记所有权**。放在 update() 成功之后的话，初始化中途
        # 抛异常时清理函数拿不到它，producer 永远不会 reset。
        self._harvester = harvester
        harvester.add_file(cti_file)
        update_with_timeout(harvester)

        infos = list(getattr(harvester, "device_info_list", []) or [])
        identities = [getattr(info, "id_", "") for info in infos]
        if not identities:
            raise CameraError(
                "The producer reported no devices. Check that the camera is "
                "powered, on the same subnet, and that the .cti file matches "
                "this installation.")

        # **Do not fall back to device 0.** The supplied driver silently
        # used the first camera when the requested IP was absent, which means
        # a stale address quietly drives whatever is plugged in.
        selected = None
        for index, identity in enumerate(identities):
            if identity_matches(identity, config.ip_address):
                selected = index
                break
        if selected is None:
            raise CameraError(
                f"No device matching {config.ip_address}. Discovered: "
                f"{identities}. Fix the address or the camera selection.")

        camera = harvester.create(selected)
        self._camera = camera
        self._camera_identity = identities[selected]
        node_map = camera.remote_device.node_map
        if isinstance(config, LockInConfig):
            lockin = LockInStrategy(node_map)
            lockin.initial_setup()
            lockin.configure(config)
            self._raw_shape = lockin.sensor_shape()
            self._strategy = lockin
        else:
            intensity = IntensityStrategy(node_map)
            # 把配置里的 periods/frames 真正写进去 —— 不传的话会用模块常量
            intensity.initial_setup(config.n_periods, config.n_frames)
            intensity.apply_timing(config.ref_frequency_hz,
                                   config.exposure_us, config.n_periods)
            self._strategy = intensity

    # ---- configure ---------------------------------------------------
    def configure(self, config: IntensityConfig | LockInConfig):
        """Apply new settings. Allowed while idle.

        The acquisition mode is fixed for the lifetime of a connection:
        switching intensity <-> lock-in requires ``close()`` and a reconnect
        (the UI must stop and release the old profile first).

        A failure part-way through the register writes leaves the camera in an
        unknown state: the session therefore goes to ERROR rather than
        pretending the previous configuration still describes the hardware.
        """
        self._require((SessionState.IDLE,))
        if self._strategy is None:
            raise CameraStateError("Not connected.")
        mode_mismatch = (
            isinstance(config, LockInConfig)
            != isinstance(self._strategy, LockInStrategy))
        if mode_mismatch:
            raise CameraStateError(
                "Changing acquisition mode (intensity <-> lock-in) requires "
                "close() and a reconnect; it cannot be done on a live "
                "session.")
        if isinstance(config, LockInConfig):
            assert isinstance(self._strategy, LockInStrategy)
            # An applied acquisition change invalidates the active correction.
            self._offset_enabled = False
            try:
                self._quiesce()
                self._strategy.configure(config)
                self._raw_shape = self._strategy.sensor_shape()
            except Exception as exc:                 # noqa: BLE001
                self._state = SessionState.ERROR
                self._last_error = (
                    f"Lock-in configuration write failed part-way through: "
                    f"{exc}. The camera may hold a mix of old and new "
                    f"values; reconnect before acquiring.")
                raise
            self._config = config
            # A configuration change starts a new revision: packets captured
            # with the old one are stale by definition.
            self._session_revision += 1
            self._burst_id = 0
            return None

        assert isinstance(self._strategy, IntensityStrategy)
        strategy = self._strategy
        try:
            # **先停采集并清空缓冲**。producer 的 FIFO 里可能还留着旧
            # 配置下抓的帧；不停不清的话，下一个包会把它们当成新配置
            # 的数据，还带着新 revision。
            self._quiesce()
            # 帧参数也要写：只改 config 不动节点，会让硬件和记录分叉。
            strategy.set_frame_shape(config.n_periods, config.n_frames)
            plan = strategy.apply_timing(config.ref_frequency_hz,
                                         config.exposure_us,
                                         config.n_periods)
        except Exception as exc:                     # noqa: BLE001
            self._state = SessionState.ERROR
            self._last_error = (
                f"Configuration write failed part-way through: {exc}. The "
                f"camera may hold a mix of old and new values; reconnect "
                f"before acquiring.")
            raise
        self._config = config
        # A configuration change starts a new revision: packets captured with
        # the old one are stale by definition.
        self._session_revision += 1
        self._burst_id = 0
        return plan

    def _quiesce(self) -> None:
        """Stop acquisition and drop anything already queued.

        Called before a configuration change. The producer keeps a FIFO, so
        without this a frame captured at the old settings can be returned as
        the first result of the new ones.
        """
        camera = self._camera
        if camera is None:
            return
        # **失败必须传出去**。吞掉的后果很具体：队列里的旧帧还在，新配置
        # 照写，于是下一次采集把 7000 Hz 的数据标成 6000 Hz。
        try:
            camera.stop()
        except Exception as exc:                     # noqa: BLE001
            raise CameraError(
                f"Could not stop acquisition before reconfiguring: {exc}. "
                f"The configuration was not changed.") from exc
        drain = getattr(camera, "drain", None)
        if callable(drain):
            try:
                drain()
            except Exception as exc:                 # noqa: BLE001
                raise CameraError(
                    f"Could not clear the frame queue before "
                    f"reconfiguring: {exc}. The configuration was not "
                    f"changed.") from exc

    def plan_for(self, config: IntensityConfig | LockInConfig):
        """The timing plan without touching the camera (for the UI).

        Must use the same period count the hardware will use, or the preview
        shows 283 µs while the actual dead time is 14 569 µs. Lock-in has no
        exposure timing plan; this is intensity-only.
        """
        if isinstance(config, LockInConfig) or \
                isinstance(self._strategy, LockInStrategy):
            raise CameraStateError(
                "plan_for() is intensity-only; lock-in has no exposure timing "
                "plan.")
        return timing_plan(config.ref_frequency_hz, config.exposure_us,
                           config.n_periods)

    # ---- lock-in offset acquisition / correction ---------------------
    def set_offset_correction_enabled(self, enabled: bool) -> bool:
        """Enable/disable correction using a compatible, fully acquired map."""
        if not isinstance(self._config, LockInConfig):
            raise CameraStateError(
                "Offset correction is only available in the lock-in profile.")
        if self._state is not SessionState.IDLE:
            raise CameraStateError(
                f"Cannot change offset correction while "
                f"{self._state.value}.")
        if enabled:
            offset_map = self._offset_map
            if offset_map is None:
                raise CameraStateError(
                    "No offset map has been acquired; correction cannot be "
                    "enabled.")
            differences = self._offset_differences(offset_map)
            if differences:
                detail = ", ".join(sorted(differences))
                raise CameraStateError(
                    f"Offset map is stale/incompatible ({detail}); acquire "
                    f"a new map before enabling correction.")
            self._offset_enabled = True
        else:
            self._offset_enabled = False
        return self._offset_enabled

    def begin_offset_acquisition(self, attempts: int = 10) -> dict:
        """Temporarily switch internal modulation Off for calibration.

        The modulation mode is saved and restored on the owner thread. The
        worker pauses preview and calls this once, then per-burst
        ``acquire_offset_sample()`` and finally ``finish_offset_acquisition()``
        or ``abort_offset_acquisition()``. Ordinary configure/acquire calls are
        refused while CALIBRATING.
        """
        self._require((SessionState.IDLE,))
        if not isinstance(self._config, LockInConfig) or \
                not isinstance(self._strategy, LockInStrategy):
            raise CameraStateError(
                "Offset acquisition requires a connected lock-in session.")
        if isinstance(attempts, bool) or not isinstance(attempts, int) or \
                attempts < 1:
            raise CameraError(
                f"attempts must be a positive integer, got {attempts!r}.")
        old_mode = self._strategy.read_modulation_mode()
        # Establish the restoration obligation BEFORE the first mutating
        # write. A node write can take effect and still raise (lost
        # acknowledgement); then the rollback is the only thing that knows
        # the generator may be Off.
        self._offset_saved_modulation = old_mode
        self._offset_restore_pending = True
        try:
            self._strategy.set_modulation_mode("Off")
        except Exception as exc:                     # noqa: BLE001
            try:
                self._strategy.set_modulation_mode(old_mode)
            except Exception as rollback_exc:         # noqa: BLE001
                self._state = SessionState.ERROR
                self._last_error = (
                    f"Offset acquisition could not switch "
                    f"SignalGeneratorModulationMode Off: {exc}; restoring the "
                    f"saved mode {old_mode!r} also failed: {rollback_exc}. "
                    f"The generator may still be Off; call stop()/abort or "
                    f"close() and reconnect before acquiring.")
                raise CameraError(self._last_error) from exc
            self._offset_restore_pending = False
            self._offset_saved_modulation = None
            raise CameraError(
                f"Could not switch SignalGeneratorModulationMode Off for "
                f"offset acquisition: {exc}") from exc
        self._state = SessionState.CALIBRATING
        self._last_error = None
        self._offset_attempts = int(attempts)
        return {"attempts": int(attempts), "saved_modulation_mode": old_mode}

    def acquire_offset_sample(self) -> LockInOffsetSample:
        """One calibration burst; returns the **last retained** I/Q frame pair."""
        self._require((SessionState.CALIBRATING,))
        if self._camera is None or \
                not isinstance(self._strategy, LockInStrategy) or \
                not isinstance(self._config, LockInConfig):
            raise CameraStateError("Not connected to a lock-in camera.")
        try:
            burst = self._strategy.acquire_burst(
                self._camera, self._config, self._fetch_timeout_s)
            i_frame, q_frame = select_offset_frame_pair(burst.iq)
            return LockInOffsetSample(
                i_frame=i_frame, q_frame=q_frame,
                raw_planes=int(burst.raw_planes),
                leading_frames_discarded=int(
                    burst.leading_frames_discarded))
        except CameraStopError as exc:
            self._acquisition_stop_failed = True
            self._state = SessionState.ERROR
            self._last_error = str(exc)
            raise
        except Exception as exc:                     # noqa: BLE001
            self._last_error = str(exc)
            raise

    def _restore_offset_modulation(self) -> None:
        saved = self._offset_saved_modulation
        try:
            self._strategy.set_modulation_mode(saved)
        except Exception as exc:                     # noqa: BLE001
            self._state = SessionState.ERROR
            self._last_error = (
                f"Failed to restore SignalGeneratorModulationMode={saved!r} "
                f"after offset acquisition: {exc}. The generator state may "
                f"not be restored; close() and reconnect before acquiring.")
            raise CameraError(self._last_error) from exc
        self._offset_restore_pending = False
        self._offset_saved_modulation = None
        try:
            self._strategy.refresh_led_readback()
        except Exception:                            # noqa: BLE001
            pass

    def abort_offset_acquisition(self) -> None:
        """Cancel calibration and restore the saved modulation mode."""
        if not self._offset_restore_pending:
            return
        if self._strategy is None:
            self._offset_restore_pending = False
            self._offset_saved_modulation = None
            return
        self._restore_offset_modulation()
        if self._state is SessionState.CALIBRATING or (
                self._state is SessionState.ERROR
                and not self._acquisition_stop_failed):
            self._state = SessionState.IDLE
            self._last_error = None

    def finish_offset_acquisition(self, i_sum=None, q_sum=None,
                                  successful_captures: int = 0,
                                  attempted_captures: int = 0
                                  ) -> LockInOffsetMap | None:
        """Restore modulation, then install the averaged map atomically.

        ``i_sum``/``q_sum`` are per-pixel sums over successful captures and
        are divided by the actual successful count. A zero-success attempt
        returns None and leaves the previous map untouched. If a stop failure
        left the session in ERROR, modulation is restored but no map is
        installed and the ERROR state is preserved.
        """
        if not self._offset_restore_pending:
            raise CameraStateError("No offset acquisition is in progress.")
        if self._state not in (SessionState.CALIBRATING, SessionState.ERROR):
            raise CameraStateError(
                f"Cannot finish offset acquisition while "
                f"{self._state.value}.")
        prior_state = self._state
        self._restore_offset_modulation()
        if prior_state is not SessionState.CALIBRATING:
            # A prior stop failure keeps its ERROR state; do not install.
            # (An ERROR that only came from an earlier restore failure is now
            # recovered because the restore succeeded.)
            if not self._acquisition_stop_failed:
                self._state = SessionState.IDLE
                self._last_error = None
            return None
        if isinstance(successful_captures, bool) or \
                not isinstance(successful_captures, int) or \
                successful_captures < 0:
            self._state = SessionState.IDLE
            self._last_error = "Invalid offset capture count."
            raise CameraError(self._last_error)
        if isinstance(attempted_captures, bool) or \
                not isinstance(attempted_captures, int) or \
                attempted_captures < successful_captures:
            self._state = SessionState.IDLE
            self._last_error = (
                "attempted_captures must be >= successful_captures.")
            raise CameraError(self._last_error)
        if successful_captures == 0:
            self._state = SessionState.IDLE
            self._last_error = (
                f"Offset acquisition failed: 0 of {attempted_captures} "
                f"captures succeeded; the previous map is unchanged.")
            return None
        try:
            expected = self._expected_lockin_shape()
            for name, value in (("i_sum", i_sum), ("q_sum", q_sum)):
                if not isinstance(value, np.ndarray) or value.ndim != 2 or \
                        value.shape != expected:
                    raise CameraError(
                        f"{name} must be a 2-D array with shape {expected}, "
                        f"got {getattr(value, 'shape', type(value).__name__)}.")
                if not np.all(np.isfinite(value)):
                    raise CameraError(f"{name} contains non-finite values.")
            config = self._config
            assert isinstance(config, LockInConfig)
            assert isinstance(self._strategy, LockInStrategy)
            offset_i = (np.asarray(i_sum, dtype=np.float64)
                        / float(successful_captures)).copy()
            offset_q = (np.asarray(q_sum, dtype=np.float64)
                        / float(successful_captures)).copy()
            offset_map = LockInOffsetMap(
                map_id=uuid.uuid4().hex,
                offset_i=offset_i,
                offset_q=offset_q,
                created_at_s=time.time(),
                attempted_captures=int(attempted_captures),
                successful_captures=int(successful_captures),
                selected_frame_policy=OFFSET_FRAME_POLICY,
                camera_identity=self._camera_identity,
                applied_config=asdict(config),
                readback=dict(self._strategy.readback),
                raw_shape=self._raw_shape,
                crop_pixels=int(config.crop_pixels),
                led_settings=dict(
                    self._strategy.readback.get("led_settings") or {}),
                notes=(
                    "per-pixel I/Q baseline; last retained frame from each "
                    "successful capture; divided by actual successful count",
                    "internal SignalGeneratorModulationMode was Off during "
                    "capture and restored afterwards",
                    "lock-in I/Q profile map only; not intensity/phase/gain "
                    "calibration",
                ),
            )
            self._offset_map = offset_map
            self._state = SessionState.IDLE
            self._last_error = None
            return offset_map
        except Exception as exc:                     # noqa: BLE001
            self._state = SessionState.IDLE
            self._last_error = str(exc)
            raise

    # ---- acquire -----------------------------------------------------
    def acquire_once(self) -> AcquisitionPacket | LockInPacket:
        """One burst. The caller stops by not calling it again."""
        self._require((SessionState.IDLE,))
        if self._acquisition_stop_failed:
            raise CameraStateError(
                "A previous acquisition could not be stopped; the camera "
                "may still be acquiring. Call stop() (or close() and "
                "reconnect) before acquiring again.")
        if self._camera is None or self._strategy is None:
            raise CameraStateError("Not connected.")
        if self._config is None:
            raise CameraStateError("No configuration applied.")
        self._state = SessionState.ACQUIRING
        started = time.time()
        try:
            if isinstance(self._config, LockInConfig):
                packet = self._acquire_lockin(started)
            else:
                packet = self._acquire_intensity(started)
        except Exception as exc:                         # noqa: BLE001
            if isinstance(exc, CameraStopError):
                self._acquisition_stop_failed = True
                self._state = SessionState.ERROR
            else:
                self._state = SessionState.IDLE
            self._last_error = str(exc)
            raise
        self._state = SessionState.IDLE
        return packet

    def _acquire_intensity(self, started: float) -> AcquisitionPacket:
        assert isinstance(self._config, IntensityConfig)
        assert isinstance(self._strategy, IntensityStrategy)
        # **不要靠模拟器的 `.started` 属性**：真实 Harvesters 的相机
        # 没有它，getattr 的默认值 True 会让 start() 永远被跳过，于是
        # 采集一次都没有真正开始。start() 在 SDK 上是幂等的。
        try:
            self._camera.start()
        except Exception as start_exc:               # noqa: BLE001
            # start() can fail after the SDK has already started the stream.
            # Always attempt stop() before giving up; if that also fails the
            # camera may still be acquiring and acquisition stays blocked.
            try:
                self._camera.stop()
            except Exception as stop_exc:            # noqa: BLE001
                raise CameraStopError(
                    f"Intensity acquisition failed to start ({start_exc}); "
                    f"camera.stop() also failed during cleanup: {stop_exc}. "
                    f"The camera may still be acquiring; call stop() or "
                    f"close() and reconnect before acquiring again."
                ) from start_exc
            raise
        blocks = self._strategy.acquire_burst(
            self._camera, self._config.n_frames, self._fetch_timeout_s)
        # 解码后的**逻辑**帧数必须等于配置。原始平面数是 2 倍，
        # 不再是判断依据。
        if blocks.shape[1] != self._config.n_frames:
            raise CameraError(
                f"decoded {blocks.shape[1]} logical frames but the "
                f"configuration says {self._config.n_frames}. The camera "
                f"and the applied settings disagree; reconnect.")
        image = intensity_image(blocks)
        self._burst_id += 1
        return AcquisitionPacket(
            mode="intensity",
            config=self._config,
            session_revision=self._session_revision,
            burst_id=self._burst_id,
            shape=(int(image.shape[0]), int(image.shape[1])),
            image=image,
            host_time_s=started,
            frame_ids=None,
            notes=(
                f"rawIQ: {2 * self._config.n_frames} planes "
                f"(2 channels x {self._config.n_frames} frames); "
                f"intensity = block 0, frames 1 - -2",
                "raw; no offset calibration applied",
            ),
        )

    def _acquire_lockin(self, started: float) -> LockInPacket:
        assert isinstance(self._config, LockInConfig)
        assert isinstance(self._strategy, LockInStrategy)
        burst = self._strategy.acquire_burst(
            self._camera, self._config, self._fetch_timeout_s)
        self._burst_id += 1
        return LockInPacket(
            mode="lockin",
            config=self._config,
            session_revision=self._session_revision,
            burst_id=self._burst_id,
            shape=(int(burst.iq.shape[1]), int(burst.iq.shape[2]),
                   int(burst.iq.shape[3])),
            iq=burst.iq,
            host_time_s=started,
            raw_planes=int(burst.raw_planes),
            leading_frames_discarded=int(burst.leading_frames_discarded),
            readback=dict(burst.readback),
            notes=(
                f"rawIQ: {burst.raw_planes} planes (2 channels x "
                f"{self._config.burst_frames} frames); leading frames "
                f"discarded: {burst.leading_frames_discarded}; crop "
                f"{self._config.crop_pixels} rows once on both I and Q",
                "raw lock-in words; no offset/phase/gain calibration applied",
                "lock-in payload layout assumes the legacy 2 x burst_frames "
                "blocked layout; hardware validation pending",
            ),
        )

    # ---- stop / close ------------------------------------------------
    def stop(self) -> None:
        """Stop acquisition. Safe to call when already stopped."""
        if self._state is SessionState.DISCONNECTED:
            return
        if self._offset_restore_pending:
            # Cancelling a calibration must also restore the generator mode.
            self.abort_offset_acquisition()
        # ERROR 不是"正在采集"，stop() 既没必要也**不该**改写它 ——
        # 之前无条件设 STOPPING，把"配置写了一半"这条信息抹掉了。
        if self._state is SessionState.ERROR:
            if self._camera is not None:
                if self._acquisition_stop_failed:
                    # Recovery from a burst whose stop failed: only a
                    # successful stop clears the block.
                    try:
                        self._camera.stop()
                    except Exception as exc:         # noqa: BLE001
                        self._last_error = (
                            f"stop() failed while clearing a burst whose stop "
                            f"already failed: {exc}. The camera may still be "
                            f"acquiring; close() and reconnect.")
                        raise
                    self._acquisition_stop_failed = False
                    self._last_error = None
                    self._state = SessionState.IDLE
                    return
                try:
                    self._camera.stop()
                except Exception:                    # noqa: BLE001
                    pass
            return
        self._state = SessionState.STOPPING
        try:
            if self._camera is not None:
                self._camera.stop()
        finally:
            self._running = False
            # **只把 STOPPING 收回到 IDLE**。ERROR 是"配置可能已半途写入"，
            # stop() 并不能修复它；把它改回 IDLE 会让下一次采集带着错误的
            # 标签继续跑。
            if self._state is SessionState.STOPPING:
                self._state = SessionState.IDLE

    def close(self) -> None:
        """Release the camera and the producer.

        Synchronous in stage 1. The page will run it on the owner thread and
        keep the device lease until it returns — the report's point is that
        returning early while the worker is still alive is not enough.
        """
        # stop() 可能抛（SDK 的 stop 失败）。无论它是否成功，句柄都必须
        # 释放 —— 否则 close() 之后还留着一个打开的相机，而状态看起来
        # 已经断开。
        try:
            if self._offset_restore_pending:
                self.abort_offset_acquisition()
        except Exception as exc:                     # noqa: BLE001
            self._last_error = (
                f"offset modulation restore failed during close: {exc}")
        try:
            self.stop()
        except Exception as exc:                     # noqa: BLE001
            self._last_error = f"stop() failed during close: {exc}"
        finally:
            self._cleanup_handles()
            self._state = SessionState.DISCONNECTED
            self._config = None
            self._strategy = None
            self._acquisition_stop_failed = False
            self._camera_identity = None
            self._raw_shape = None
            self._offset_map = None
            self._offset_enabled = False
            self._offset_restore_pending = False
            self._offset_saved_modulation = None

    def _cleanup_handles(self) -> None:
        camera, self._camera = self._camera, None
        if camera is not None:
            try:
                camera.destroy()
            except Exception as exc:                     # noqa: BLE001
                # 释放失败必须让人知道：句柄可能还在，另一个窗口不该
                # 以为这台相机空了。
                self._last_error = (
                    f"destroy() failed: {exc}. The camera handle may still "
                    f"be open.")
        # producer 也要释放。不 reset 的后果在实验室出现过：第二次
        # open 时发现不了设备。
        harvester, self._harvester = self._harvester, None
        reset = getattr(harvester, "reset", None)
        if callable(reset):
            try:
                reset()
            except Exception as exc:                     # noqa: BLE001
                self._last_error = (
                    f"producer reset failed: {exc}. The next connection may "
                    f"not see the camera.")

    def __enter__(self) -> "CameraSession":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
