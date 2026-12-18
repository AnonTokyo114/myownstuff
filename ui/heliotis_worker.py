"""The Heliotis C4 SDK owner thread.

**Every SDK call runs on this one worker thread** — connect, configure, acquire,
offset calibration, stop and close. The GUI talks to it through signals and
slots only; it never touches a node map or the session directly.

Three properties the design depends on:

* **One finite burst per scheduling turn.** ``_burst`` and the offset
  calibration step each acquire one burst and then re-arm with
  ``QTimer.singleShot(0, ...)``. That returns to the thread's event loop between
  bursts, so queued Stop / Apply / Cancel / Disconnect / Close slots run
  promptly. A blocking ``while`` loop here would starve them.

* **A controller generation.** A fresh ``CameraSession`` restarts its
  ``session_revision`` counter, so the packet revision alone cannot tell you
  whether a callback belongs to the *current* connection. The page increments
  its generation on each connect and passes it in; results carry it back.

* **Offset calibration is a worker-owned sequence.** The legacy estimator is
  ten burst-capture attempts, taking the final retained I/Q frame pair from
  each successful burst and averaging over successful samples. The worker
  pauses preview, switches internal modulation Off, waits 500 ms, captures one
  burst per event-loop turn into streaming sums, restores modulation, and
  resumes preview only when it was running before and nothing failed or
  cancelled it.
"""

from __future__ import annotations

import threading

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot

#: Maximum number of packets queued toward the GUI before the oldest are
#: dropped. The display may be slower than the camera; memory must stay bounded.
PREVIEW_QUEUE_LIMIT = 2

#: Burst retry delay after a transient failure, milliseconds.
BURST_RETRY_MS = 200

#: Delay after switching internal modulation Off before offset captures.
OFFSET_SETTLE_MS = 500


