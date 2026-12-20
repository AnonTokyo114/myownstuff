"""Target-power experiment using the existing device/worker/window lifecycle."""
from __future__ import annotations

import copy
import math

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QFormLayout, QFrame,
    QLabel, QLineEdit, QPushButton, QTableWidgetItem, QWidget,
)

from core.experiments.laser_calibration import CALIBRATION_ID, SEGMENTS, predicted_power, setting_for_power
from core.experiments.laser_power_trim import (
    DEFAULT_PARAMETERS, LaserPowerTrimRunner, PowerTrimWriter, plan_from,
)
from ui.experiments.laser_power_window import LaserPowerWindow

# Text fields preserve exact JSON values; backend validation rejects invalid
# inputs instead of silently clamping imported settings to a spinbox range.
_FIELDS = (
    ("rest_period_s", "Initial rest (s)"),
    ("rest_after_trim_s", "Rest after correction (s)"),
    ("readings_per_pass", "Readings per iteration"),
    ("read_interval_s", "Read interval (s)"),
    ("relative_power_tolerance", "Target tolerance (fraction; 0.01 = 1%)"),
    ("absolute_power_tolerance_w", "Target tolerance floor (W)"),
    ("relative_std_tolerance", "Maximum relative SD (fraction)"),
    ("absolute_std_tolerance_w", "SD floor (W)"),
    ("relative_drift_tolerance", "Maximum relative drift (fraction)"),
    ("absolute_drift_tolerance_w", "Drift floor (W)"),
    ("gain", "Correction gain (0 < gain <= 1)"),
    ("max_iterations", "Maximum iterations"),
    ("max_voltage_step_v", "Maximum correction step (V)"),
    ("max_voltage_trim_v", "Window around fit voltage (±V)"),
    ("min_voltage_v", "Minimum operating voltage (V)"),
    ("max_voltage_v", "Maximum operating voltage (V)"),
    ("timeout_s", "Timeout per target (s)"),
)


