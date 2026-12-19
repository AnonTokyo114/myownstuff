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
  single image view that moves between the main window and a pop-out host.
  Negative differences are meaningful and kept.
"""

from __future__ import annotations

import json
import time
from copy import deepcopy
from dataclasses import asdict
from collections import deque
from pathlib import Path

import numpy as np

from PySide6.QtCore import Signal, Qt, QTimer, QSignalBlocker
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

from core.heliotis import (
    CameraError,
    IntensityConfig,
    LockInConfig,
    LockInPacket,
)
from core.heliotis.lockin import (
    apply_offset_correction,
    corrected_channel_frame,
    derive_amplitude_phase,
    offset_map_packet_differences,
    select_lockin_frame,
)
from core.heliotis.models import (
    CROP_PIXELS,
    DEFAULT_DEVICE_NAME,
    DEFAULT_EXPOSURE_US,
    DEFAULT_REF_FREQUENCY,
    LOCKIN_DEFAULT_BURST_FRAMES,
    LOCKIN_DEFAULT_REF_FREQUENCY,
    LOCKIN_DEFAULT_SENSITIVITY,
    LOCKIN_DEFAULT_TIME_CONSTANT,
    LOCKIN_MAX_BURST_FRAMES,
    LOCKIN_MAX_EXPECTED_FREQUENCY_DEVIATION,
    LOCKIN_MAX_SENSITIVITY,
    LOCKIN_MAX_TIME_CONSTANT,
    LOCKIN_MIN_BURST_FRAMES,
    LOCKIN_MIN_EXPECTED_FREQUENCY_DEVIATION,
    LOCKIN_MIN_SENSITIVITY,
    LOCKIN_MIN_TIME_CONSTANT,
    N_FRAMES,
    N_PERIODS,
)
from core.heliotis.session import CTI_ENV_VAR
from core.heliotis.files import read_settings, settings_document, write_tiff_burst
from ui.heliotis_worker import PREVIEW_QUEUE_LIMIT, HeliotisWorker
from ui.widgets.intensity_view import (
    COLORMAPS,
    IntensityView,
    display_range,
    roi_bounds,
    roi_stats,
)

#: Bounded log/status history.
LOG_LIMIT = 200

#: Lock-in settings compared for the uncommitted-changes hint.
LOCKIN_COMPARE_FIELDS = (
    "ref_frequency_hz", "sensitivity", "time_constant_periods",
    "coupling", "burst_frames", "reference_source_type",
    "reference_source_signal", "reference_frequency_scaler",
    "expected_frequency_deviation", "measurement_initiation_mode",
    "measurement_trigger_source",
)

class HeliotisPage(QWidget):
    """Heliotis C4 intensity preview window."""

    #: Requests forwarded to the worker thread. A ``@Slot`` on the worker is
    #: not emittable from the GUI; these signals are the cross-thread bridge.
    _connect_requested = Signal(int, str, object)
    _disconnect_requested = Signal(int)
    _start_requested = Signal()
    _stop_requested = Signal()
    _apply_requested = Signal(object)
    _close_requested = Signal(int)
    _offset_requested = Signal(int, int)
    _offset_enable_requested = Signal(int, bool)

    def __init__(self) -> None:
        super().__init__()
        self._generation = 0
        self._connected = False
        self._connecting = False
        self._previewing = False
        self._closing = False
        self._applied: IntensityConfig | LockInConfig | None = None
        self._acq_mode = "intensity"
        self._connected_mode: str | None = None
        self._pending_acq_switch: str | None = None
        self._switching = False
        self._offset_map = None
        self._offset_status: dict = {}
        self._offset_acquiring = False
        self._camera_identity = None
        self._readback = None
        self._last_display_image = None
        self._status_revision = None
        self._packets: deque = deque(maxlen=PREVIEW_QUEUE_LIMIT)
        self._logs: deque[str] = deque(maxlen=LOG_LIMIT)
        self._last_packet = None
        self._roi = None                 # (r0, r1, c0, c1) inclusive
        self._popout = None

        self._worker = HeliotisWorker()
        self._worker.packet_ready.connect(self._on_packet)
        self._worker.status_changed.connect(self._on_status)
        self._worker.message.connect(self._append_log)
        self._worker.connected.connect(self._on_connected)
        self._worker.connect_failed.connect(self._on_connect_failed)
        self._worker.preview_stopped.connect(self._on_preview_stopped)
        self._worker.closed.connect(self._on_closed)
        self._worker.offset_progress.connect(self._on_offset_progress)
        self._worker.offset_map_ready.connect(self._on_offset_map_ready)
        self._worker.offset_finished.connect(self._on_offset_finished)

        # Route GUI requests onto the worker's thread through queued signals.
        self._connect_requested.connect(self._worker.connect_camera)
        self._disconnect_requested.connect(self._worker.disconnect_camera)
        self._start_requested.connect(self._worker.start_preview)
        self._stop_requested.connect(self._worker.stop_preview)
        self._apply_requested.connect(self._worker.apply_config)
        self._close_requested.connect(self._worker.close_camera)
        self._offset_requested.connect(
            self._worker.start_offset_acquisition)
        self._offset_enable_requested.connect(
            self._worker.set_offset_correction_enabled)

        self._build()
        self._show_mode_panels()
        self._update_lockin_external_fields()
        self._update_offset_ui()
        self._update_controls()
        self._show_producer_state()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(10)

        title = QLabel("Heliotis C4 — camera")
        title.setStyleSheet("font-size: 18px; font-weight: 700;")
        outer.addWidget(title)

        subtitle = QLabel(
            "RawIQ intensity and lock-in profiles. Intensity shows the signed "
            "difference of frames 1 and -2 in block 0; lock-in shows the I/Q "
            "stack. Display settings never change packet data.")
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
        form.addRow("Connection", self.mode_box)

        self.acq_mode_box = QComboBox()
        self.acq_mode_box.addItem("Intensity", "intensity")
        self.acq_mode_box.addItem("Lock-in", "lockin")
        self.acq_mode_box.setMaximumWidth(230)
        self.acq_mode_box.setToolTip(
            "Acquisition profile. Connection (Hardware/Simulated) is a "
            "separate choice; switching while connected stops preview, "
            "releases the old profile and reconnects.")
        form.addRow("Acquisition", self.acq_mode_box)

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
        row = QHBoxLayout()
        self.load_settings_btn = QPushButton("Load settings…")
        self.load_settings_btn.setToolTip(
            "Load a preset or burst JSON. Applies acquisition settings to the "
            "selected camera when connected; otherwise prepares the draft.")
        row.addWidget(self.load_settings_btn)
        row.addStretch(1)
        form.addRow("", row)
        # Keep one button per row: two long labels side by side exceed the
        # 420 px control column on Windows fonts and force horizontal scroll.
        row = QHBoxLayout()
        self.save_settings_btn = QPushButton("Save settings…")
        self.save_settings_btn.setToolTip("Save the acquisition settings currently shown in the form.")
        row.addWidget(self.save_settings_btn)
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
        self._intensity_settings = settings
        controls_layout.addWidget(settings)

        # ---- lock-in settings ---------------------------------------
        lockin = QFrame()
        lockin.setObjectName("formBox")
        lockin_form = QFormLayout(lockin)
        lockin_form.setContentsMargins(12, 10, 12, 10)

        self.lockin_freq_spin = QSpinBox()
        self.lockin_freq_spin.setRange(305, 135000)
        self.lockin_freq_spin.setValue(LOCKIN_DEFAULT_REF_FREQUENCY)
        self.lockin_freq_spin.setSuffix(" Hz")
        self.lockin_freq_spin.setMaximumWidth(180)
        lockin_form.addRow("Frequency", self.lockin_freq_spin)

        self.lockin_sensitivity_spin = QDoubleSpinBox()
        self.lockin_sensitivity_spin.setRange(
            LOCKIN_MIN_SENSITIVITY, LOCKIN_MAX_SENSITIVITY)
        self.lockin_sensitivity_spin.setDecimals(3)
        self.lockin_sensitivity_spin.setSingleStep(0.05)
        self.lockin_sensitivity_spin.setValue(
            LOCKIN_DEFAULT_SENSITIVITY)
        self.lockin_sensitivity_spin.setMaximumWidth(180)
        lockin_form.addRow("Sensitivity", self.lockin_sensitivity_spin)

        self.lockin_time_constant_spin = QSpinBox()
        self.lockin_time_constant_spin.setRange(
            LOCKIN_MIN_TIME_CONSTANT, LOCKIN_MAX_TIME_CONSTANT)
        self.lockin_time_constant_spin.setValue(
            LOCKIN_DEFAULT_TIME_CONSTANT)
        self.lockin_time_constant_spin.setSuffix(" periods")
        self.lockin_time_constant_spin.setMaximumWidth(180)
        lockin_form.addRow("TC periods",
                            self.lockin_time_constant_spin)

        self.lockin_coupling_box = QComboBox()
        self.lockin_coupling_box.addItem("DC", "DC")
        self.lockin_coupling_box.addItem("AC", "AC")
        self.lockin_coupling_box.setMaximumWidth(180)
        lockin_form.addRow("Coupling", self.lockin_coupling_box)

        self.lockin_burst_frames_spin = QSpinBox()
        self.lockin_burst_frames_spin.setRange(
            LOCKIN_MIN_BURST_FRAMES, LOCKIN_MAX_BURST_FRAMES)
        self.lockin_burst_frames_spin.setValue(
            LOCKIN_DEFAULT_BURST_FRAMES)
        self.lockin_burst_frames_spin.setSuffix(" frames")
        self.lockin_burst_frames_spin.setMaximumWidth(180)
        self.lockin_burst_frames_spin.setToolTip(
            "Frames per channel in one hardware burst. Apply, acquire a new "
            "burst, then Save burst to export all its retained I and Q frames.")
        lockin_form.addRow("Burst frames",
                            self.lockin_burst_frames_spin)

        self.lockin_ref_source_box = QComboBox()
        self.lockin_ref_source_box.addItem("Internal", "Internal")
        self.lockin_ref_source_box.addItem("External", "External")
        self.lockin_ref_source_box.setMaximumWidth(180)
        lockin_form.addRow("Ref source", self.lockin_ref_source_box)

        self.lockin_ref_signal_edit = QLineEdit()
        self.lockin_ref_signal_edit.setPlaceholderText(
            "e.g. FI2 (External only)")
        self.lockin_ref_signal_edit.setMaximumWidth(200)
        lockin_form.addRow("Ref pin", self.lockin_ref_signal_edit)

        self.lockin_ref_scaler_box = QComboBox()
        self.lockin_ref_scaler_box.addItem("Off", "Off")
        self.lockin_ref_scaler_box.addItem("DivideBy4", "DivideBy4")
        self.lockin_ref_scaler_box.setMaximumWidth(180)
        lockin_form.addRow("Ref scaler", self.lockin_ref_scaler_box)

        self.lockin_ref_deviation_spin = QDoubleSpinBox()
        self.lockin_ref_deviation_spin.setRange(
            LOCKIN_MIN_EXPECTED_FREQUENCY_DEVIATION,
            LOCKIN_MAX_EXPECTED_FREQUENCY_DEVIATION)
        self.lockin_ref_deviation_spin.setDecimals(2)
        self.lockin_ref_deviation_spin.setValue(1.0)
        self.lockin_ref_deviation_spin.setSuffix(" %")
        self.lockin_ref_deviation_spin.setMaximumWidth(180)
        lockin_form.addRow("Deviation",
                            self.lockin_ref_deviation_spin)

        self.lockin_trigger_mode_box = QComboBox()
        self.lockin_trigger_mode_box.addItem("Internal", "Internal")
        self.lockin_trigger_mode_box.addItem("External", "External")
        self.lockin_trigger_mode_box.setMaximumWidth(180)
        lockin_form.addRow("Trigger", self.lockin_trigger_mode_box)

        self.lockin_trigger_source_edit = QLineEdit()
        self.lockin_trigger_source_edit.setPlaceholderText(
            "e.g. FI3 (External only)")
        self.lockin_trigger_source_edit.setMaximumWidth(200)
        lockin_form.addRow("Trigger pin",
                            self.lockin_trigger_source_edit)

        self.lockin_note = QLabel(
            "External reference/trigger wiring is not yet "
            "hardware-validated. External RecordingStart must be below "
            "1 kHz.")
        self.lockin_note.setObjectName("pageSubtitle")
        self.lockin_note.setWordWrap(True)
        self.lockin_note.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lockin_form.addRow("", self.lockin_note)

        self.lockin_readback_label = QLabel(
            "Readbacks appear after connect.")
        self.lockin_readback_label.setObjectName("pageSubtitle")
        self.lockin_readback_label.setWordWrap(True)
        self.lockin_readback_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lockin_form.addRow("", self.lockin_readback_label)

        row = QHBoxLayout()
        self.lockin_apply_btn = QPushButton("Apply lock-in")
        row.addWidget(self.lockin_apply_btn)
        row.addStretch(1)
        lockin_form.addRow("", row)
        self.lockin_pending_label = QLabel("No uncommitted changes")
        self.lockin_pending_label.setObjectName("pageSubtitle")
        self.lockin_pending_label.setWordWrap(True)
        lockin_form.addRow("", self.lockin_pending_label)
        self._lockin_settings = lockin
        controls_layout.addWidget(lockin)

        # ---- lock-in view controls ----------------------------------
        self._lockin_view_frame = QFrame()
        self._lockin_view_frame.setObjectName("formBox")
        view_form = QFormLayout(self._lockin_view_frame)
        view_form.setContentsMargins(12, 10, 12, 10)
        self.view_channel_box = QComboBox()
        for label, key in (
                ("I (raw/corrected)", "I"),
                ("Q (raw/corrected)", "Q"),
                ("Amplitude (a.u.)", "amplitude"),
                ("Phase (rad, uncalibrated)", "phase")):
            self.view_channel_box.addItem(label, key)
        self.view_channel_box.setMaximumWidth(230)
        view_form.addRow("Channel", self.view_channel_box)
        self.lockin_frame_spin = QSpinBox()
        self.lockin_frame_spin.setRange(0, 0)
        self.lockin_frame_spin.setValue(0)
        self.lockin_frame_spin.setToolTip(
            "Retained frame shown (0-based). New bursts select the latest "
            "frame; the complete stack is kept for export.")
        view_form.addRow("Frame", self.lockin_frame_spin)
        self.phase_mask_spin = QDoubleSpinBox()
        self.phase_mask_spin.setRange(0.0, 1e6)
        self.phase_mask_spin.setDecimals(3)
        self.phase_mask_spin.setValue(0.0)
        self.phase_mask_spin.setSuffix(" a.u.")
        self.phase_mask_spin.setMaximumWidth(180)
        self.phase_mask_spin.setToolTip(
            "Phase is displayed as NaN where amplitude <= this threshold; "
            "default 0 masks only exact zero. Raw I/Q is unchanged.")
        view_form.addRow("Phase mask <=", self.phase_mask_spin)
        self.lockin_view_note = QLabel(
            "The view shows one selected retained frame of the full "
            "stack. amplitude = hypot(I,Q) in uncalibrated a.u.; phase = "
            "atan2(Q,I) in radians [-pi, pi], masked to NaN below the "
            "threshold. No averaged burst summary is computed.")
        self.lockin_view_note.setObjectName("pageSubtitle")
        self.lockin_view_note.setWordWrap(True)
        self.lockin_view_note.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        view_form.addRow("", self.lockin_view_note)
        controls_layout.addWidget(self._lockin_view_frame)

        # ---- offset calibration -------------------------------------
        self._offset_frame = QFrame()
        self._offset_frame.setObjectName("formBox")
        offset_form = QFormLayout(self._offset_frame)
        offset_form.setContentsMargins(12, 10, 12, 10)
        row = QHBoxLayout()
        self.acquire_offset_btn = QPushButton("Acquire offset")
        self.cancel_offset_btn = QPushButton("Cancel offset")
        for button in (self.acquire_offset_btn, self.cancel_offset_btn):
            row.addWidget(button)
        row.addStretch(1)
        offset_form.addRow("", row)
        self.offset_enable_check = QCheckBox("Enable offset correction")
        self.offset_enable_check.setEnabled(False)
        offset_form.addRow("", self.offset_enable_check)
        self.offset_progress_label = QLabel("")
        self.offset_progress_label.setObjectName("pageSubtitle")
        self.offset_progress_label.setWordWrap(True)
        self.offset_progress_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        offset_form.addRow("", self.offset_progress_label)
        self.offset_status_label = QLabel("Offset: no map acquired.")
        self.offset_status_label.setObjectName("pageSubtitle")
        self.offset_status_label.setWordWrap(True)
        self.offset_status_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        offset_form.addRow("", self.offset_status_label)
        self.offset_note = QLabel(
            "Acquire offset temporarily turns internal modulation Off "
            "(0.5 s settle), takes the last I/Q frame pair from each of "
            "10 capture attempts, averages the successful pairs per "
            "pixel, and restores modulation. Correction subtracts the "
            "per-pixel I/Q maps before derived amplitude/phase; raw "
            "packets stay uncorrected.")
        self.offset_note.setObjectName("pageSubtitle")
        self.offset_note.setWordWrap(True)
        self.offset_note.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        offset_form.addRow("", self.offset_note)
        controls_layout.addWidget(self._offset_frame)

        # ---- display -------------------------------------------------
        display = QFrame()
        display.setObjectName("formBox")
        display_form = QFormLayout(display)
        display_form.setContentsMargins(12, 10, 12, 10)

        self.cmap_box = QComboBox()
        for label, key in COLORMAPS:
            self.cmap_box.addItem(label, key)
        display_form.addRow("Colour map", self.cmap_box)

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
        display_form.addRow("Contrast", self.contrast_spin)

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
        self.save_npy_btn.setToolTip(
            "Save the latest completed acquisition. Lock-in: paired numeric "
            "I/Q TIFF stacks or NPZ, with JSON metadata.")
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

        # One shared view. It is reparented between this host and the popout
        # host; the page never renders into two figures.
        self._view = IntensityView()
        self.figure = self._view.figure
        self.canvas = self._view.canvas

        self._view_host = QWidget()
        self._main_view_layout = QVBoxLayout(self._view_host)
        self._main_view_layout.setContentsMargins(0, 0, 0, 0)
        self._main_view_layout.addWidget(self._view, stretch=1)
        right.addWidget(self._view_host, stretch=1)

        # Shown in the image area while the shared view lives in the popout.
        self._view_placeholder = QWidget()
        placeholder_layout = QVBoxLayout(self._view_placeholder)
        placeholder_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        placeholder = QLabel("Display is in the popout window.")
        placeholder.setObjectName("pageSubtitle")
        placeholder_layout.addWidget(placeholder)
        self.return_view_btn = QPushButton("Return to window")
        self.return_view_btn.clicked.connect(self._dock_view)
        placeholder_layout.addWidget(self.return_view_btn)
        self._view_placeholder.hide()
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
        self.lockin_apply_btn.clicked.connect(self._do_apply)
        self.freq_spin.valueChanged.connect(self._refresh_pending)
        self.exposure_spin.valueChanged.connect(self._refresh_pending)
        self.mode_box.currentIndexChanged.connect(self._refresh_pending)
        self.acq_mode_box.currentIndexChanged.connect(
            self._on_acq_mode_changed)
        for widget in (
                self.lockin_freq_spin, self.lockin_sensitivity_spin,
                self.lockin_time_constant_spin,
                self.lockin_burst_frames_spin,
                self.lockin_ref_deviation_spin):
            widget.valueChanged.connect(self._refresh_pending)
        for widget in (self.lockin_coupling_box,
                       self.lockin_ref_source_box,
                       self.lockin_ref_scaler_box,
                       self.lockin_trigger_mode_box):
            widget.currentIndexChanged.connect(self._refresh_pending)
        for widget in (self.lockin_ref_signal_edit,
                       self.lockin_trigger_source_edit):
            widget.textChanged.connect(self._refresh_pending)
        self.lockin_ref_source_box.currentIndexChanged.connect(
            self._update_lockin_external_fields)
        self.lockin_trigger_mode_box.currentIndexChanged.connect(
            self._update_lockin_external_fields)
        self.view_channel_box.currentIndexChanged.connect(
            self._refresh_display)
        self.lockin_frame_spin.valueChanged.connect(self._refresh_display)
        self.phase_mask_spin.valueChanged.connect(self._refresh_display)
        self.acquire_offset_btn.clicked.connect(self._do_acquire_offset)
        self.cancel_offset_btn.clicked.connect(self._do_stop)
        self.offset_enable_check.toggled.connect(
            self._on_offset_enable_toggled)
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
        self.load_settings_btn.clicked.connect(self._do_load_settings)
        self.save_settings_btn.clicked.connect(self._do_save_settings)
        self._view.roi_selected.connect(self._on_roi_selected)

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

    @staticmethod
    def _finite_range(image) -> tuple[float, float]:
        array = np.asarray(image)
        finite = array[np.isfinite(array)]
        if finite.size == 0:
            return 0.0, 1.0
        return float(finite.min()), float(finite.max())

    def _clear_frame(self, message: str) -> None:
        """Drop the cached frame so display changes cannot resurrect it."""
        self._last_packet = None
        self._last_display_image = None
        self._roi = None
        self._update_roi_label()
        self._render_empty(message)

    def _render_empty(self, message: str) -> None:
        self._last_display_image = None
        self._view.render_empty(message)

    def _render_packet(self, packet) -> None:
        self._last_packet = packet
        cmap = self._current_cmap()
        if isinstance(packet, LockInPacket):
            image, title = self._lockin_display_frame(packet)
        else:
            image = packet.image
            title = (
                f"{packet.mode}  burst {packet.burst_id}  "
                f"{packet.shape[0]}×{packet.shape[1]}  a.u.")
        self._last_display_image = image
        vmin, vmax = self._effective_range(image)
        self._view.render(image, title=title, cmap=cmap, vmin=vmin,
                          vmax=vmax, roi=self._roi)
        self._update_roi_label()

    def _lockin_display_frame(self, packet: LockInPacket):
        channel = self.view_channel_box.currentData() or "I"
        frames = int(packet.n_frames)
        index = int(self.lockin_frame_spin.value())
        if index < 0 or index >= frames:
            index = frames - 1
        active, differences = self._offset_for_packet(packet)
        map_enabled = (
            isinstance(self._offset_status, dict)
            and bool(self._offset_status.get("enabled")))
        mismatch = (
            self._offset_map is not None and map_enabled
            and bool(differences))
        offset_map = self._offset_map if active else None
        corrected = offset_map is not None
        if channel in ("I", "Q"):
            if corrected:
                image = corrected_channel_frame(
                    packet.iq, offset_map, channel, index)
                desc = f"{channel} corrected"
            else:
                image = select_lockin_frame(packet.iq, channel, index)
                desc = f"{channel} raw"
                if mismatch:
                    desc += " (offset map incompatible with this burst)"
            desc += " a.u. (uncalibrated)"
        else:
            if corrected:
                i_frame = corrected_channel_frame(
                    packet.iq, offset_map, "I", index)
                q_frame = corrected_channel_frame(
                    packet.iq, offset_map, "Q", index)
            else:
                i_frame = select_lockin_frame(packet.iq, "I", index)
                q_frame = select_lockin_frame(packet.iq, "Q", index)
            amplitude, phase = derive_amplitude_phase(
                i_frame, q_frame,
                min_amplitude=float(self.phase_mask_spin.value()))
            if channel == "phase":
                image = phase
                desc = (
                    "phase rad atan2(Q,I), NaN <= mask, "
                    "uncalibrated")
            else:
                image = amplitude
                desc = "amplitude hypot(I,Q), a.u., uncalibrated"
            if mismatch:
                desc += " (offset map incompatible; uncorrected)"
        title = (
            f"lockin burst {packet.burst_id} frame {index}/{frames - 1} "
            f"{packet.shape[1]}×{packet.shape[2]}  {desc}")
        return image, title

    def _offset_packet_differences(self, packet) -> dict:
        if self._offset_map is None or not isinstance(packet, LockInPacket):
            return {}
        return offset_map_packet_differences(
            self._offset_map, packet,
            camera_identity=self._camera_identity)

    def _offset_for_packet(self, packet) -> tuple[bool, dict]:
        if self._offset_map is None:
            return False, {}
        differences = self._offset_packet_differences(packet)
        enabled = (
            isinstance(self._offset_status, dict)
            and bool(self._offset_status.get("enabled")))
        return bool(enabled and not differences), differences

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
        if manual and self._last_display_image is not None:
            lo, hi = self._finite_range(self._last_display_image)
            self.display_min_spin.blockSignals(True)
            self.display_max_spin.blockSignals(True)
            try:
                self.display_min_spin.setValue(lo)
                self.display_max_spin.setValue(hi)
            finally:
                self.display_min_spin.blockSignals(False)
                self.display_max_spin.blockSignals(False)
        self._refresh_display()

    def _do_lock_range(self) -> None:
        image = self._last_display_image
        if image is None:
            self._append_log("No frame yet to lock the display range to.")
            return
        lo, hi = self._finite_range(image)
        self.range_mode_box.blockSignals(True)
        try:
            self.range_mode_box.setCurrentIndex(
                self.range_mode_box.findData("manual"))
        finally:
            self.range_mode_box.blockSignals(False)
        self.display_min_spin.setEnabled(True)
        self.display_max_spin.setEnabled(True)
        self.display_min_spin.setValue(lo)
        self.display_max_spin.setValue(hi)
        self._refresh_display()
        self._append_log(
            f"Display range locked to {lo:.4g}…{hi:.4g} a.u.")

    def _do_clear_roi(self) -> None:
        self._roi = None
        self._update_roi_label()
        self._refresh_display()

    def _update_roi_label(self) -> None:
        image = self._last_display_image
        stats = roi_stats(image, self._roi) if image is not None else None
        if stats is None:
            if self._roi is None:
                self.roi_label.setText(
                    "ROI: drag on the image; none selected")
            else:
                self.roi_label.setText("ROI: outside the image")
            return
        prefix = (f"ROI rows {stats['rows'][0]}–{stats['rows'][1]} · cols "
                  f"{stats['cols'][0]}–{stats['cols'][1]} · ")
        if stats["pixels"] == 0:
            self.roi_label.setText(
                prefix + f"all {stats['masked_pixels']} pixels masked")
            return
        masked = (f" · masked {stats['masked_pixels']}"
                  if stats.get("masked_pixels") else "")
        self.roi_label.setText(
            prefix + f"{stats['pixels']} px · "
            f"mean {stats['mean']:.4g} · std {stats['std']:.4g} · "
            f"min {stats['min']:.4g} · max {stats['max']:.4g} a.u.{masked}")

    # ------------------------------------------------------------------
    # ROI (mouse handling lives in IntensityView)
    # ------------------------------------------------------------------
    def _on_roi_selected(self, roi) -> None:
        if self._last_packet is None or roi is None:
            return
        self._roi = roi
        self._update_roi_label()
        self._refresh_display()

    # ------------------------------------------------------------------
    # Popout / export
    # ------------------------------------------------------------------
    def _do_popout(self) -> None:
        if self._closing:
            return
        if self._popout is not None:
            self._popout.show()
            self._popout.raise_()
            self._popout.activateWindow()
            return
        popout = _IntensityPopout(self)
        self._popout = popout
        self._move_view_to_popout(popout)
        popout.show()
        popout.raise_()
        popout.activateWindow()

    def _dock_view(self) -> None:
        """Return the shared view to the main window (popout close / button)."""
        if self._closing or self._popout is None:
            return
        popout, self._popout = self._popout, None
        self._move_view_to_main()
        popout._allow_close = True
        popout.close()
        popout.deleteLater()

    def _move_view_to_main(self) -> None:
        if self._main_view_layout.indexOf(self._view) == -1:
            self._main_view_layout.removeWidget(self._view_placeholder)
            self._view_placeholder.hide()
            self._view.setParent(self._view_host)
            self._main_view_layout.addWidget(self._view, stretch=1)
        self._view.show()

    def _move_view_to_popout(self, popout) -> None:
        if self._main_view_layout.indexOf(self._view) != -1:
            self._main_view_layout.removeWidget(self._view)
        popout.host_view(self._view)
        if self._main_view_layout.indexOf(self._view_placeholder) == -1:
            self._main_view_layout.addWidget(self._view_placeholder, stretch=1)
        self._view_placeholder.show()

    def _close_popout_for_teardown(self) -> None:
        """Close the popout without docking back into a closing window.

        Detach the shared view to the page first, so destroying the host
        cannot destroy the one canvas.
        """
        popout, self._popout = self._popout, None
        if popout is None:
            return
        if popout._layout.indexOf(self._view) != -1:
            popout._layout.removeWidget(self._view)
        self._view.setParent(self)
        self._view.hide()
        popout._allow_close = True
        try:
            popout.close()
        except Exception:                            # noqa: BLE001
            pass
        popout.deleteLater()

    def _do_save_png(self) -> None:
        if self._last_packet is None:
            self._append_log("No frame to save.")
            return
        default_name = ("heliotis-lockin.png"
                        if self._acq_mode == "lockin"
                        else "heliotis-intensity.png")
        path, _filter = QFileDialog.getSaveFileName(
            self, "Save image", default_name,
            "PNG image (*.png);;All files (*)")
        if not path:
            return
        try:
            self._view.save_png(path, dpi=150)
        except Exception as exc:                     # noqa: BLE001
            self._append_log(f"Save image failed: {exc}")
            return
        self._append_log(f"Saved image to {path}")

    def _do_save_npy(self) -> None:
        if self._last_packet is None:
            self._append_log("No frame to save.")
            return
        if isinstance(self._last_packet, LockInPacket):
            self._save_lockin_burst()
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

    def _save_lockin_burst(self) -> None:
        packet = self._last_packet
        if not isinstance(packet, LockInPacket):
            self._append_log("No lock-in burst to save.")
            return
        # Capture one coherent export before the file dialog's nested event
        # loop can deliver another packet, status update or disconnect.
        offset = deepcopy(self._offset_status) if isinstance(self._offset_status, dict) else {}
        map_active, packet_differences = self._offset_for_packet(packet)
        candidate_map = self._offset_map
        effective = bool(map_active and candidate_map is not None)
        offset_map = candidate_map if effective else None
        map_metadata = deepcopy(candidate_map.metadata()) if candidate_map is not None else None
        camera_identity = self._camera_identity
        path, _filter = QFileDialog.getSaveFileName(
            self, "Save lock-in burst", "heliotis-lockin.tif",
            "TIFF I/Q stacks (*.tif *.tiff);;NumPy burst (*.npz)")
        if not path:
            return
        try:
            if not Path(path).suffix:
                path += ".npz" if "NumPy" in _filter else ".tif"
            extension = Path(path).suffix.lower()
            if extension not in (".npz", ".tif", ".tiff"):
                raise CameraError("Choose a .tif, .tiff or .npz filename.")
            arrays = {"i_raw": packet.iq[0], "q_raw": packet.iq[1]}
            array_names = ["i_raw", "q_raw"]
            if offset_map is not None:
                array_names += ["i_corrected", "q_corrected",
                                "offset_i", "offset_q"]
            config = packet.config
            crop = int(getattr(config, "crop_pixels", CROP_PIXELS))
            raw_shape = [int(packet.shape[1]) + 2 * crop,
                         int(packet.shape[2])]
            readback = dict(packet.readback or {})
            metadata = {
                "format": "heliotis-lockin-burst/1",
                "mode": "lockin",
                "arrays": array_names,
                "camera_identity": camera_identity,
                "applied_config": asdict(config),
                "readback": readback,
                "firmware_version": readback.get("firmware_version"),
                "requested_frames": int(
                    getattr(config, "burst_frames", 0)),
                "retained_frames": int(packet.n_frames),
                "raw_planes": int(packet.raw_planes),
                "leading_frames_discarded": int(
                    packet.leading_frames_discarded),
                "crop_pixels": crop,
                "raw_shape": raw_shape,
                "cropped_shape": [int(packet.shape[1]),
                                  int(packet.shape[2])],
                "burst_id": int(packet.burst_id),
                "session_revision": int(packet.session_revision),
                "host_time_s": float(packet.host_time_s),
                "timestamp_provenance": (
                    "PC time.time() at acquisition start; not a sensor "
                    "or per-frame timestamp"),
                "units": "a.u. (uncalibrated decoded lock-in words)",
                "channel_order": ["I", "Q"],
                "correction": {
                    "enabled": bool(offset.get("enabled")),
                    "effective": effective,
                    "compatible": bool(candidate_map is not None
                                       and not packet_differences),
                    "differences": dict(packet_differences),
                    "session_compatible": bool(offset.get("compatible")),
                    "session_differences": dict(
                        offset.get("differences") or {}),
                    "map_present": bool(offset.get("map_present")),
                    "map": offset.get("map"),
                },
                "offset_map": map_metadata,
                "notes": list(packet.notes),
                "derived_views": (
                    "not exported; compute hypot/atan2 with the "
                    "documented sign/mask conventions"),
            }
            if extension in (".tif", ".tiff"):
                metadata_path = write_tiff_burst(path, packet, metadata, offset_map)
            else:
                if offset_map is not None:
                    corrected = apply_offset_correction(packet.iq, offset_map)
                    arrays.update(i_corrected=corrected[0], q_corrected=corrected[1],
                                  offset_i=offset_map.offset_i, offset_q=offset_map.offset_q)
                metadata_text = json.dumps(metadata, indent=2, default=str)
                arrays["metadata_json"] = np.array(metadata_text)
                # A file handle avoids NumPy appending another .npz suffix
                # when a user chooses an uppercase .NPZ filename.
                with Path(path).open("wb") as stream:
                    np.savez(stream, **arrays)
                metadata_path = Path(path).with_suffix(".json")
                metadata_path.write_text(metadata_text + "\n", encoding="utf-8")
        except Exception as exc:                     # noqa: BLE001
            self._append_log(f"Save burst failed: {exc}")
            return
        self._append_log(
            f"Saved lock-in burst to {path} "
            f"(raw{'+ corrected' if effective else ''}; "
            f"metadata {metadata_path})")

    # ------------------------------------------------------------------
    def _append_log(self, text: str) -> None:
        # Match the other device GUIs (ui/widgets/log_pane.py): a local-PC
        # [HH:MM:SS] prefix assigned once when the line is appended. Storing
        # the formatted string means repainting the history never gives old
        # entries new timestamps. This is receipt/display time, not a sensor
        # timestamp.
        stamp = time.strftime("%H:%M:%S")
        self._logs.append(f"[{stamp}] {text}")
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

    def _settings_actions_allowed(self) -> bool:
        return (self._worker is not None and not self._connecting
                and not self._switching and not self._closing
                and not self._offset_acquiring)

    def _do_load_settings(self) -> None:
        if not self._settings_actions_allowed():
            return
        generation = self._generation
        path, _ = QFileDialog.getOpenFileName(
            self, "Load camera settings", "", "Camera JSON (*.json)")
        if (not path or generation != self._generation
                or not self._settings_actions_allowed()):
            return
        try:
            config = read_settings(
                path, camera_address=self.ip_edit.text().strip() or DEFAULT_DEVICE_NAME)
        except Exception as exc:                     # noqa: BLE001
            self._append_log(f"Load settings failed: {exc}")
            return
        if isinstance(config, LockInConfig):
            values = (
                (self.lockin_freq_spin, config.ref_frequency_hz),
                (self.lockin_sensitivity_spin, config.sensitivity),
                (self.lockin_time_constant_spin, config.time_constant_periods),
                (self.lockin_burst_frames_spin, config.burst_frames),
                (self.lockin_ref_deviation_spin, config.expected_frequency_deviation),
            )
            choices = (
                (self.lockin_coupling_box, config.coupling),
                (self.lockin_ref_source_box, config.reference_source_type),
                (self.lockin_ref_scaler_box, config.reference_frequency_scaler),
                (self.lockin_trigger_mode_box, config.measurement_initiation_mode),
            )
            texts = (
                (self.lockin_ref_signal_edit, config.reference_source_signal or ""),
                (self.lockin_trigger_source_edit, config.measurement_trigger_source or ""),
            )
            mode = "lockin"
        else:
            values = ((self.freq_spin, config.ref_frequency_hz),
                      (self.exposure_spin, config.exposure_us))
            choices, texts, mode = (), (), "intensity"
        blockers = [QSignalBlocker(widget) for widget, _ in (*values, *choices, *texts)]
        try:
            for widget, value in values:
                widget.setValue(value)
            for widget, value in choices:
                widget.setCurrentIndex(widget.findData(value))
            for widget, value in texts:
                widget.setText(value)
        finally:
            del blockers
        # Reuse the existing release/reconnect path when the profile changes.
        self.acq_mode_box.setCurrentIndex(self.acq_mode_box.findData(mode))
        self._refresh_pending()
        self._update_controls()
        if self._connected and not self._switching:
            self._append_log(f"Settings loaded from {path}; applying to the selected camera.")
            self._do_apply()
        elif self._switching:
            self._append_log(f"Settings loaded from {path}; reconnecting with the new profile.")
        else:
            self.status_label.setText("Settings loaded — press Connect to use them.")
            self._append_log(f"Settings loaded from {path}; draft ready for Connect.")

    def _do_save_settings(self) -> None:
        if not self._settings_actions_allowed():
            return
        try:
            document = settings_document(self._current_config())
        except CameraError as exc:
            self._append_log(f"Save settings failed: {exc}")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Save camera settings", "heliotis-settings.json", "Camera JSON (*.json)")
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".json"
        try:
            Path(path).write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            self._append_log(f"Save settings failed: {exc}")
            return
        self._append_log(f"Saved acquisition settings to {path}")

    def _config_for_mode(self, mode: str) -> IntensityConfig | LockInConfig:
        address = self.ip_edit.text().strip()
        if mode == "lockin":
            ref_signal = self.lockin_ref_signal_edit.text().strip()
            trigger = self.lockin_trigger_source_edit.text().strip()
            return LockInConfig(
                ref_frequency_hz=int(self.lockin_freq_spin.value()),
                sensitivity=float(self.lockin_sensitivity_spin.value()),
                time_constant_periods=int(
                    self.lockin_time_constant_spin.value()),
                coupling=self.lockin_coupling_box.currentData() or "DC",
                burst_frames=int(
                    self.lockin_burst_frames_spin.value()),
                reference_source_type=(
                    self.lockin_ref_source_box.currentData() or
                    "Internal"),
                reference_source_signal=ref_signal or None,
                reference_frequency_scaler=(
                    self.lockin_ref_scaler_box.currentData() or "Off"),
                expected_frequency_deviation=float(
                    self.lockin_ref_deviation_spin.value()),
                measurement_initiation_mode=(
                    self.lockin_trigger_mode_box.currentData() or
                    "Internal"),
                measurement_trigger_source=trigger or None,
                ip_address=address or DEFAULT_DEVICE_NAME,
            )
        kwargs = {
            "ref_frequency_hz": int(self.freq_spin.value()),
            "exposure_us": int(self.exposure_spin.value()),
            "n_frames": N_FRAMES,
            "n_periods": N_PERIODS,
        }
        if address:
            kwargs["ip_address"] = address
        return IntensityConfig(**kwargs)

    def _current_config(self) -> IntensityConfig | LockInConfig:
        return self._config_for_mode(self._acq_mode)

    def _refresh_pending(self) -> None:
        try:
            config = self._current_config()
        except CameraError as exc:
            label = (self.lockin_pending_label
                     if self._acq_mode == "lockin"
                     else self.pending_label)
            label.setText(f"Invalid configuration: {exc}")
            return
        if self._applied is None:
            self.pending_label.setText("No uncommitted changes")
            self.lockin_pending_label.setText("No uncommitted changes")
            return
        if self._acq_mode == "intensity":
            if isinstance(self._applied, IntensityConfig):
                changed = (
                    config.ref_frequency_hz
                    != self._applied.ref_frequency_hz
                    or config.exposure_us != self._applied.exposure_us)
            else:
                changed = True
            if changed:
                self.pending_label.setText(
                    f"Uncommitted: {config.ref_frequency_hz} Hz, "
                    f"{config.exposure_us} µs — press Apply")
            else:
                self.pending_label.setText("No uncommitted changes")
            self.lockin_pending_label.setText("No uncommitted changes")
        else:
            if isinstance(self._applied, LockInConfig):
                changed = any(
                    getattr(config, name) != getattr(self._applied, name)
                    for name in LOCKIN_COMPARE_FIELDS)
            else:
                changed = True
            if changed:
                self.lockin_pending_label.setText(
                    f"Uncommitted: {config.ref_frequency_hz} Hz, "
                    f"sensitivity {config.sensitivity}, "
                    f"{config.time_constant_periods} periods, "
                    f"{config.coupling}, {config.burst_frames} frames — "
                    f"press Apply lock-in")
            else:
                self.lockin_pending_label.setText(
                    "No uncommitted changes")
            self.pending_label.setText("No uncommitted changes")

    def _show_mode_panels(self) -> None:
        lockin = self._acq_mode == "lockin"
        self._intensity_settings.setVisible(not lockin)
        self._lockin_settings.setVisible(lockin)
        self._lockin_view_frame.setVisible(lockin)
        self._offset_frame.setVisible(lockin)
        self.save_npy_btn.setText(
            "Save burst…" if lockin else "Save data…")

    def _update_lockin_external_fields(self) -> None:
        editable = (
            self._acq_mode == "lockin"
            and not self._offset_acquiring and not self._closing
            and not self._switching and not self._connecting)
        ref_external = (
            self.lockin_ref_source_box.currentData() == "External")
        trigger_external = (
            self.lockin_trigger_mode_box.currentData() == "External")
        self.lockin_ref_signal_edit.setEnabled(editable and ref_external)
        self.lockin_ref_scaler_box.setEnabled(editable and ref_external)
        self.lockin_ref_deviation_spin.setEnabled(editable and ref_external)
        self.lockin_trigger_source_edit.setEnabled(
            editable and trigger_external)

    def _update_lockin_readback(self) -> None:
        readback = self._readback
        if not isinstance(readback, dict):
            self.lockin_readback_label.setText(
                "Readbacks appear after connect.")
            return
        parts = []
        actual = readback.get("actual_ref_frequency_hz")
        if actual is not None:
            parts.append(f"actual ref {float(actual):.4g} Hz")
        rate = readback.get("frame_rate_fps")
        if rate is not None:
            parts.append(f"frame rate {float(rate):.4g} fps")
        frames = readback.get("configured_burst_frames")
        if frames is not None:
            parts.append(f"burst frames {frames}")
        discard = readback.get("leading_frames_discarded")
        if discard is not None:
            parts.append(f"leading discard {discard}")
        firmware = readback.get("firmware_version")
        if firmware:
            parts.append(f"firmware {firmware}")
        self.lockin_readback_label.setText(
            "Readback: " + "; ".join(parts) if parts
            else "No readbacks reported.")

    def _update_offset_ui(self) -> None:
        offset = (self._offset_status
                  if isinstance(self._offset_status, dict) else {})
        present = bool(offset.get("map_present"))
        compatible = bool(offset.get("compatible"))
        enabled = bool(offset.get("enabled"))
        effective = bool(offset.get("effective"))
        map_info = offset.get("map") or {}
        can_enable = (
            self._connected and self._acq_mode == "lockin"
            and not self._offset_acquiring and not self._closing
            and not self._switching and present and compatible)
        self.offset_enable_check.blockSignals(True)
        self.offset_enable_check.setChecked(bool(enabled and compatible))
        self.offset_enable_check.setEnabled(can_enable)
        self.offset_enable_check.blockSignals(False)
        if not present:
            self.offset_status_label.setText("Offset: no map acquired.")
            return
        shape = map_info.get("cropped_shape") or []
        created_text = "?"
        created = map_info.get("created_at_s")
        try:
            created_text = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(float(created)))
        except Exception:                            # noqa: BLE001
            pass
        text = (
            f"Offset map {str(map_info.get('map_id', '?'))[:8]} — "
            f"{map_info.get('successful_captures')}/"
            f"{map_info.get('attempted_captures')} captures"
            + (" (partial)" if map_info.get("partial") else "")
            + f", acquired {created_text}"
            + (f", shape {shape[0]}×{shape[1]}"
               if len(shape) == 2 else ""))
        if compatible:
            if effective:
                state_text = "active (corrected)"
            elif enabled:
                state_text = "enabled"
            else:
                state_text = "valid, disabled"
            text += f" — {state_text}"
        else:
            differences = offset.get("differences") or {}
            text += (" — STALE/INCOMPATIBLE: "
                     + ", ".join(sorted(differences)))
        self.offset_status_label.setText(text)

    def _set_acq_mode_combo(self, mode: str) -> None:
        index = self.acq_mode_box.findData(mode)
        self.acq_mode_box.blockSignals(True)
        try:
            if index >= 0:
                self.acq_mode_box.setCurrentIndex(index)
        finally:
            self.acq_mode_box.blockSignals(False)

    def _on_acq_mode_changed(self, *_args) -> None:
        target = self.acq_mode_box.currentData() or "intensity"
        if target == self._acq_mode:
            return
        connected_switch = (
            self._connected and not self._closing and not self._switching
            and not self._offset_acquiring and not self._connecting
            and self._connected_mode is not None
            and target != self._connected_mode)
        if connected_switch:
            try:
                # Validate the target profile before committing the
                # selector transition. Intermediate external-pin input is
                # expected to be invalid; never throw out of a Qt slot.
                self._config_for_mode(target)
            except CameraError as exc:
                current = self._connected_mode or self._acq_mode
                self._set_acq_mode_combo(current)
                message = (
                    f"Cannot switch acquisition mode to {target}: {exc}")
                self._append_log(message)
                self.status_label.setText(message)
                self._update_controls()
                return
        self._acq_mode = target
        self._show_mode_panels()
        self._refresh_pending()
        self._update_controls()
        if connected_switch:
            self._begin_mode_switch()

    def _begin_mode_switch(self) -> None:
        self._pending_acq_switch = self._acq_mode
        self._switching = True
        self._previewing = False
        self._offset_acquiring = False
        self._offset_map = None
        self._offset_status = {}
        self._readback = None
        self._camera_identity = None
        self._applied = None
        self._packets.clear()
        self._clear_frame("Switching acquisition mode…")
        self._update_offset_ui()
        self._update_lockin_readback()
        self._update_controls()
        self.status_label.setText(
            "Switching acquisition mode — releasing the current profile…")
        self._append_log(
            f"Switching acquisition mode to {self._pending_acq_switch}; "
            f"stopping preview and releasing the current profile.")
        self._disconnect_requested.emit(self._generation)

    def _do_acquire_offset(self) -> None:
        if (not self._connected or self._closing or self._switching
                or self._offset_acquiring):
            return
        if self._acq_mode != "lockin" or self._connected_mode != "lockin":
            return
        self._offset_acquiring = True
        self._previewing = False
        self.offset_progress_label.setText("Offset acquisition requested…")
        self._update_controls()
        self._offset_requested.emit(self._generation, 10)

    def _on_offset_progress(self, generation: int, attempted: int,
                            total: int, text: str) -> None:
        if generation != self._generation:
            return
        self.offset_progress_label.setText(
            f"Offset acquisition {attempted}/{total}: {text}")

    def _on_offset_map_ready(self, generation: int, offset_map) -> None:
        if generation != self._generation:
            return
        self._offset_map = offset_map

    def _on_offset_finished(self, generation: int, result: dict) -> None:
        if generation != self._generation:
            return
        self._offset_acquiring = False
        if result.get("preview_resumed"):
            self._previewing = True
        if result.get("ok"):
            text = (
                f"Offset map acquired ({result.get('successes')}/"
                f"{result.get('attempted')} captures"
                + (", partial" if result.get("partial") else "") + ").")
        elif result.get("cancelled"):
            text = "Offset acquisition cancelled."
        else:
            text = (
                "Offset acquisition failed: "
                + str(result.get("error")
                      or f"{result.get('successes')} successful captures; "
                         f"previous map unchanged"))
        self.offset_progress_label.setText(text)
        self._update_controls()
        self._update_offset_ui()
        if isinstance(self._last_packet, LockInPacket):
            self._refresh_display()

    def _on_offset_enable_toggled(self, checked: bool) -> None:
        if (self._closing or self._switching or self._offset_acquiring
                or not self._connected or self._acq_mode != "lockin"):
            return
        self._offset_enable_requested.emit(
            self._generation, bool(checked))

    def _update_controls(self) -> None:
        lockin_fields = (
            self.lockin_freq_spin, self.lockin_sensitivity_spin,
            self.lockin_time_constant_spin, self.lockin_coupling_box,
            self.lockin_burst_frames_spin,
            self.lockin_ref_source_box, self.lockin_trigger_mode_box,
        )
        config_controls = [
            self.connect_btn, self.disconnect_btn, self.start_btn,
            self.stop_btn, self.apply_btn, self.lockin_apply_btn,
            self.mode_box, self.acq_mode_box, self.ip_edit,
            self.freq_spin, self.exposure_spin, *lockin_fields,
            self.lockin_ref_signal_edit, self.lockin_ref_scaler_box,
            self.lockin_ref_deviation_spin,
            self.lockin_trigger_source_edit,
            self.acquire_offset_btn, self.cancel_offset_btn,
            self.offset_enable_check,
            self.load_settings_btn, self.save_settings_btn,
        ]
        if self._closing or self._switching:
            for widget in config_controls:
                widget.setEnabled(False)
            return

        connected = self._connected
        connecting = self._connecting
        lockin = self._acq_mode == "lockin"
        # Draft configuration is editable whenever the page is not locked.
        # Apply itself still requires a connected session: disconnect, fix an
        # invalid External pin, then Connect with the corrected draft.
        draft_editable = not connecting and not self._offset_acquiring
        apply_enabled = connected and not self._offset_acquiring
        self.load_settings_btn.setEnabled(self._settings_actions_allowed())
        self.save_settings_btn.setEnabled(self._settings_actions_allowed())
        # 连接尚未有结果时也不能再发起一次 Connect。
        self.connect_btn.setEnabled(not connected and not connecting)
        self.disconnect_btn.setEnabled(connected)
        self.start_btn.setEnabled(connected and not self._previewing
                                 and not self._offset_acquiring)
        self.stop_btn.setEnabled(
            connected and (self._previewing or self._offset_acquiring))
        self.apply_btn.setEnabled(apply_enabled and not lockin)
        self.lockin_apply_btn.setEnabled(apply_enabled and lockin)
        self.mode_box.setEnabled(not connected and not connecting
                                 and not self._offset_acquiring)
        # Acquisition mode may be changed while connected: the page stops
        # preview, releases the old profile and reconnects after teardown.
        self.acq_mode_box.setEnabled(
            not connecting and not self._offset_acquiring)
        self.ip_edit.setEnabled(not connected and not connecting
                                and not self._offset_acquiring)
        for widget in (self.freq_spin, self.exposure_spin):
            widget.setEnabled(draft_editable and not lockin)
        for widget in lockin_fields:
            widget.setEnabled(draft_editable and lockin)
        self.acquire_offset_btn.setEnabled(apply_enabled and lockin)
        self.cancel_offset_btn.setEnabled(
            connected and self._offset_acquiring)
        self._update_lockin_external_fields()
        self._update_offset_ui()
        # Display controls work with or without a connection.

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _do_connect(self) -> None:
        if self._closing or self._connecting or self._switching:
            return
        connection = self.mode_box.currentData()
        try:
            config = self._current_config()
        except CameraError as exc:
            self._append_log(f"Invalid configuration: {exc}")
            self.status_label.setText(f"Invalid configuration: {exc}")
            return
        self._generation += 1
        self._connecting = True
        self._update_controls()          # 立即锁 Mode / Camera / Connect
        self._packets.clear()
        self._applied = None
        self._connected_mode = None
        self._offset_map = None
        self._offset_status = {}
        self._offset_acquiring = False
        self._camera_identity = None
        self._readback = None
        self._status_revision = None
        self._clear_frame("Connecting…")
        self._update_offset_ui()
        self._update_lockin_readback()
        self.status_label.setText(
            f"Connecting ({connection}, {self._acq_mode})…")
        self._connect_requested.emit(self._generation, connection, config)

    def _do_disconnect(self) -> None:
        if self._closing or self._switching:
            return
        self._previewing = False
        self._disconnect_requested.emit(self._generation)

    def _do_start(self) -> None:
        if (not self._connected or self._closing or self._switching
                or self._offset_acquiring):
            return
        self._previewing = True
        self._start_requested.emit()
        self._update_controls()

    def _do_stop(self) -> None:
        if self._closing or self._switching:
            return
        self._previewing = False
        self._stop_requested.emit()
        self._update_controls()

    def _do_apply(self) -> None:
        if (not self._connected or self._closing or self._switching
                or self._offset_acquiring):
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
        if self._connected_mode is None:
            self._connected_mode = self._acq_mode
        # _applied 不在这里设：后端可能拒绝或重置了配置（重连回到默认
        # 14000 µs）。它由 _on_status 里的 status["config"] 更新。
        self._update_controls()
        self._update_lockin_readback()
        self.status_label.setText("Connected — press Start preview.")

    def _on_connect_failed(self, generation: int) -> None:
        if generation != self._generation:
            return
        self._connecting = False
        self._connected = False
        self._connected_mode = None
        self._offset_acquiring = False
        self._offset_map = None
        self._offset_status = {}
        self._update_offset_ui()
        self._update_lockin_readback()
        self._update_controls()
        self.status_label.setText("Connection failed — see the log.")

    def _on_status(self, generation: int, status: dict) -> None:
        if generation != self._generation:
            return
        state = status.get("state", "")
        mode = status.get("mode")
        # The applied configuration comes from the backend snapshot, not from
        # the spin boxes: what matters is what the hardware accepted.
        config = status.get("config")
        if config:
            if mode == "lockin" or config.get("mode") == "lockin":
                self._applied = LockInConfig(
                    ref_frequency_hz=config["ref_frequency_hz"],
                    sensitivity=config["sensitivity"],
                    time_constant_periods=config["time_constant_periods"],
                    coupling=config["coupling"],
                    burst_frames=config["burst_frames"],
                    reference_source_type=config["reference_source_type"],
                    reference_source_signal=config.get(
                        "reference_source_signal"),
                    reference_frequency_scaler=config[
                        "reference_frequency_scaler"],
                    expected_frequency_deviation=config[
                        "expected_frequency_deviation"],
                    measurement_initiation_mode=config[
                        "measurement_initiation_mode"],
                    measurement_trigger_source=config.get(
                        "measurement_trigger_source"),
                    crop_pixels=config.get("crop_pixels", CROP_PIXELS),
                    ip_address=config.get("ip_address", DEFAULT_DEVICE_NAME),
                )
            else:
                self._applied = IntensityConfig(
                    ref_frequency_hz=config["ref_frequency_hz"],
                    exposure_us=config["exposure_us"],
                    n_periods=config["n_periods"],
                    n_frames=config["n_frames"],
                    ip_address=config.get("ip_address", DEFAULT_DEVICE_NAME),
                )
            self._refresh_pending()

        revision = status.get("session_revision")
        if isinstance(revision, int):
            if (self._status_revision is not None
                    and revision != self._status_revision
                    and self._connected
                    and self._last_packet is not None):
                self._packets.clear()
                self._clear_frame(
                    "Acquisition settings changed — previous burst "
                    "cleared; start preview.")
                self._append_log(
                    "Acquisition settings changed; cached burst cleared "
                    "so a new offset map cannot be applied to old data.")
            self._status_revision = revision

        if "camera_identity" in status:
            self._camera_identity = status.get("camera_identity")
        if "readback" in status:
            self._readback = status.get("readback")
            self._update_lockin_readback()
        if "offset" in status and isinstance(status.get("offset"), dict):
            previous = (self._offset_status
                        if isinstance(self._offset_status, dict) else {})
            new_offset = status["offset"]
            effective_changed = (
                bool(previous.get("effective"))
                != bool(new_offset.get("effective")))
            map_changed = (
                (previous.get("map") or {}).get("map_id")
                != (new_offset.get("map") or {}).get("map_id"))
            self._offset_status = new_offset
            if not new_offset.get("map_present"):
                self._offset_map = None
            self._update_offset_ui()
            if isinstance(self._last_packet, LockInPacket) and (
                    effective_changed
                    or (map_changed and self._offset_map is not None)):
                self._refresh_display()

        if mode in ("intensity", "lockin") and state != "disconnected":
            self._connected_mode = mode

        if state == "error":
            self._connecting = False
            self._previewing = False
            error = status.get("error") or status.get("last_error")
            self.status_label.setText(f"Error: {error}")
            self._update_controls()
        elif state == "disconnected":
            self._connecting = False
            self._connected = False
            self._connected_mode = None
            self._previewing = False
            self._offset_acquiring = False
            self._offset_map = None
            self._offset_status = {}
            self._readback = None
            self._applied = None
            self._refresh_pending()
            self._update_offset_ui()
            self._update_lockin_readback()
            self._update_controls()
            self.status_label.setText("Disconnected")
        elif state == "calibrating":
            self._offset_acquiring = True
            self.status_label.setText("Offset acquisition in progress…")
            self._update_controls()
        elif state == "idle":
            self.status_label.setText(
                "Connected, idle"
                + (" — previewing" if self._previewing else ""))

    def _on_packet(self, generation: int, packet) -> None:
        if generation != self._generation:
            self._worker.gui_ready.set()   # 别让旧连接的包卡住背压
            return           # stale connection
        self._packets.append(packet)
        if isinstance(packet, LockInPacket):
            self.lockin_frame_spin.blockSignals(True)
            self.lockin_frame_spin.setRange(0, max(0, packet.n_frames - 1))
            self.lockin_frame_spin.setValue(max(0, packet.n_frames - 1))
            self.lockin_frame_spin.blockSignals(False)
            self._render_packet(packet)
            image = self._last_display_image
            if image is not None:
                finite = np.asarray(image)[np.isfinite(image)]
                rng = (f"{finite.min():.1f} … {finite.max():.1f}"
                       if finite.size else "all masked")
            else:
                rng = "—"
            self.status_label.setText(
                f"Lock-in burst {packet.burst_id}  {packet.n_frames} frames  "
                f"{packet.shape[1]}×{packet.shape[2]}  [{rng}] a.u.")
        else:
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
        if self._pending_acq_switch is not None:
            self._pending_acq_switch = None
            self._switching = False
            self._connected = False
            self._connected_mode = None
            self._previewing = False
            self._offset_acquiring = False
            self._offset_map = None
            self._offset_status = {}
            self._update_offset_ui()
            self._update_controls()
            self._do_connect()
            return
        self._connected = False
        self._connected_mode = None
        self._previewing = False
        self._offset_acquiring = False
        self._offset_map = None
        self._offset_status = {}
        self._readback = None
        self._camera_identity = None
        self._applied = None
        self._update_offset_ui()
        self._update_lockin_readback()
        self._update_controls()
        self._clear_frame("Disconnected")

    # ------------------------------------------------------------------
    # Teardown
    # ------------------------------------------------------------------
    def _shutdown_worker(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.shutdown()
        self._close_popout_for_teardown()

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
                self._close_popout_for_teardown()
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
    """Lightweight host for the shared :class:`IntensityView`.

    It owns no figure or canvas: the page moves the single view into this
    window and back. Closing this window only returns the view; it never
    touches the camera session.
    """

    def __init__(self, page: HeliotisPage) -> None:
        super().__init__(None)
        self._page = page
        self._allow_close = False
        self.setWindowTitle("Heliotis C4 — intensity (popout)")
        self.setMinimumSize(700, 560)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(10, 10, 10, 10)
        self._layout.setSpacing(8)
        row = QHBoxLayout()
        self.dock_btn = QPushButton("Return to window")
        self.dock_btn.clicked.connect(self._on_dock_clicked)
        row.addStretch(1)
        row.addWidget(self.dock_btn)
        self._layout.addLayout(row)

    def host_view(self, view) -> None:
        self._layout.insertWidget(0, view, stretch=1)

    def _on_dock_clicked(self) -> None:
        self._page._dock_view()

    def closeEvent(self, event) -> None:            # noqa: N802
        page = self._page
        if not self._allow_close and page is not None and page._popout is self:
            if page._closing:
                # Teardown: do not dock back into a closing window.
                self._allow_close = True
            else:
                event.ignore()
                page._dock_view()
                return
        super().closeEvent(event)
