"""Wetlab Laser — Power vs Voltage 的实验窗口。

布局（需求第 2 节）：

  左侧  实验文件、仪器绑定、可修改的扫描/稳定/采样参数、Start/Pause/Stop
  右侧  实时功率与当前电压、进度、Power vs Voltage 曲线、结果表、日志

执行器 ``LaserPowerRunner`` 在后台线程里跑；它不碰 Qt，只通过回调报告，
回调经 Qt 信号排队回主线程 —— 界面在实验期间保持响应。
"""

from __future__ import annotations

import traceback
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

import core.experiments as ex
from core.experiments.laser_power_curve import LaserPowerRunner
from core.experiments.results import ResultWriter
from core.experiments.wetlab_laser import stability_from, sweep_from
from ui.theme import apply_theme
from ui.widgets import DeviceSelector, LogPane


class _Bridge(QObject):
    """把后台执行器的回调送回主线程。"""

    status = Signal(str)
    reading = Signal(object, float, str)
    point = Signal(object)
    finished = Signal(list, str)


class LaserPowerWindow(QWidget):
    def __init__(self, config) -> None:
        super().__init__()
        self.config = config
        self._runner: LaserPowerRunner | None = None
        self._writer: ResultWriter | None = None
        self._rows: list[dict] = []
        self._bridge = _Bridge()
        self._bridge.status.connect(self._on_status)
        self._bridge.reading.connect(self._on_reading)
        self._bridge.point.connect(self._on_point)
        self._bridge.finished.connect(self._on_finished)
        self._build()
        self._load_config_into_form()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        header = QHBoxLayout()
        title = QLabel(self.config.title or "Wetlab Laser")
        title.setStyleSheet("font-size: 16px; font-weight: 700;")
        header.addWidget(title)
        header.addSpacing(12)
        self.mode_label = QLabel("")
        self.mode_label.setStyleSheet(
            "background: #fdf3d8; color: #7a5b00; padding: 2px 8px; "
            "border-radius: 4px; font-size: 11px;")
        header.addWidget(self.mode_label)
        header.addStretch(1)
        save_btn = QPushButton("Save config as…")
        save_btn.clicked.connect(self.save_config)
        header.addWidget(save_btn)
        outer.addLayout(header)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # ---- 左侧 ----
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(8)

        self.daq_selector = DeviceSelector(
            kind="daq",
            hint="Analog output that sets the laser control voltage.")
        self.meter_selector = DeviceSelector(
            kind="pm100d",
            hint="Power meter that reads the optical power.")
        left_layout.addWidget(self.daq_selector)
        left_layout.addWidget(self.meter_selector)

        params = QFrame()
        params.setObjectName("formBox")
        grid = QGridLayout(params)
        grid.setContentsMargins(12, 10, 12, 10)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(5)

        row = 0
        grid.addWidget(QLabel("Voltage points (V)"), row, 0, 1, 3)
        self.voltage_edit = QLineEdit()
        self.voltage_edit.setPlaceholderText("0, 0.9, 0.95, 1.0")
        grid.addWidget(self.voltage_edit, row + 1, 0, 1, 3)
        row += 2

        grid.addWidget(QLabel("Readings per point"), row, 0)
        self.n_spin = QSpinBox()
        self.n_spin.setRange(1, 100000)
        self.n_spin.setValue(200)
        grid.addWidget(self.n_spin, row, 1)
        row += 1

        grid.addWidget(QLabel("Read interval"), row, 0)
        self.interval_spin = QDoubleSpinBox()
        self.interval_spin.setRange(0.0, 10.0)
        self.interval_spin.setDecimals(3)
        self.interval_spin.setSingleStep(0.01)
        grid.addWidget(self.interval_spin, row, 1)
        grid.addWidget(QLabel("s"), row, 2)
        row += 1

        grid.addWidget(QLabel("Stability window"), row, 0)
        self.window_spin = QSpinBox()
        self.window_spin.setRange(2, 10000)
        self.window_spin.setValue(20)
        grid.addWidget(self.window_spin, row, 1)
        grid.addWidget(QLabel("readings"), row, 2)
        row += 1

        grid.addWidget(QLabel("Std tolerance"), row, 0)
        self.std_spin = QDoubleSpinBox()
        self.std_spin.setRange(0.0, 1.0)
        self.std_spin.setDecimals(6)
        self.std_spin.setValue(0.01)
        grid.addWidget(self.std_spin, row, 1)
        row += 1

        grid.addWidget(QLabel("Absolute std"), row, 0)
        self.abs_std_spin = QDoubleSpinBox()
        self.abs_std_spin.setRange(0.0, 1.0)
        self.abs_std_spin.setDecimals(9)
        grid.addWidget(self.abs_std_spin, row, 1)
        grid.addWidget(QLabel("W"), row, 2)
        row += 1

        grid.addWidget(QLabel("Timeout"), row, 0)
        self.timeout_spin = QDoubleSpinBox()
        self.timeout_spin.setRange(0.1, 3600.0)
        self.timeout_spin.setValue(30.0)
        grid.addWidget(self.timeout_spin, row, 1)
        grid.addWidget(QLabel("s"), row, 2)
        row += 1

        self.monitor_cb = QCheckBox("Check stability during sampling")
        self.monitor_cb.setChecked(True)
        grid.addWidget(self.monitor_cb, row, 0, 1, 3)
        row += 1

        left_layout.addWidget(params)
        left_layout.addStretch(1)

        buttons = QHBoxLayout()
        self.start_btn = QPushButton("Start")
        self.start_btn.setObjectName("primary")
        self.start_btn.setFixedWidth(100)
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setFixedWidth(90)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setObjectName("danger")
        self.stop_btn.setFixedWidth(90)
        buttons.addWidget(self.start_btn)
        buttons.addWidget(self.pause_btn)
        buttons.addWidget(self.stop_btn)
        buttons.addStretch(1)
        left_layout.addLayout(buttons)

        splitter.addWidget(left)

        # ---- 右侧 ----
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)

        live = QLabel("Ready")
        live.setObjectName("mirrorish")
        live.setWordWrap(True)
        self.live_label = live
        right_layout.addWidget(live)

        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure
        self.figure = Figure(figsize=(6.4, 3.2), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        right_layout.addWidget(self.canvas, 2)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["#", "Voltage (V)", "Mean (mW)", "SD (mW)", "N", "Status"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch)
        right_layout.addWidget(self.table, 1)

        self.log = LogPane()
        right_layout.addWidget(self.log, 1)

        splitter.addWidget(right)
        splitter.setSizes([420, 700])
        outer.addWidget(splitter, 1)

        self.start_btn.clicked.connect(self.start)
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.stop_btn.clicked.connect(self.stop)
        apply_theme(self)
        self._update_controls()

    # ------------------------------------------------------------------
    def _load_config_into_form(self) -> None:
        self.mode_label.setText(self.config.mode)
        params = self.config.parameters or {}
        sweep = params.get("sweep", {})
        points = sweep.get("voltage_points_v") or []
        self.voltage_edit.setText(", ".join(f"{v:g}" for v in points))
        acquisition = params.get("acquisition", {})
        if "valid_readings_per_point" in acquisition:
            self.n_spin.setValue(int(acquisition["valid_readings_per_point"]))
        if acquisition.get("read_interval_s"):
            self.interval_spin.setValue(
                float(acquisition["read_interval_s"]))
        if "monitor_stability_during_acquisition" in acquisition:
            self.monitor_cb.setChecked(
                bool(acquisition["monitor_stability_during_acquisition"]))
        settling = params.get("settling", {})
        if "window_readings" in settling:
            self.window_spin.setValue(int(settling["window_readings"]))
        if "relative_std_tolerance" in settling:
            self.std_spin.setValue(float(settling["relative_std_tolerance"]))
        if settling.get("absolute_std_tolerance_w") is not None:
            self.abs_std_spin.setValue(
                float(settling["absolute_std_tolerance_w"]))
        if "timeout_s" in settling:
            self.timeout_spin.setValue(float(settling["timeout_s"]))

    # ------------------------------------------------------------------
    def _parse_points(self) -> list[float]:
        text = self.voltage_edit.text().strip()
        if not text:
            raise ValueError("请填至少一个电压点。")
        points = []
        for chunk in text.replace(";", ",").split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            try:
                points.append(float(chunk))
            except ValueError as exc:
                raise ValueError(f"{chunk!r} 不是数字。") from exc
        if not points:
            raise ValueError("请填至少一个电压点。")
        return points

    def _collect_parameters(self) -> dict:
        points = self._parse_points()
        for value in points:
            if value != value or value in (float("inf"), float("-inf")):
                raise ValueError(f"电压点 {value!r} 不是有限数。")
        return {
            "sweep": {"voltage_points_v": points},
            "settling": {
                "minimum_wait_s": 0.0,
                "window_readings": int(self.window_spin.value()),
                "relative_std_tolerance": float(self.std_spin.value()),
                "absolute_std_tolerance_w": (
                    float(self.abs_std_spin.value()) or None),
                "relative_drift_tolerance": float(self.std_spin.value()),
                "absolute_drift_tolerance_w": (
                    float(self.abs_std_spin.value()) or None),
                "consecutive_stable_windows": 1,
                "timeout_s": float(self.timeout_spin.value()),
            },
            "acquisition": {
                "valid_readings_per_point": int(self.n_spin.value()),
                "read_interval_s": (
                    float(self.interval_spin.value()) or None),
                "monitor_stability_during_acquisition":
                    self.monitor_cb.isChecked(),
            },
        }

    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._runner is not None:
            return
        daq = self.daq_selector.device
        meter = self.meter_selector.device
        if daq is None or meter is None:
            QMessageBox.information(
                self, "Not ready",
                "先在这两个 selector 里连接 DAQ 和功率计。")
            return
        try:
            params = self._collect_parameters()
            experiment = ex.get_type(self.config.experiment_type)
            experiment.validate_parameters(params)
        except (ValueError, ex.RegistryError) as exc:
            QMessageBox.warning(self, "Invalid parameters", str(exc))
            return

        directory = self.config.results.get("directory") or str(
            Path.home() / "Documents" / "experiments")
        run_config = self.config.to_dict()
        run_config["parameters"] = params
        try:
            self._writer = ResultWriter.open(directory, run_config)
        except Exception as exc:                     # noqa: BLE001
            QMessageBox.critical(self, "Cannot start", str(exc))
            return

        self.config.parameters = params
        self._rows = []
        self.table.setRowCount(0)
        self.log.append(f"结果目录：{self._writer.paths.directory}")

        runner = LaserPowerRunner(
            daq=daq, meter=meter, writer=self._writer,
            plan=sweep_from(params), stability=stability_from(params),
            on_reading=lambda r, v, ph: self._bridge.reading.emit(r, v, ph),
            on_point=lambda p: self._bridge.point.emit(p),
            on_status=lambda m: self._bridge.status.emit(m),
        )
        self._runner = runner
        self._update_controls()

        import threading

        def work() -> None:
            try:
                results = runner.run()
                self._bridge.finished.emit(results, "")
            except Exception as exc:                 # noqa: BLE001
                self._bridge.finished.emit(
                    [], f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, daemon=True).start()

    def toggle_pause(self) -> None:
        runner = self._runner
        if runner is None:
            return
        if runner.pause.is_set():
            runner.pause.clear()
            self.pause_btn.setText("Pause")
            self._bridge.status.emit("继续")
        else:
            runner.pause.set()
            self.pause_btn.setText("Resume")
            self._bridge.status.emit("暂停（归零并等待恢复）")

    def stop(self) -> None:
        if self._runner is not None:
            self._runner.cancel.set()
            self._runner.pause.clear()
            self.pause_btn.setText("Pause")
            self._bridge.status.emit("停止中…")

    # ------------------------------------------------------------------
    def _on_status(self, message: str) -> None:
        self.log.append(message)
        self.live_label.setText(message)

    def _on_reading(self, reading, voltage, phase: str) -> None:
        if reading.usable:
            from core.pm100d import format_power
            number, unit = format_power(reading.watts)
            self.live_label.setText(
                f"{voltage:g} V  ·  {number} {unit}  ·  {phase}")
        else:
            self.live_label.setText(
                f"{voltage:g} V  ·  读数无效：{reading.error}")

    def _on_point(self, result) -> None:
        self._rows.append(result.as_row())
        row = self.table.rowCount()
        self.table.insertRow(row)
        values = [
            str(result.index),
            f"{result.voltage_v:g}",
            f"{result.mean_power_w * 1e3:.5f}",
            f"{result.sd_power_w * 1e3:.5f}",
            str(result.valid_n),
            result.status,
        ]
        for column, text in enumerate(values):
            self.table.setItem(row, column, QTableWidgetItem(text))
        self._redraw()

    def _on_finished(self, results, error: str) -> None:
        if error:
            self.log.append(f"实验异常：{error}")
            self.live_label.setText(f"失败：{error}")
        else:
            self.live_label.setText(
                f"完成：{len(results)} 个点")
        if self._writer is not None:
            self.log.append(f"结果已保存到 {self._writer.paths.directory}")
            self._writer.close()
            self._writer = None
        self._runner = None
        self.pause_btn.setText("Pause")
        self._update_controls()

    # ------------------------------------------------------------------
    def _redraw(self) -> None:
        self.figure.clear()
        if not self._rows:
            self.canvas.draw_idle()
            return
        ax = self.figure.add_subplot(111)
        good = [r for r in self._rows if r["status"] == "ok"]
        if good:
            xs = [r["voltage_v"] for r in good]
            ys = [r["mean_power_w"] * 1e3 for r in good]
            errs = [r["sd_power_w"] * 1e3 for r in good]
            ax.errorbar(xs, ys, yerr=errs, marker="o", capsize=3,
                        color="#2f6fb0", ecolor="#9bb7d4")
        bad = [r for r in self._rows if r["status"] != "ok"]
        for row in bad:
            ax.axvline(row["voltage_v"], color="#b3261e", linestyle=":",
                       alpha=0.6)
        ax.set_xlabel("Applied AO voltage (V)")
        ax.set_ylabel("Mean power (mW)")
        ax.set_title("Average power vs applied voltage", fontsize=10)
        ax.grid(True, alpha=0.25)
        self.canvas.draw_idle()

    # ------------------------------------------------------------------
    def save_config(self) -> None:
        path, _f = QFileDialog.getSaveFileName(
            self, "Save experiment file", "experiment.experiment.json",
            "Experiment files (*.experiment.json)")
        if not path:
            return
        try:
            self.config.parameters = self._collect_parameters()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid parameters", str(exc))
            return
        self.config.save(path)
        self.log.append(f"配置已保存到 {path}")

    # ------------------------------------------------------------------
    def _update_controls(self) -> None:
        running = self._runner is not None
        self.start_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)
        self.pause_btn.setEnabled(running)

    def cleanup(self) -> None:
        if self._runner is not None:
            self._runner.cancel.set()
            self._runner.pause.clear()
        if self._writer is not None:
            try:
                self._writer.close()
            except Exception:                        # noqa: BLE001
                pass
            self._writer = None
        try:
            self.daq_selector.force_disconnect()
        except Exception:                            # noqa: BLE001
            pass
        try:
            self.meter_selector.force_disconnect()
        except Exception:                            # noqa: BLE001
            pass

    def closeEvent(self, event) -> None:      # noqa: N802
        self.cleanup()
        super().closeEvent(event)
