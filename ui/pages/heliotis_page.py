"""Heliotis C4 intensity preview.

An independent device window (launched through ``devicegui.camera_app``). It is
a thin view over :class:`ui.heliotis_worker.HeliotisWorker`: the page never
touches the session or a node map, only signals and cached status.

First-version scope, per the stage-2 handoff:

* **Hardware / Simulated** is an explicit choice. A failed hardware connection
  reports an error; simulation is a user selection, never a silent fallback.
* Fixed first lab profile: 4 logical frames, 100 periods.
* Live **signed float** intensity image, rendered from the packet's geometry —
  the lab camera gives 502 x 542 after the five-row crop, the simulator 54 x 80.
* Display contrast is a matplotlib ``vmin``/``vmax`` only; the packet data is
  never modified. Negative differences are meaningful and kept.
"""

from __future__ import annotations

from collections import deque

from PySide6.QtCore import Signal, Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.heliotis import CameraError, IntensityConfig
from core.heliotis.models import (
    DEFAULT_DEVICE_NAME,
    DEFAULT_EXPOSURE_US,
    DEFAULT_REF_FREQUENCY,
    N_FRAMES,
    N_PERIODS,
)
from core.heliotis.session import CTI_ENV_VAR
from ui.heliotis_worker import PREVIEW_QUEUE_LIMIT, HeliotisWorker

#: Bounded log/status history.
LOG_LIMIT = 200