class LaserPowerTrimWindow(LaserPowerWindow):
    iteration_ready = Signal(object)

    def __init__(self, config):
        self._close_when_finished = False
        super().__init__(config)
        self.iteration_ready.connect(self._on_iteration)

    def _build_parameters(self, left_layout):
        box = QFrame()
        box.setObjectName("formBox")
        form = QFormLayout(box)
        note = QLabel("Fit → rest → read PM100D → adjust voltage.\n"
                      "Stop, Pause and completion attempt 0 V.\n"
                      "All powers are in W; the fit is an initial estimate.")
        note.setWordWrap(True)
        form.addRow(note)
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["placeholder", "hardware"])
        self.mode_combo.setCurrentText(self.config.mode)
        self.mode_combo.currentTextChanged.connect(self._set_mode)
        form.addRow("Mode", self.mode_combo)
        self.targets_edit = QLineEdit()
        self.targets_edit.setPlaceholderText("1.0, 2.0")
        form.addRow("Target power(s), W", self.targets_edit)
        self.parameter_edits = {}
        advanced = QWidget()
        advanced_form = QFormLayout(advanced)
        common = {"rest_period_s", "rest_after_trim_s", "readings_per_pass",
                  "read_interval_s", "relative_power_tolerance",
                  "absolute_power_tolerance_w"}
        for name, label in _FIELDS:
            edit = QLineEdit(str(DEFAULT_PARAMETERS[name]))
            self.parameter_edits[name] = edit
            (form if name in common else advanced_form).addRow(label, edit)
        self.channel_edit = QLineEdit()
        self.channel_edit.setPlaceholderText("Dev1/ao0")
        self.wavelength_edit = QLineEdit("532.0")
        form.addRow("AO channel", self.channel_edit)
        form.addRow("Meter wavelength (nm)", self.wavelength_edit)
        advanced_toggle = QPushButton("Advanced settings")
        advanced_toggle.setCheckable(True)
        advanced_toggle.toggled.connect(advanced.setVisible)
        advanced.setVisible(False)
        form.addRow(advanced_toggle)
        form.addRow(advanced)
        self._parameter_widgets = [self.mode_combo, self.targets_edit,
                                   self.channel_edit, self.wavelength_edit,
                                   *self.parameter_edits.values()]
        left_layout.addWidget(box)

    def _set_mode(self, mode):
        self.config.mode = mode
        self.mode_label.setText(mode)

    def _load_config_into_form(self):
        self.mode_label.setText(self.config.mode)
        values = dict(DEFAULT_PARAMETERS)
        values.update(self.config.parameters)
        self.targets_edit.setText(", ".join(str(p) for p in values["targets_w"]))
        for name, _label in _FIELDS:
            self.parameter_edits[name].setText(str(values[name]))
        instruments = self.config.instruments or {}
        channel = self._role_binding(instruments, "daq").get("channel")
        if channel:
            self.channel_edit.setText(str(channel))
        meter_binding = self._role_binding(instruments, "power_meter")
        wavelength = self._optional_wavelength(meter_binding)
        if wavelength is None:
            wavelength = 532.0
        self._wavelength_nm = float(wavelength)
        self.wavelength_edit.setText(str(wavelength))

    def _collect_parameters(self):
        values = copy.deepcopy(self.config.parameters)
        values.setdefault("calibration_id", CALIBRATION_ID)
        try:
            values["targets_w"] = [float(p.strip())
                                   for p in self.targets_edit.text().split(",")]
            for name, _label in _FIELDS:
                text = self.parameter_edits[name].text().strip()
                values[name] = int(text) if name in ("readings_per_pass", "max_iterations") else float(text)
            wavelength = float(self.wavelength_edit.text())
            if not math.isfinite(wavelength) or wavelength <= 0:
                raise ValueError("Meter wavelength must be positive and finite.")
            plan_from(values)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid power-trim settings: {exc}") from exc
        self._wavelength_nm = wavelength
        return values

    def _plan_from_parameters(self, params):
        return plan_from(params)

    def _plan_voltages(self, plan):
        # Confirm the full reachable range before starting, not just the fit.
        return [v for p in plan.targets_w
                for v in (setting_for_power(p).voltage_v, *plan.voltage_bounds(p))]

    def _open_writer(self, directory, run_config):
        run_config["calibration"] = {"id": CALIBRATION_ID, "segments": SEGMENTS,
                                     "power_unit": "W", "voltage_unit": "V"}
        return PowerTrimWriter.open(directory, run_config)

    def _make_runner(self, daq, meter, plan, params):
        from core.pm100d import PlaceholderPowerMeter
        if isinstance(meter, PlaceholderPowerMeter):
            meter.set_simulation_curve(predicted_power)
        return LaserPowerTrimRunner(
            daq=daq, meter=meter, writer=self._writer, plan=plan,
            on_reading=self._bridge.reading.emit,
            on_point=self._bridge.point.emit, on_status=self._bridge.status.emit,
            on_iteration=self.iteration_ready.emit)

    def _configure_table(self):
        self.table.setColumnCount(10)
        self.table.setHorizontalHeaderLabels([
            "Target #", "Attempt", "Iteration", "Target (W)", "AO (V)",
            "Mean (W)", "SD (W)", "Error (%)", "N", "Status"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)

    def _on_point(self, result):
        self.log.append(f"Target {result.index}: {result.status} — {result.message}")

    def _on_iteration(self, result):
        self._rows.append(result.as_row())
        row = self.table.rowCount()
        self.table.insertRow(row)
        values = [str(result.index), str(result.restarts), str(result.iteration),
                  f"{result.target_power_w:.6g}", f"{result.voltage_v:.9g}",
                  f"{result.mean_power_w:.9g}", f"{result.sd_power_w:.6g}",
                  f"{100*result.error_w/result.target_power_w:+.4g}",
                  str(result.valid_n), result.status]
        for column, text in enumerate(values):
            self.table.setItem(row, column, QTableWidgetItem(text))
        self._redraw()

    def _redraw(self):
        self.figure.clear()
        rows = [r for r in self._rows if r["valid_n"] > 0 and math.isfinite(r["mean_power_w"])]
        if rows:
            ax = self.figure.add_subplot(111)
            x = list(range(1, len(rows)+1))
            ax.errorbar(x, [r["mean_power_w"] for r in rows],
                        yerr=[r["sd_power_w"] for r in rows], marker="o", capsize=3,
                        label="Measured mean ± SD")
            ax.plot(x, [r["target_power_w"] for r in rows], "--", label="Target")
            ax.set_xlabel("Measurement batch")
            ax.set_ylabel("Power (W)")
            ax.grid(True, alpha=.25)
            ax.legend()
        self.canvas.draw_idle()

    def _update_controls(self):
        running = self._runner is not None
        self.start_btn.setEnabled(not running)
        self.pause_btn.setEnabled(running)
        self.stop_btn.setEnabled(running)
        for widget in self._parameter_widgets:
            widget.setEnabled(not running)
        for selector in (self.daq_selector, self.meter_selector):
            selector.set_locked(running)

    def _on_finished(self, results, error):
        super()._on_finished(results, error)
        if self._close_when_finished:
            self.close()

    def closeEvent(self, event):  # noqa: N802
        # Keep the writer and device objects alive until worker cleanup finishes.
        # Closing a window must not close its CSV beneath a running query.
        if self._runner is not None:
            self._close_when_finished = True
            self.stop()
            event.ignore()
            return
        super().closeEvent(event)
