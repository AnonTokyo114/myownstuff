"""Heliotis C4 intensity preview.

An independent device window (launched through ``devicegui.camera_app``). It is
a thin view over :class:`ui.heliotis_worker.HeliotisWorker`: the page never
touches the session or a node map, only signals and cached status.

Stage-2 scope plus the display controls:

* **Hardware / Simulated** is an explicit choice. A failed hardware connection
  reports an error; simulation is a user selection, never a silent fallback.
* Fixed first lab profile: 4 logical frames, 100 periods.
* Live **signed float** intensity image, rendered from the packet's geometry —
  the lab camera gives 502 x 542 after the five-row crop, the simulator 54 x 80.
* Display controls (all display-only; the packet array is never modified):
  colour map, colour bar with numeric scale, automatic or manual/locked range,
  a contrast multiplier alongside frequency/exposure, ROI statistics, and a
  pop-out image window. Negative differences are meaningful and kept.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path

import numpy as np

from PySide6.QtCore import Signal, Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QScrollArea,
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

#: (label, matplotlib colour map name). The lab's legacy widget had a fixed set;
#: these are the matplotlib equivalents that look reasonable for signed data.
COLORMAPS = (
    ("Viridis", "viridis"),
    ("Gray", "gray"),
    ("Magma", "magma"),
    ("Inferno", "inferno"),
    ("Plasma", "plasma"),
    ("Turbo", "turbo"),
    ("Hot", "hot"),
    ("Coolwarm", "coolwarm"),
)


def display_range(image, *, manual_min=None, manual_max=None,
                  contrast: float = 1.0) -> tuple[float, float]:
    """Colour-scale limits for an image.

    ``manual_min``/``manual_max`` given → locked range; otherwise the frame's
    own min/max. ``contrast`` narrows the span around its centre (>1 = more
    contrast). Pure function: the image is not modified and the caller passes
    the result straight to ``imshow(vmin=..., vmax=...)``.
    """
    if manual_min is not None and manual_max is not None:
        lo, hi = float(manual_min), float(manual_max)
    else:
        lo, hi = float(np.min(image)), float(np.max(image))
    if not (np.isfinite(lo) and np.isfinite(hi)) or hi <= lo:
        hi = lo + 1.0
    contrast_value = float(contrast)
    if not np.isfinite(contrast_value) or contrast_value <= 0:
        contrast_value = 1.0
    centre = (lo + hi) / 2.0
    half = (hi - lo) / 2.0 / contrast_value
    return centre - half, centre + half


def roi_bounds(payload_shape, x0: float, y0: float, x1: float, y1: float):
    """Clamp a drag rectangle to pixel indices ``(r0, r1, c0, c1)`` inclusive.

    The returned tuple is ordered and clipped to the image; ``None`` when the
    selection is a click rather than a drag. Coordinates are matplotlib data
    coordinates: x = column, y = row.
    """
    rows, cols = payload_shape
    if rows <= 0 or cols <= 0:
        return None
    c0 = int(round(min(x0, x1)))
    c1 = int(round(max(x0, x1)))
    r0 = int(round(min(y0, y1)))
    r1 = int(round(max(y0, y1)))
    r0 = max(0, min(rows - 1, r0))
    r1 = max(0, min(rows - 1, r1))
    c0 = max(0, min(cols - 1, c0))
    c1 = max(0, min(cols - 1, c1))
    if r1 <= r0 or c1 <= c0:
        return None
    return r0, r1, c0, c1


def roi_stats(image, roi) -> dict | None:
    """Mean/std/min/max of the ROI, computed from the packet data."""
    if roi is None:
        return None
    r0, r1, c0, c1 = roi
    block = np.asarray(image, dtype=np.float64)[r0:r1 + 1, c0:c1 + 1]
    if block.size == 0:
        return None
    return {
        "rows": (r0, r1),
        "cols": (c0, c1),
        "mean": float(block.mean()),
        "std": float(block.std()),
        "min": float(block.min()),
        "max": float(block.max()),
        "pixels": int(block.size),
    }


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
        self._connecting = False
        self._previewing = False
        self._closing = False
        self._applied: IntensityConfig | None = None
        self._packets: deque = deque(maxlen=PREVIEW_QUEUE_LIMIT)
        self._logs: deque[str] = deque(maxlen=LOG_LIMIT)
        self._last_packet = None
        self._main_ax = None
        self._roi = None                 # (r0, r1, c0, c1) inclusive
        self._drag_start = None
        self._popout = None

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
            "Display settings (contrast, range, colour map) do not change the "
            "data.")
        subtitle.setWordWrap(True)
        subtitle.setObjectName("pageSubtitle")
        outer.addWidget(subtitle)

        # Controls on the left inside a scroll area, image on the right. A
        # single column made the window over 1000 px tall and pushed the
        # image/log off a normal screen.
        content = QHBoxLayout()
        content.setSpacing(14)

        self._controls_scroll = QScrollArea()
        self._controls_scroll.setWidgetResizable(True)
        # As-needed: content should fit, but never hide a control silently.
        self._controls_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._controls_scroll.setMinimumWidth(430)
        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(0, 0, 8, 0)
        controls_layout.setSpacing(10)
        self._controls_scroll.setWidget(controls)
        content.addWidget(self._controls_scroll, 0)

        # ---- connection row ------------------------------------------
        connection = QFrame()
        connection.setObjectName("formBox")
        form = QFormLayout(connection)
        form.setContentsMargins(12, 10, 12, 10)

        self.mode_box = QComboBox()
        self.mode_box.addItem("Simulated (no SDK)", "simulated")
        self.mode_box.addItem("Hardware (Harvesters)", "hardware")
        self.mode_box.setMaximumWidth(230)
        form.addRow("Mode", self.mode_box)

        self.ip_edit = QLineEdit(DEFAULT_DEVICE_NAME)
        self.ip_edit.setToolTip(
            "Camera identity or IP. The backend matches the exact address, not "
            "a prefix.")
        form.addRow("Camera", self.ip_edit)

        # Read-only line edit rather than a word-wrapped label: a long
        # unbreakable path (C:\Program Files\...) gave the label a large
        # minimum width and pushed the scroll column wider than the window.
        self.producer_label = QLineEdit("—")
        self.producer_label.setReadOnly(True)
        self.producer_label.setToolTip(
            "Path of the GenTL producer (DIAPHUS_GENTL64_FILE)")
        form.addRow("Producer", self.producer_label)

        row = QHBoxLayout()
        self.connect_btn = QPushButton("Connect")
        self.connect_btn.setObjectName("primary")
        self.disconnect_btn = QPushButton("Disconnect")
        for button in (self.connect_btn, self.disconnect_btn):
            row.addWidget(button)
        row.addStretch(1)
        form.addRow("", row)

        row = QHBoxLayout()
        self.start_btn = QPushButton("Start preview")
        self.stop_btn = QPushButton("Stop")
        for button in (self.start_btn, self.stop_btn):
            row.addWidget(button)
        row.addStretch(1)
        form.addRow("", row)
        controls_layout.addWidget(connection)

        # ---- settings ------------------------------------------------
        settings = QFrame()
        settings.setObjectName("formBox")
        settings_form = QFormLayout(settings)
        settings_form.setContentsMargins(12, 10, 12, 10)

        self.freq_spin = QSpinBox()
        self.freq_spin.setRange(305, 135000)
        self.freq_spin.setValue(DEFAULT_REF_FREQUENCY)
        self.freq_spin.setSuffix(" Hz")
        self.freq_spin.setToolTip("Reference frequency of the lock-in")
        settings_form.addRow("Frequency", self.freq_spin)

        self.exposure_spin = QSpinBox()
        self.exposure_spin.setRange(1, 327866)
        self.exposure_spin.setValue(DEFAULT_EXPOSURE_US)
        self.exposure_spin.setSuffix(" µs")
        settings_form.addRow("Exposure", self.exposure_spin)

        # Contrast sits with the acquisition settings, as in the legacy
        # widget's slider panel, but it is display-only: it narrows/widens
        # the colour scale around the base range's centre and takes effect
        # immediately, without Apply.
        self.contrast_spin = QDoubleSpinBox()
        self.contrast_spin.setRange(0.1, 100.0)
        self.contrast_spin.setDecimals(2)
        self.contrast_spin.setSingleStep(0.1)
        self.contrast_spin.setValue(1.0)
        self.contrast_spin.setSuffix(" ×")
        self.contrast_spin.setToolTip(
            "Display contrast: narrows (or widens) the colour range around "
            "its centre. 1× is the plain auto or locked range. Does not "
            "touch the data or the camera.")
        settings_form.addRow("Contrast", self.contrast_spin)

        self.frame_note = QLabel(
            f"{N_FRAMES} frames × {N_PERIODS} periods (fixed lab profile)")
        self.frame_note.setObjectName("pageSubtitle")
        self.frame_note.setWordWrap(True)
        self.frame_note.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        settings_form.addRow("", self.frame_note)

        row = QHBoxLayout()
        self.apply_btn = QPushButton("Apply")
        row.addWidget(self.apply_btn)
        row.addStretch(1)
        settings_form.addRow("", row)

        # Own row, no Ignored policy: in the Apply row the label collapsed to
        # zero width (0 x 120) and the "uncommitted" warning was invisible.
        self.pending_label = QLabel("No uncommitted changes")
        self.pending_label.setObjectName("pageSubtitle")
        self.pending_label.setWordWrap(True)
        settings_form.addRow("", self.pending_label)
        controls_layout.addWidget(settings)

        # ---- display -------------------------------------------------
        display = QFrame()
        display.setObjectName("formBox")
        display_form = QFormLayout(display)
        display_form.setContentsMargins(12, 10, 12, 10)

        self.cmap_box = QComboBox()
        for label, key in COLORMAPS:
            self.cmap_box.addItem(label, key)
        display_form.addRow("Colour map", self.cmap_box)

        self.range_mode_box = QComboBox()
        self.range_mode_box.addItem("Auto (each frame)", "auto")
        self.range_mode_box.addItem("Manual (locked)", "manual")
        display_form.addRow("Range", self.range_mode_box)

        self.display_min_spin = QDoubleSpinBox()
        self.display_max_spin = QDoubleSpinBox()
        for spin in (self.display_min_spin, self.display_max_spin):
            spin.setRange(-1e6, 1e6)
            spin.setDecimals(4)
            spin.setSuffix(" a.u.")
            spin.setMaximumWidth(180)
            spin.setEnabled(False)
        self.display_min_spin.setValue(-10.0)
        self.display_max_spin.setValue(10.0)
        display_form.addRow("Min", self.display_min_spin)
        display_form.addRow("Max", self.display_max_spin)

        row = QHBoxLayout()
        self.lock_range_btn = QPushButton("Lock range")
        self.lock_range_btn.setToolTip(
            "Lock the display range to the current frame's min/max")
        self.clear_roi_btn = QPushButton("Clear ROI")
        for button in (self.lock_range_btn, self.clear_roi_btn):
            row.addWidget(button)
        row.addStretch(1)
        display_form.addRow("", row)

        row = QHBoxLayout()
        self.popout_btn = QPushButton("Pop out")
        self.save_png_btn = QPushButton("Save image…")
        for button in (self.popout_btn, self.save_png_btn):
            row.addWidget(button)
        row.addStretch(1)
        display_form.addRow("", row)

        row = QHBoxLayout()
        self.save_npy_btn = QPushButton("Save data…")
        row.addWidget(self.save_npy_btn)
        row.addStretch(1)
        display_form.addRow("", row)

        self.roi_label = QLabel("ROI: drag on the image; none selected")
        self.roi_label.setObjectName("pageSubtitle")
        self.roi_label.setWordWrap(True)
        self.roi_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        display_form.addRow("", self.roi_label)
        controls_layout.addWidget(display)

        controls_layout.addStretch(1)

        # ---- right column: status, image, log ------------------------
        right = QVBoxLayout()
        right.setSpacing(8)
        self.status_label = QLabel("Disconnected")
        self.status_label.setWordWrap(True)
        right.addWidget(self.status_label)

        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure
        self.figure = Figure(figsize=(6.0, 4.0), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setMinimumHeight(300)
        right.addWidget(self.canvas, stretch=1)
        self._render_empty("Not connected")

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumHeight(120)
        self.log_view.setPlaceholderText("Status messages…")
        right.addWidget(self.log_view)
        content.addLayout(right, 1)

        outer.addLayout(content, stretch=1)

        # ---- wiring --------------------------------------------------
        self.connect_btn.clicked.connect(self._do_connect)
        self.disconnect_btn.clicked.connect(self._do_disconnect)
        self.start_btn.clicked.connect(self._do_start)
        self.stop_btn.clicked.connect(self._do_stop)
        self.apply_btn.clicked.connect(self._do_apply)
        self.freq_spin.valueChanged.connect(self._refresh_pending)
        self.exposure_spin.valueChanged.connect(self._refresh_pending)
        self.mode_box.currentIndexChanged.connect(self._refresh_pending)
        self.cmap_box.currentIndexChanged.connect(self._on_display_changed)
        self.range_mode_box.currentIndexChanged.connect(
            self._on_range_mode_changed)
        self.display_min_spin.valueChanged.connect(self._on_display_changed)
        self.display_max_spin.valueChanged.connect(self._on_display_changed)
        self.contrast_spin.valueChanged.connect(self._on_display_changed)
        self.lock_range_btn.clicked.connect(self._do_lock_range)
        self.clear_roi_btn.clicked.connect(self._do_clear_roi)
        self.popout_btn.clicked.connect(self._do_popout)
        self.save_png_btn.clicked.connect(self._do_save_png)
        self.save_npy_btn.clicked.connect(self._do_save_npy)
        self.canvas.mpl_connect("button_press_event", self._on_plot_press)
        self.canvas.mpl_connect("button_release_event", self._on_plot_release)

    # ------------------------------------------------------------------
    # Display state
    # ------------------------------------------------------------------
    def _current_cmap(self) -> str:
        return self.cmap_box.currentData() or "viridis"

    def _effective_range(self, image) -> tuple[float, float]:
        if self.range_mode_box.currentData() == "manual":
            return display_range(
                image,
                manual_min=self.display_min_spin.value(),
                manual_max=self.display_max_spin.value(),
                contrast=self.contrast_spin.value())
        return display_range(image, contrast=self.contrast_spin.value())

    def _draw_intensity(self, figure, packet, *, cmap, vmin, vmax, roi=None):
        """Draw the image, its colour bar and the ROI rectangle into a figure."""
        from matplotlib.patches import Rectangle

        figure.clear()
        ax = figure.add_subplot(111)
        # aspect="equal": a pixel is square. With "auto" a 502x542 image
        # was stretched to fill the canvas, turning circles into ellipses.
        image = ax.imshow(packet.image, cmap=cmap, vmin=vmin, vmax=vmax,
                          aspect="equal", origin="upper",
                          interpolation="nearest")
        bar = figure.colorbar(image, ax=ax)
        bar.set_label("counts (a.u.)")
        ax.set_title(
            f"{packet.mode}  burst {packet.burst_id}  "
            f"{packet.shape[0]}×{packet.shape[1]}  a.u.")
        ax.set_xlabel("column")
        ax.set_ylabel("row")
        if roi is not None:
            r0, r1, c0, c1 = roi
            ax.add_patch(Rectangle(
                (c0 - 0.5, r0 - 0.5), c1 - c0 + 1, r1 - r0 + 1,
                fill=False, edgecolor="white", linewidth=1.4))
        return ax

    def _clear_frame(self, message: str) -> None:
        """Drop the cached frame so display changes cannot resurrect it.

        Disconnect used to clear only the canvas and keep _last_packet; a later
        colour-map or range change then redrew the old frame.
        """
        self._last_packet = None
        self._roi = None
        self._update_roi_label()
        self._render_empty(message)
        if self._popout is not None:
            self._popout.show_empty(message)

    def _render_empty(self, message: str) -> None:
        self.figure.clear()
        ax = self.figure.add_subplot(111)
        ax.text(0.5, 0.5, message, ha="center", va="center",
                transform=ax.transAxes, color="#5b6470")
        ax.set_xticks([])
        ax.set_yticks([])
        self._main_ax = None
        self.canvas.draw_idle()

    def _render_packet(self, packet) -> None:
        self._last_packet = packet
        cmap = self._current_cmap()
        vmin, vmax = self._effective_range(packet.image)
        self._main_ax = self._draw_intensity(
            self.figure, packet, cmap=cmap, vmin=vmin, vmax=vmax,
            roi=self._roi)
        self.canvas.draw_idle()
        self._update_roi_label()
        if self._popout is not None:
            self._popout.render(packet, cmap, vmin, vmax, self._roi)

    def _refresh_display(self) -> None:
        """Re-render the last packet after a display-setting change."""
        packet = self._last_packet
        if packet is None:
            return
        self._render_packet(packet)

    def _on_display_changed(self, *_args) -> None:
        self._refresh_display()

    def _on_range_mode_changed(self, *_args) -> None:
        manual = self.range_mode_box.currentData() == "manual"
        self.display_min_spin.setEnabled(manual)
        self.display_max_spin.setEnabled(manual)
        if manual and self._last_packet is not None:
            image = self._last_packet.image
            self.display_min_spin.blockSignals(True)
            self.display_max_spin.blockSignals(True)
            try:
                self.display_min_spin.setValue(float(np.min(image)))
                self.display_max_spin.setValue(float(np.max(image)))
            finally:
                self.display_min_spin.blockSignals(False)
                self.display_max_spin.blockSignals(False)
        self._refresh_display()

    def _do_lock_range(self) -> None:
        if self._last_packet is None:
            self._append_log("No frame yet to lock the display range to.")
            return
        image = self._last_packet.image
        self.range_mode_box.blockSignals(True)
        try:
            self.range_mode_box.setCurrentIndex(
                self.range_mode_box.findData("manual"))
        finally:
            self.range_mode_box.blockSignals(False)
        self.display_min_spin.setEnabled(True)
        self.display_max_spin.setEnabled(True)
        self.display_min_spin.setValue(float(np.min(image)))
        self.display_max_spin.setValue(float(np.max(image)))
        self._refresh_display()
        self._append_log(
            f"Display range locked to {float(np.min(image)):.4g}…"
            f"{float(np.max(image)):.4g} a.u.")

    def _do_clear_roi(self) -> None:
        self._roi = None
        self._update_roi_label()
        self._refresh_display()

    def _update_roi_label(self) -> None:
        stats = roi_stats(self._last_packet.image, self._roi) \
            if self._last_packet is not None else None
        if stats is None:
            if self._roi is None:
                self.roi_label.setText(
                    "ROI: drag on the image; none selected")
            else:
                self.roi_label.setText("ROI: outside the image")
            return
        self.roi_label.setText(
            f"ROI rows {stats['rows'][0]}–{stats['rows'][1]} · cols "
            f"{stats['cols'][0]}–{stats['cols'][1]} · {stats['pixels']} px · "
            f"mean {stats['mean']:.4g} · std {stats['std']:.4g} · "
            f"min {stats['min']:.4g} · max {stats['max']:.4g} a.u.")

    # ------------------------------------------------------------------
    # ROI mouse handling
    # ------------------------------------------------------------------
    def _on_plot_press(self, event) -> None:
        if getattr(event, "inaxes", None) is None or event.button != 1:
            return
        if event.inaxes is not self._main_ax or event.xdata is None:
            return
        self._drag_start = (float(event.xdata), float(event.ydata))

    def _on_plot_release(self, event) -> None:
        start = self._drag_start
        self._drag_start = None
        if start is None or self._last_packet is None:
            return
        if getattr(event, "xdata", None) is None:
            return
        if event.inaxes is not self._main_ax:
            return
        roi = roi_bounds(self._last_packet.shape, start[0], start[1],
                         float(event.xdata), float(event.ydata))
        if roi is None:
            return
        self._roi = roi
        self._update_roi_label()
        self._refresh_display()

    # ------------------------------------------------------------------
    # Popout / export
    # ------------------------------------------------------------------
    def _do_popout(self) -> None:
        if self._popout is None:
            self._popout = _IntensityPopout(self)
        self._popout.show()
        self._popout.raise_()
        self._popout.activateWindow()
        self._refresh_display()

    def _do_save_png(self) -> None:
        if self._last_packet is None:
            self._append_log("No frame to save.")
            return
        path, _filter = QFileDialog.getSaveFileName(
            self, "Save image", "heliotis-intensity.png",
            "PNG image (*.png);;All files (*)")
        if not path:
            return
        try:
            self.figure.savefig(path, dpi=150)
        except Exception as exc:                     # noqa: BLE001
            self._append_log(f"Save image failed: {exc}")
            return
        self._append_log(f"Saved image to {path}")

    def _do_save_npy(self) -> None:
        if self._last_packet is None:
            self._append_log("No frame to save.")
            return
        path, _filter = QFileDialog.getSaveFileName(
            self, "Save data", "heliotis-intensity.npy",
            "NumPy array (*.npy);;All files (*)")
        if not path:
            return
        try:
            np.save(path, self._last_packet.image)
        except Exception as exc:                     # noqa: BLE001
            self._append_log(f"Save data failed: {exc}")
            return
        self._append_log(f"Saved signed float64 image to {path}")

    # ------------------------------------------------------------------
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
            self.producer_label.setToolTip(path)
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
        if self._closing:
            # Once closing, no new connect/configure may start: a second
            # session would have no close() when the old close callback ends
            # the worker.
            for widget in (self.connect_btn, self.disconnect_btn,
                           self.start_btn, self.stop_btn, self.apply_btn,
                           self.mode_box, self.ip_edit, self.freq_spin,
                           self.exposure_spin):
                widget.setEnabled(False)
            return

        connected = self._connected
        # 连接尚未有结果时也不能再发起一次 Connect。
        self.connect_btn.setEnabled(not connected and not self._connecting)
        self.disconnect_btn.setEnabled(connected)
        self.start_btn.setEnabled(connected and not self._previewing)
        self.stop_btn.setEnabled(connected and self._previewing)
        self.apply_btn.setEnabled(connected)
        # Mode 和 Camera 决定这次连接用的配置；连接结果回来之前不能改，
        # 否则界面显示的和 worker 实际连上的会不一致。
        self.mode_box.setEnabled(not connected and not self._connecting)
        # 未连接时总是可编辑 —— 之前只在 hardware 模式下启用，切到
        # Hardware 之前根本改不了地址；而且 worker 也没接收过这个值。
        self.ip_edit.setEnabled(not connected and not self._connecting)
        self.freq_spin.setEnabled(connected)
        self.exposure_spin.setEnabled(connected)
        # Display controls work with or without a connection.

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _do_connect(self) -> None:
        if self._closing or self._connecting:
            return
        mode = self.mode_box.currentData()
        self._generation += 1
        self._connecting = True
        self._update_controls()          # 立即锁 Mode / Camera / Connect
        self._packets.clear()
        self._applied = None
        self._clear_frame("Connecting…")
        self.status_label.setText(
            "Connecting (hardware)…" if mode == "hardware"
            else "Connecting (simulated)…")
        self._connect_requested.emit(self._generation, mode,
                                     self.ip_edit.text().strip())

    def _do_disconnect(self) -> None:
        if self._closing:
            return
        self._previewing = False
        self._disconnect_requested.emit(self._generation)

    def _do_start(self) -> None:
        if not self._connected or self._closing:
            return
        self._previewing = True
        self._start_requested.emit()
        self._update_controls()

    def _do_stop(self) -> None:
        if self._closing:
            return
        self._previewing = False
        self._stop_requested.emit()
        self._update_controls()

    def _do_apply(self) -> None:
        if not self._connected or self._closing:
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
        self._connecting = False
        self._connected = True
        # _applied 不在这里设：后端可能拒绝或重置了配置（重连回到默认
        # 14000 µs）。它由 _on_status 里的 status["config"] 更新。
        self._update_controls()
        self.status_label.setText("Connected — press Start preview.")

    def _on_connect_failed(self, generation: int) -> None:
        if generation != self._generation:
            return
        self._connecting = False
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
            self._connecting = False
            self.status_label.setText(f"Error: {status['error']}")
        elif state == "disconnected":
            self._connecting = False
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
        if generation != self._generation:
            return
        if self._closing:
            self._shutdown_worker()
            self.close()
            return
        self._connected = False
        self._previewing = False
        self._update_controls()
        self._clear_frame("Disconnected")

    # ------------------------------------------------------------------
    # Teardown
    # ------------------------------------------------------------------
    def _shutdown_worker(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.shutdown()
        popout, self._popout = self._popout, None
        if popout is not None:
            try:
                popout.close()
            except Exception:                        # noqa: BLE001
                pass

    def cleanup(self) -> None:
        """Called by the launcher on window close."""
        self._shutdown_worker()

    def closeEvent(self, event) -> None:            # noqa: N802
        if self._worker is not None:
            # Ignore **every** close until the worker confirms teardown. A
            # second Close while already waiting used to fall through to
            # _shutdown_worker(), which quits the thread under a running
            # connect/session.close() and leaks the camera handle.
            if not self._closing:
                self._closing = True
                self._update_controls()
                self._close_requested.emit(self._generation)
                QTimer.singleShot(30000, self._on_close_timeout)
            event.ignore()
            return
        self._shutdown_worker()
        super().closeEvent(event)

    def _on_close_timeout(self) -> None:
        """The worker has still not confirmed teardown.

        **Never quit the thread here.** A forced quit skips session.close() and
        leaks the camera handle — which is exactly what a 31.5 s connect would
        hit. The timeout only reports the wait; the worker is kept until its
        closed signal arrives, then the window closes.
        """
        if self._worker is not None:
            self.status_label.setText(
                "Closing — waiting for the camera to release its handle…")
            self._append_log(
                "Still waiting for the camera worker to close; the camera "
                "handle is not released until it confirms.")
            QTimer.singleShot(30000, self._on_close_timeout)


class _IntensityPopout(QWidget):
    """A second window showing the same live image.

    The legacy camera widget had "Pop Out" for watching the stream on another
    monitor. This shows the page's current display settings (colour map, range,
    contrast and ROI) and updates from the same packets.
    """

    def __init__(self, page: HeliotisPage) -> None:
        super().__init__(None)
        self._page = page
        self.setWindowTitle("Heliotis C4 — intensity (popout)")
        self.setMinimumSize(700, 560)

        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        self.figure = Figure(figsize=(7.0, 5.0), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        layout.addWidget(self.canvas, stretch=1)
        self.status_label = QLabel("No frame yet")
        self.status_label.setObjectName("pageSubtitle")
        layout.addWidget(self.status_label)

    def show_empty(self, message: str) -> None:
        self.figure.clear()
        ax = self.figure.add_subplot(111)
        ax.text(0.5, 0.5, message, ha="center", va="center",
                transform=ax.transAxes, color="#5b6470")
        ax.set_xticks([])
        ax.set_yticks([])
        self.canvas.draw_idle()
        self.status_label.setText(message)

    def render(self, packet, cmap, vmin, vmax, roi=None) -> None:
        self._page._draw_intensity(
            self.figure, packet, cmap=cmap, vmin=vmin, vmax=vmax, roi=roi)
        self.canvas.draw_idle()
        self.status_label.setText(
            f"burst {packet.burst_id}  {packet.shape[0]}×{packet.shape[1]}  "
            f"[{vmin:.4g} … {vmax:.4g}] a.u.")

    def closeEvent(self, event) -> None:            # noqa: N802
        if self._page is not None and self._page._popout is self:
            self._page._popout = None
        super().closeEvent(event)