class HeliotisPage(QWidget):
    """Heliotis C4 intensity preview window."""

    #: Requests forwarded to the worker thread. A ``@Slot`` on the worker is
    #: not emittable from the GUI; these signals are the cross-thread bridge.
    _connect_requested = Signal(int, str, str)
    _disconnect_requested = Signal(int)
    _start_requested = Signal()
    _stop_requested = Signal()
    _apply_requested = Signal(object)
    _close_requested = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self._generation = 0
        self._connected = False
        self._previewing = False
        self._closing = False
        self._applied: IntensityConfig | None = None
        self._packets: deque = deque(maxlen=PREVIEW_QUEUE_LIMIT)
        self._logs: deque[str] = deque(maxlen=LOG_LIMIT)

        self._worker = HeliotisWorker()
        self._worker.packet_ready.connect(self._on_packet)
        self._worker.status_changed.connect(self._on_status)
        self._worker.message.connect(self._append_log)
        self._worker.connected.connect(self._on_connected)
        self._worker.connect_failed.connect(self._on_connect_failed)
        self._worker.preview_stopped.connect(self._on_preview_stopped)
        self._worker.closed.connect(self._on_closed)

        # Route GUI requests onto the worker's thread through queued signals.
        self._connect_requested.connect(self._worker.connect_camera)
        self._disconnect_requested.connect(self._worker.disconnect_camera)
        self._start_requested.connect(self._worker.start_preview)
        self._stop_requested.connect(self._worker.stop_preview)
        self._apply_requested.connect(self._worker.apply_config)
        self._close_requested.connect(self._worker.close_camera)

        self._build()
        self._update_controls()
        self._show_producer_state()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(10)

        title = QLabel("Heliotis C4 — intensity")
        title.setStyleSheet("font-size: 18px; font-weight: 700;")
        outer.addWidget(title)

        subtitle = QLabel(
            "RawIQ intensity mode. The image is the signed difference of "
            "frames 1 and -2 in the first channel block, in arbitrary units. "
            "Display contrast does not change the data.")
        subtitle.setWordWrap(True)
        subtitle.setObjectName("pageSubtitle")
        outer.addWidget(subtitle)

        # ---- connection row ------------------------------------------
        connection = QFrame()
        connection.setObjectName("formBox")
        form = QFormLayout(connection)
        form.setContentsMargins(12, 10, 12, 10)

        self.mode_box = QComboBox()
        self.mode_box.addItem("Simulated (no SDK)", "simulated")
        self.mode_box.addItem("Hardware (Harvesters)", "hardware")
        form.addRow("Mode", self.mode_box)

        self.ip_edit = QLineEdit(DEFAULT_DEVICE_NAME)
        self.ip_edit.setToolTip(
            "Camera identity or IP. The backend matches the exact address, not "
            "a prefix.")
        form.addRow("Camera identity", self.ip_edit)

        self.producer_label = QLabel("—")
        self.producer_label.setWordWrap(True)
        form.addRow("GenTL producer", self.producer_label)

        row = QHBoxLayout()
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setObjectName("primary")
        self.disconnect_btn = QPushButton("Disconnect")
        self.start_btn = QPushButton("Start preview")
        self.stop_btn = QPushButton("Stop")
        for button in (self.connect_btn, self.disconnect_btn,
                       self.start_btn, self.stop_btn):
            row.addWidget(button)
        row.addStretch(1)
        form.addRow("", row)
        outer.addWidget(connection)

        # ---- settings ------------------------------------------------
        settings = QFrame()
        settings.setObjectName("formBox")
        settings_form = QFormLayout(settings)
        settings_form.setContentsMargins(12, 10, 12, 10)

        self.freq_spin = QSpinBox()
        self.freq_spin.setRange(305, 135000)
        self.freq_spin.setValue(DEFAULT_REF_FREQUENCY)
        self.freq_spin.setSuffix(" Hz")
        settings_form.addRow("Reference frequency", self.freq_spin)

        self.exposure_spin = QSpinBox()
        self.exposure_spin.setRange(1, 327866)
        self.exposure_spin.setValue(DEFAULT_EXPOSURE_US)
        self.exposure_spin.setSuffix(" µs")
        settings_form.addRow("Exposure", self.exposure_spin)

        self.frame_note = QLabel(
            f"{N_FRAMES} frames × {N_PERIODS} periods (fixed lab profile)")
        self.frame_note.setObjectName("pageSubtitle")
        settings_form.addRow("", self.frame_note)

        row = QHBoxLayout()
        self.apply_btn = QPushButton("Apply")
        row.addWidget(self.apply_btn)
        self.pending_label = QLabel("No uncommitted changes")
        self.pending_label.setObjectName("pageSubtitle")
        row.addWidget(self.pending_label)
        row.addStretch(1)
        settings_form.addRow("", row)
        outer.addWidget(settings)

        # ---- status --------------------------------------------------
        self.status_label = QLabel("Disconnected")
        self.status_label.setWordWrap(True)
        outer.addWidget(self.status_label)

        # ---- image ---------------------------------------------------
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure
        self.figure = Figure(figsize=(6.0, 4.0), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setMinimumHeight(320)
        outer.addWidget(self.canvas, stretch=1)
        self._render_empty("Not connected")

        # ---- log -----------------------------------------------------
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumHeight(120)
        self.log_view.setPlaceholderText("Status messages…")
        outer.addWidget(self.log_view)

        # ---- wiring --------------------------------------------------
        self.connect_btn.clicked.connect(self._do_connect)
        self.disconnect_btn.clicked.connect(self._do_disconnect)
        self.start_btn.clicked.connect(self._do_start)
        self.stop_btn.clicked.connect(self._do_stop)
        self.apply_btn.clicked.connect(self._do_apply)
        self.freq_spin.valueChanged.connect(self._refresh_pending)
        self.exposure_spin.valueChanged.connect(self._refresh_pending)
        self.mode_box.currentIndexChanged.connect(self._refresh_pending)

    # ------------------------------------------------------------------
    # Display helpers
    # ------------------------------------------------------------------
    def _render_empty(self, message: str) -> None:
        self.figure.clear()
        ax = self.figure.add_subplot(111)
        ax.text(0.5, 0.5, message, ha="center", va="center",
                transform=ax.transAxes, color="#5b6470")
        ax.set_xticks([])
        ax.set_yticks([])
        self.canvas.draw_idle()

    def _render_packet(self, packet) -> None:
        self.figure.clear()
        ax = self.figure.add_subplot(111)
        image = packet.image
        # Contrast only — the packet array is never modified.
        vmin = float(image.min())
        vmax = float(image.max())
        if vmin == vmax:
            vmax = vmin + 1.0
        ax.imshow(image, cmap="viridis", vmin=vmin, vmax=vmax,
                  aspect="auto", origin="upper")
        ax.set_title(
            f"{packet.mode}  burst {packet.burst_id}  "
            f"{packet.shape[0]}×{packet.shape[1]}  a.u.")
        ax.set_xlabel("column")
        ax.set_ylabel("row")
        self.canvas.draw_idle()

    def _append_log(self, text: str) -> None:
        self._logs.append(text)
        self.log_view.setPlainText("\n".join(self._logs))
        self.log_view.verticalScrollBar().setValue(
            self.log_view.verticalScrollBar().maximum())

    def _show_producer_state(self) -> None:
        import os
        path = os.environ.get(CTI_ENV_VAR)
        if path:
            self.producer_label.setText(f"{CTI_ENV_VAR} = {path}")
        else:
            self.producer_label.setText(
                f"{CTI_ENV_VAR} is not set — hardware mode cannot open a "
                f"producer. Simulated mode works without it.")

    def _current_config(self) -> IntensityConfig:
        return IntensityConfig(
            ref_frequency_hz=int(self.freq_spin.value()),
            exposure_us=int(self.exposure_spin.value()),
            n_frames=N_FRAMES,
            n_periods=N_PERIODS,
        )

    def _refresh_pending(self) -> None:
        if self._applied is None:
            return
        config = self._current_config()
        if (config.ref_frequency_hz == self._applied.ref_frequency_hz
                and config.exposure_us == self._applied.exposure_us):
            self.pending_label.setText("No uncommitted changes")
        else:
            self.pending_label.setText(
                f"Uncommitted: {config.ref_frequency_hz} Hz, "
                f"{config.exposure_us} µs — press Apply")

    def _update_controls(self) -> None:
        connected = self._connected
        self.connect_btn.setEnabled(not connected)
        self.disconnect_btn.setEnabled(connected)
        self.start_btn.setEnabled(connected and not self._previewing)
        self.stop_btn.setEnabled(connected and self._previewing)
        self.apply_btn.setEnabled(connected)
        self.mode_box.setEnabled(not connected)
        # 未连接时总是可编辑 —— 之前只在 hardware 模式下启用，切到
        # Hardware 之前根本改不了地址；而且 worker 也没接收过这个值。
        self.ip_edit.setEnabled(not connected)
        self.freq_spin.setEnabled(connected)
        self.exposure_spin.setEnabled(connected)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _do_connect(self) -> None:
        mode = self.mode_box.currentData()
        self._generation += 1
        self._packets.clear()
        self._applied = None
        self.status_label.setText(
            "Connecting (hardware)…" if mode == "hardware"
            else "Connecting (simulated)…")
        self._connect_requested.emit(self._generation, mode,
                                     self.ip_edit.text().strip())

    def _do_disconnect(self) -> None:
        self._previewing = False
        self._disconnect_requested.emit(self._generation)

    def _do_start(self) -> None:
        if not self._connected:
            return
        self._previewing = True
        self._start_requested.emit()
        self._update_controls()

    def _do_stop(self) -> None:
        self._previewing = False
        self._stop_requested.emit()
        self._update_controls()

    def _do_apply(self) -> None:
        if not self._connected:
            return
        try:
            config = self._current_config()
        except CameraError as exc:
            self._append_log(f"Invalid configuration: {exc}")
            return
        self._apply_requested.emit(config)

    # ------------------------------------------------------------------
    # Worker callbacks (GUI thread)
    # ------------------------------------------------------------------
    def _on_connected(self, generation: int) -> None:
        if generation != self._generation:
            return
        self._connected = True
        # _applied 不在这里设：后端可能拒绝或重置了配置（重连回到默认
        # 14000 µs）。它由 _on_status 里的 status["config"] 更新。
        self._update_controls()
        self.status_label.setText("Connected — press Start preview.")

    def _on_connect_failed(self, generation: int) -> None:
        if generation != self._generation:
            return
        self._connected = False
        self._update_controls()
        self.status_label.setText("Connection failed — see the log.")

    def _on_status(self, generation: int, status: dict) -> None:
        if generation != self._generation:
            return
        # The applied configuration comes from the backend snapshot, not from
        # the spin boxes: what matters is what the hardware accepted.
        config = status.get("config")
        if config:
            self._applied = IntensityConfig(
                ref_frequency_hz=config["ref_frequency_hz"],
                exposure_us=config["exposure_us"],
                n_periods=config["n_periods"],
                n_frames=config["n_frames"],
            )
            self._refresh_pending()

        state = status.get("state", "")
        if state == "error" and status.get("error"):
            self.status_label.setText(f"Error: {status['error']}")
        elif state == "disconnected":
            self._connected = False
            self._update_controls()
            self.status_label.setText("Disconnected")
        elif state == "idle":
            self.status_label.setText(
                "Connected, idle"
                + (" — previewing" if self._previewing else ""))

    def _on_packet(self, generation: int, packet) -> None:
        if generation != self._generation:
            self._worker.gui_ready.set()   # 别让旧连接的包卡住背压
            return           # stale connection
        self._packets.append(packet)
        self._render_packet(packet)
        rng = f"{packet.image.min():.1f} … {packet.image.max():.1f}"
        self.status_label.setText(
            f"Burst {packet.burst_id}  {packet.shape[0]}×{packet.shape[1]}  "
            f"float64  [{rng}] a.u.")
        # 告诉 worker 可以发下一帧了。
        self._release_backpressure()

    def _release_backpressure(self) -> None:
        if self._worker is not None:
            self._worker.gui_ready.set()

    def _on_preview_stopped(self, generation: int, reason: str) -> None:
        if generation != self._generation:
            return
        self._previewing = False
        self._update_controls()
        self.status_label.setText(f"Preview stopped: {reason}")
        self._append_log(f"Preview stopped: {reason}")

    def _on_closed(self, generation: int) -> None:
        if generation != self._generation and not self._closing:
            return
        if self._closing:
            self._shutdown_worker()
            self.close()
            return
        self._connected = False
        self._previewing = False
        self._update_controls()
        self._render_empty("Disconnected")

    # ------------------------------------------------------------------
    # Teardown
    # ------------------------------------------------------------------
    def _shutdown_worker(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.shutdown()

    def cleanup(self) -> None:
        """Called by the launcher on window close."""
        self._shutdown_worker()

    def closeEvent(self, event) -> None:            # noqa: N802
        if self._worker is not None and not self._closing:
            # Ask the owner thread to stop and close, then wait for its
            # acknowledgement instead of quitting under a running fetch.
            self._closing = True
            self._close_requested.emit(self._generation)
            event.ignore()
            # 采集的 fetch 超时是 3 秒，连接可能更久（5 秒以上）。
            # 4 秒兜底会把正在 connect 的线程直接停掉，session.close()
            # 没执行，相机句柄就漏了。这里给足时间；真超时只记日志。
            QTimer.singleShot(30000, self._force_close)
            return
        self._shutdown_worker()
        super().closeEvent(event)

    def _force_close(self) -> None:
        """Last resort after a long connect/fetch has still not finished.

        Prefer waiting over quitting: a forced quit skips session.close() and
        leaks the camera handle. Only used if the worker ignores the close for
        30 seconds.
        """
        if self._worker is not None:
            self._append_log(
                "Close timed out waiting for the camera worker; "
                "forcing teardown.")
            self._shutdown_worker()
        self.close()
