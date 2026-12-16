"""The Heliotis C4 SDK owner thread.

**Every SDK call runs on this one worker thread** — connect, configure, acquire,
stop and close. The GUI talks to it through signals and slots only; it never
touches a node map or the session directly.

Two properties the design depends on:

* **One finite burst per scheduling turn.** ``_burst`` acquires a single packet
  and then re-arms with ``QTimer.singleShot(0, ...)``. That returns to the
  thread's event loop between bursts, so queued Stop / Apply / Disconnect /
  Close slots run promptly. A blocking ``while`` loop here would starve them and
  make the window feel frozen.

* **A controller generation.** A fresh ``CameraSession`` restarts its
  ``session_revision`` counter, so the packet revision alone cannot tell you
  whether a callback belongs to the *current* connection. The page increments
  its generation on each connect and passes it in; results carry it back.

Most of the timing and data rules live in ``core.heliotis``; this module only
owns the thread and the signal contracts.
"""

from __future__ import annotations

import threading

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot

#: Maximum number of packets queued toward the GUI before the oldest are
#: dropped. The display may be slower than the camera; memory must stay bounded.
PREVIEW_QUEUE_LIMIT = 2

#: Burst retry delay after a transient failure, milliseconds.
BURST_RETRY_MS = 200


class HeliotisWorker(QObject):
    """Owns the camera session on a dedicated thread."""

    #: ``(generation, packet)`` — a decoded ``AcquisitionPacket``.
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

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def shutdown(self) -> None:
        """Stop the thread. Call after the page has requested close."""
        self._previewing = False
        self._thread.quit()
        self._thread.wait(5000)

    @Slot(int, str, str)
    def connect_camera(self, generation: int, mode: str,
                       address: str = "") -> None:
        """Open the camera in ``mode`` (``"hardware"`` or ``"simulated"``).

        ``address`` is the camera identity or IP from the window. It used to be
        dropped on the floor: the worker always called ``connect()`` with the
        default, so editing the field had no effect.
        """
        if self._closing:
            # A close is already in progress; do not open a second session
            # that the close path would not know to release.
            return
        self._generation = int(generation)
        self._mode = mode
        self._closing = False
        self._previewing = False
        self.gui_ready.set()
        self.close_session(silent=True)

        from core.heliotis import (
            CameraSession, IntensityConfig, SimulatedSession,
        )

        if mode == "simulated":
            session = SimulatedSession()
        else:
            session = CameraSession(connect_retries=1)
        config = IntensityConfig(ip_address=address) if address else \
            IntensityConfig()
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
        self.message.emit(f"Connected in {mode} mode.")
        self.status_changed.emit(self._generation, session.status())
        self.connected.emit(self._generation)

    @Slot(object)
    def apply_config(self, config) -> None:
        """Apply a new ``IntensityConfig`` on the owner thread."""
        if self._session is None:
            self.message.emit("Not connected; configuration not applied.")
            return
        try:
            self._session.configure(config)
        except Exception as exc:                     # noqa: BLE001
            self.message.emit(f"Apply failed: {exc}")
            self.status_changed.emit(self._generation, self._session.status())
            return
        self.message.emit(
            f"Applied: {config.ref_frequency_hz} Hz, "
            f"{config.exposure_us} µs exposure.")
        self.status_changed.emit(self._generation, self._session.status())

    @Slot()
    def start_preview(self) -> None:
        if self._session is None:
            self.message.emit("Connect first.")
            return
        if not self._previewing:
            self._previewing = True
            self.message.emit("Preview started.")
            QTimer.singleShot(0, self._burst)

    @Slot()
    def stop_preview(self) -> None:
        if self._previewing:
            self.message.emit("Preview stopped.")
        self._previewing = False

    @Slot(int)
    def disconnect_camera(self, generation: int) -> None:
        self._previewing = False
        self.close_session(silent=False)
        self.status_changed.emit(int(generation), {"state": "disconnected"})
        self.closed.emit(int(generation))

    @Slot(int)
    def close_camera(self, generation: int) -> None:
        self._closing = True
        self._previewing = False
        preview_was = self._previewing
        self.close_session(silent=False)
        self.gui_ready.set()
        self.closed.emit(int(generation))

    # ------------------------------------------------------------------
    # Internals — all on the worker thread
    # ------------------------------------------------------------------
    def close_session(self, *, silent: bool) -> None:
        session, self._session = self._session, None
        if session is None:
            return
        try:
            session.close()
        except Exception as exc:                     # noqa: BLE001
            if not silent:
                self.message.emit(f"Close failed: {exc}")

    def _burst(self) -> None:
        """Acquire exactly one packet, then re-arm through the event loop."""
        if not self._previewing or self._session is None or self._closing:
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