class HeliotisWorker(QObject):
    """Owns the camera session on a dedicated thread."""

    #: ``(generation, packet)`` — an ``AcquisitionPacket`` or ``LockInPacket``.
    packet_ready = Signal(int, object)
    #: ``(generation, status dict)``.
    status_changed = Signal(int, object)
    #: Human-readable progress/error line.
    message = Signal(str)
    #: ``(generation,)`` after close teardown has finished.
    closed = Signal(int)
    #: ``(generation,)`` after connect succeeded.
    connected = Signal(int)
    #: ``(generation,)`` after the worker finished handling a connect error.
    connect_failed = Signal(int)
    #: ``(generation, reason)`` — preview stopped because acquisition failed.
    preview_stopped = Signal(int, str)
    #: ``(generation, attempted, total, text)`` offset calibration progress.
    offset_progress = Signal(int, int, int, str)
    #: ``(generation, LockInOffsetMap)`` after a successful calibration.
    offset_map_ready = Signal(int, object)
    #: ``(generation, result dict)`` when calibration finishes/cancels/fails.
    offset_finished = Signal(int, object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread = QThread()
        self.moveToThread(self._thread)
        self._thread.start()

        self._session = None
        self._mode = "simulated"
        self._previewing = False
        self._generation = 0
        self._closing = False
        #: Backpressure: the GUI sets this after it has consumed the previous
        #: packet. A Qt signal only agrees to queue, so the deque in the page
        #: cannot bound what is already in flight — 100 queued frames were
        #: observed being processed one by one after the GUI recovered.
        self.gui_ready = threading.Event()
        self.gui_ready.set()

        self._offset: dict | None = None
        self._offset_resume_preview = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def shutdown(self) -> None:
        """Stop the thread. Call after the page has requested close."""
        self._previewing = False
        self._thread.quit()
        self._thread.wait(5000)

    @Slot(int, str, object)
    def connect_camera(self, generation: int, mode: str, config) -> None:
        """Open the camera in ``mode`` (``"hardware"``/``"simulated"``).

        ``config`` is the selected ``IntensityConfig`` or ``LockInConfig``;
        the acquisition profile is chosen by its type, independently of the
        connection mode.
        """
        if self._closing:
            # A close is already in progress; do not open a second session
            # that the close path would not know to release.
            return
        if self._offset is not None:
            self._cancel_offset()
        self._generation = int(generation)
        self._mode = mode
        self._closing = False
        self._previewing = False
        self._offset_resume_preview = False
        self.gui_ready.set()
        self.close_session(silent=True)

        from core.heliotis import CameraSession, SimulatedSession

        if mode == "simulated":
            session = SimulatedSession()
        else:
            session = CameraSession(connect_retries=1)
        try:
            session.connect(config)
        except Exception as exc:                     # noqa: BLE001
            self.message.emit(f"Connect failed: {exc}")
            self.status_changed.emit(
                self._generation,
                {"state": "error", "error": str(exc), "mode": mode},
            )
            self.connect_failed.emit(self._generation)
            return
        self._session = session
        self.message.emit(
            f"Connected in {mode} mode.")
        self.message.emit(
            f"Acquisition profile: {type(config).__name__}.")
        self.status_changed.emit(self._generation, session.status())
        self.connected.emit(self._generation)

    @Slot(object)
    def apply_config(self, config) -> None:
        """Apply a new configuration on the owner thread."""
        if self._session is None:
            self.message.emit("Not connected; configuration not applied.")
            return
        if self._offset is not None:
            self.message.emit(
                "Configuration not applied while offset acquisition is "
                "active; cancel it first.")
            return
        try:
            self._session.configure(config)
        except Exception as exc:                     # noqa: BLE001
            self.message.emit(f"Apply failed: {exc}")
            self.status_changed.emit(self._generation, self._session.status())
            return
        from core.heliotis import LockInConfig
        if isinstance(config, LockInConfig):
            self.message.emit(
                f"Applied lock-in: {config.ref_frequency_hz} Hz, sensitivity "
                f"{config.sensitivity}, {config.time_constant_periods} "
                f"periods, {config.coupling}, {config.burst_frames} frames.")
        else:
            self.message.emit(
                f"Applied: {config.ref_frequency_hz} Hz, "
                f"{config.exposure_us} µs exposure.")
        self.status_changed.emit(self._generation, self._session.status())

    @Slot()
    def start_preview(self) -> None:
        if self._session is None:
            self.message.emit("Connect first.")
            return
        if self._offset is not None:
            self.message.emit(
                "Offset acquisition is active; cannot start preview.")
            return
        if not self._previewing:
            self._previewing = True
            self.message.emit("Preview started.")
            QTimer.singleShot(0, self._burst)

    @Slot()
    def stop_preview(self) -> None:
        self._offset_resume_preview = False
        if self._offset is not None:
            self._cancel_offset()
            self._previewing = False
            return
        if self._previewing:
            self.message.emit("Preview stopped.")
        self._previewing = False

    @Slot(int)
    def disconnect_camera(self, generation: int) -> None:
        if self._offset is not None:
            self._cancel_offset()
        self._previewing = False
        self._offset_resume_preview = False
        self.close_session(silent=False)
        self.status_changed.emit(int(generation), {"state": "disconnected"})
        self.closed.emit(int(generation))

    @Slot(int)
    def close_camera(self, generation: int) -> None:
        self._closing = True
        self._previewing = False
        self._offset_resume_preview = False
        if self._offset is not None:
            self._cancel_offset()
        self.close_session(silent=False)
        self.gui_ready.set()
        self.closed.emit(int(generation))

    # ------------------------------------------------------------------
    # Offset acquisition (worker-owned state machine)
    # ------------------------------------------------------------------
    @Slot(int, int)
    def start_offset_acquisition(self, generation: int,
                                attempts: int = 10) -> None:
        if self._closing:
            return
        if self._offset is not None:
            self.message.emit("Offset acquisition is already running.")
            return
        if self._session is None:
            self._emit_offset_result(
                generation, ok=False, error="Not connected to a camera.",
                attempts=int(attempts))
            return
        if getattr(self._session, "mode", None) != "lockin":
            self._emit_offset_result(
                generation, ok=False,
                error="Offset acquisition requires the lock-in profile.",
                attempts=int(attempts))
            return
        was_previewing = self._previewing
        self._offset_resume_preview = was_previewing
        self._previewing = False
        if was_previewing:
            self.message.emit("Preview paused for offset acquisition.")
        try:
            info = self._session.begin_offset_acquisition(int(attempts))
        except Exception as exc:                     # noqa: BLE001
            self.message.emit(f"Offset acquisition could not start: {exc}")
            self._offset_resume_preview = False
            resumed = self._maybe_resume_preview()
            self.status_changed.emit(self._generation,
                                     self._session.status())
            self._emit_offset_result(
                generation, ok=False, error=str(exc),
                attempts=int(attempts), preview_resumed=resumed)
            return
        from core.heliotis.lockin import OffsetAccumulator

        token = object()
        self._offset = {
            "generation": int(generation),
            "attempts": int(attempts),
            "accumulator": OffsetAccumulator(),
            "successes": 0,
            "attempted": 0,
            "errors": [],
            "saved_modulation_mode": info.get("saved_modulation_mode"),
            #: Identity of this calibration. Cancel/retry within the same
            #: connection must not let a delayed callback from the old
            #: calibration start sampling for the new one.
            "token": token,
        }
        self.message.emit(
            f"Offset acquisition started ({attempts} attempts); internal "
            f"modulation Off, settling {OFFSET_SETTLE_MS} ms.")
        self.offset_progress.emit(
            int(generation), 0, int(attempts),
            f"Internal modulation Off; settling {OFFSET_SETTLE_MS} ms")
        self.status_changed.emit(self._generation, self._session.status())
        QTimer.singleShot(
            OFFSET_SETTLE_MS,
            lambda token=token: self._offset_capture_step(token))

    @Slot(int, bool)
    def set_offset_correction_enabled(self, generation: int,
                                      enabled: bool) -> None:
        if self._session is None:
            self.message.emit("Not connected.")
            return
        if self._offset is not None:
            self.message.emit(
                "Cannot change offset correction during calibration.")
            return
        try:
            self._session.set_offset_correction_enabled(bool(enabled))
        except Exception as exc:                     # noqa: BLE001
            self.message.emit(f"Offset correction not changed: {exc}")
        self.status_changed.emit(self._generation, self._session.status())

    def _offset_capture_step(self, token) -> None:
        """Acquire exactly one calibration burst, then re-arm."""
        state = self._offset
        if (state is None or state.get("token") is not token
                or self._session is None or self._closing):
            return
        session = self._session
        accumulator = state["accumulator"]
        try:
            sample = session.acquire_offset_sample()
        except Exception as exc:                     # noqa: BLE001
            accumulator.add_failure()
            state["successes"] = accumulator.successful_captures
            state["attempted"] = accumulator.attempted_captures
            state["errors"].append(str(exc))
            self.message.emit(
                f"Offset capture {state['attempted']}/{state['attempts']} "
                f"failed: {exc}")
            from core.heliotis import CameraStopError
            if isinstance(exc, CameraStopError) or \
                    session.status().get("state") == "error":
                self._finish_offset_stop_failure(str(exc))
                return
            self.offset_progress.emit(
                state["generation"], state["attempted"], state["attempts"],
                f"Capture failed: {exc}")
            if state["attempted"] >= state["attempts"]:
                self._finish_offset()
            else:
                QTimer.singleShot(
                    0, lambda token=token: self._offset_capture_step(token))
            return
        try:
            accumulator.add_sample(sample.i_frame, sample.q_frame)
        except Exception as exc:                     # noqa: BLE001
            accumulator.add_failure()
            state["errors"].append(str(exc))
            self.message.emit(f"Offset sample rejected: {exc}")
        state["successes"] = accumulator.successful_captures
        state["attempted"] = accumulator.attempted_captures
        self.offset_progress.emit(
            state["generation"], state["attempted"], state["attempts"],
            f"attempt {state['attempted']}/{state['attempts']}, "
            f"{state['successes']} successful")
        if state["attempted"] >= state["attempts"]:
            self._finish_offset()
        else:
            QTimer.singleShot(
                0, lambda token=token: self._offset_capture_step(token))

    def _finish_offset(self) -> None:
        state, self._offset = self._offset, None
        if state is None:
            return
        session = self._session
        map_obj = None
        error = None
        if session is None:
            error = "The camera session was closed during offset acquisition."
        else:
            try:
                accumulator = state["accumulator"]
                sums_i, sums_q, success, attempted = accumulator.totals()
                if success == 0:
                    sums_i = sums_q = None
                map_obj = session.finish_offset_acquisition(
                    sums_i, sums_q, success, attempted)
            except Exception as exc:                 # noqa: BLE001
                error = str(exc)
                self.message.emit(f"Offset acquisition failed: {exc}")
        if map_obj is not None:
            self.message.emit(
                f"Offset map acquired: {map_obj.successful_captures}/"
                f"{map_obj.attempted_captures} captures, map {map_obj.map_id}.")
            self.offset_map_ready.emit(state["generation"], map_obj)
        elif error is None and state["successes"] == 0:
            self.message.emit(
                f"Offset acquisition failed: 0 of {state['attempted']} "
                f"captures succeeded; the previous map is unchanged.")
        resumed = self._maybe_resume_preview()
        if session is not None:
            self.status_changed.emit(self._generation, session.status())
        self._emit_offset_result(
            state["generation"],
            ok=map_obj is not None,
            error=error,
            attempts=state["attempts"],
            attempted=state["attempted"],
            successes=state["successes"],
            map_id=None if map_obj is None else map_obj.map_id,
            partial=state["successes"] < state["attempted"],
            capture_errors=list(state["errors"]),
            preview_resumed=resumed)

    def _finish_offset_stop_failure(self, reason: str) -> None:
        """A burst failed and the camera could not be stopped.

        The session is in ERROR with a pending modulation restore. Restore it
        (best effort) but never install a partial map or resume preview.
        """
        state, self._offset = self._offset, None
        if state is None:
            return
        session = self._session
        error = reason
        if session is not None:
            try:
                accumulator = state["accumulator"]
                sums_i, sums_q, success, attempted = accumulator.totals()
                session.finish_offset_acquisition(
                    sums_i, sums_q, success, attempted)
            except Exception as exc:                 # noqa: BLE001
                error = f"{error}; modulation restore also failed: {exc}"
        self._offset_resume_preview = False
        if session is not None:
            self.status_changed.emit(self._generation, session.status())
        self._emit_offset_result(
            state["generation"], ok=False, error=error,
            attempts=state["attempts"], attempted=state["attempted"],
            successes=state["successes"], partial=True,
            capture_errors=list(state["errors"]), preview_resumed=False)

    def _cancel_offset(self) -> None:
        state, self._offset = self._offset, None
        if state is None:
            return
        self._offset_resume_preview = False
        session = self._session
        error = None
        if session is not None:
            try:
                session.abort_offset_acquisition()
            except Exception as exc:                 # noqa: BLE001
                error = str(exc)
                self.message.emit(
                    f"Offset cancellation cleanup failed: {exc}")
        self.message.emit("Offset acquisition cancelled.")
        if session is not None:
            self.status_changed.emit(self._generation, session.status())
        self._emit_offset_result(
            state["generation"], ok=False, cancelled=True, error=error,
            attempts=state["attempts"], attempted=state["attempted"],
            successes=state["successes"],
            partial=state["successes"] < state["attempted"],
            capture_errors=list(state["errors"]), preview_resumed=False)

    def _maybe_resume_preview(self) -> bool:
        """Resume preview only if it was running before and is still allowed."""
        if not self._offset_resume_preview:
            return False
        self._offset_resume_preview = False
        if self._session is None or self._closing:
            return False
        if self._session.status().get("state") == "error":
            return False
        if self._previewing:
            return False
        self._previewing = True
        self.message.emit("Preview resumed.")
        QTimer.singleShot(0, self._burst)
        return True

    def _emit_offset_result(self, generation: int, *, ok: bool,
                            error: str | None = None,
                            cancelled: bool = False,
                            attempts: int = 0, attempted: int = 0,
                            successes: int = 0, map_id: str | None = None,
                            partial: bool = False,
                            capture_errors=None,
                            preview_resumed: bool = False) -> None:
        self.offset_finished.emit(generation, {
            "ok": bool(ok),
            "cancelled": bool(cancelled),
            "error": error,
            "attempts": int(attempts),
            "attempted": int(attempted),
            "successes": int(successes),
            "map_id": map_id,
            "partial": bool(partial),
            "capture_errors": list(capture_errors or []),
            "preview_resumed": bool(preview_resumed),
        })

    # ------------------------------------------------------------------
    # Internals — all on the worker thread
    # ------------------------------------------------------------------
    def close_session(self, *, silent: bool) -> None:
        session, self._session = self._session, None
        if session is None:
            return
        previous_error = session.last_error
        try:
            session.close()
        except Exception as exc:                     # noqa: BLE001
            if not silent:
                self.message.emit(f"Close failed: {exc}")
            return
        close_error = session.last_error
        if not silent and close_error and close_error != previous_error:
            self.message.emit(f"Close reported: {close_error}")

    def _burst(self) -> None:
        """Acquire exactly one packet, then re-arm through the event loop."""
        if not self._previewing or self._session is None or self._closing:
            return
        if self._offset is not None:
            self._previewing = False
            return
        session = self._session
        try:
            packet = session.acquire_once()
        except Exception as exc:                     # noqa: BLE001
            self.message.emit(f"Acquire failed: {exc}")
            self.status_changed.emit(self._generation, session.status())
            # A failed burst stops the preview rather than spinning on the
            # error — and the page has to be told, or its Start button stays
            # disabled and it claims to still be previewing.
            self._previewing = False
            self._offset_resume_preview = False
            self.preview_stopped.emit(self._generation, str(exc))
            return
        if not self.gui_ready.wait(timeout=0.0):
            # The page has not caught up. Try again shortly instead of
            # emitting another frame into a growing signal queue.
            if self._previewing and not self._closing:
                QTimer.singleShot(2, self._burst)
            return
        self.gui_ready.clear()
        self.packet_ready.emit(self._generation, packet)
        if self._previewing and not self._closing:
            QTimer.singleShot(0, self._burst)
