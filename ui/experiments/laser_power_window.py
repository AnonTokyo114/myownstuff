"""Wetlab Laser — Power vs Voltage 的实验窗口。

布局（需求第 2 节）：

  左侧  实验文件、仪器绑定、可修改的扫描/稳定/采样参数、Start/Pause/Stop
  右侧  实时功率与当前电压、进度、Power vs Voltage 曲线、结果表、日志

执行器 ``LaserPowerRunner`` 在后台线程里跑；它不碰 Qt，只通过回调报告，
回调经 Qt 信号排队回主线程 —— 界面在实验期间保持响应。

界面文本一律英文；注释和 docstring 保持中文。
"""

from __future__ import annotations

import copy
import math
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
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
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

import core.experiments as ex
from core.experiments.laser_power_curve import LaserPowerRunner
from core.experiments.results import ResultWriter
from core.experiments.wetlab_laser import (
    DEFAULT_PARAMETERS, MAX_SWEEP_POINTS, stability_from, sweep_from,
    voltage_points_from,
)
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
        self._cancelled = False
        #: 本次运行的归零结果；每次 Start 重置
        self._exit_zero_state: str | None = None
        self._wavelength_nm: float | None = None
        self._requested_channel: str = ""
        self._requested_wavelength: float | None = None
        self._applied_channel: str | None = None
        self._applied_wavelength: float | None = None
        self._applied_instruments: dict | None = None
        self._run_config: dict | None = None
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

        # ---- 左侧：整体可滚动，参数多时不会被压扁 ----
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

        self._build_parameters(left_layout)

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
        left_layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setWidget(left)
        scroll.setMinimumWidth(430)
        splitter.addWidget(scroll)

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
        self._configure_table()
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch)
        right_layout.addWidget(self.table, 1)

        self.log = LogPane()
        right_layout.addWidget(self.log, 1)

        splitter.addWidget(right)
        splitter.setSizes([440, 700])
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        outer.addWidget(splitter, 1)

        self.start_btn.clicked.connect(self.start)
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.stop_btn.clicked.connect(self.stop)
        apply_theme(self)
        self._update_controls()

    def _build_parameters(self, left_layout) -> None:
        params = QFrame()
        params.setObjectName("formBox")
        grid = QGridLayout(params)
        grid.setContentsMargins(12, 10, 12, 10)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)

        row = 0
        grid.addWidget(QLabel("Voltage sweep"), row, 0)
        self.sweep_mode = QComboBox()
        self.sweep_mode.addItems(["Voltage range", "Explicit points"])
        grid.addWidget(self.sweep_mode, row, 1, 1, 3)
        row += 1
        self.sweep_stack = QStackedWidget()
        range_form = QWidget()
        range_grid = QGridLayout(range_form)
        range_grid.setContentsMargins(0, 0, 0, 0)
        self.sweep_start_edit = QLineEdit()
        self.sweep_stop_edit = QLineEdit()
        self.sweep_step_edit = QLineEdit()
        for index, (label, key, edit) in enumerate((
            ("Start voltage", "start_v", self.sweep_start_edit),
            ("Stop voltage", "stop_v", self.sweep_stop_edit),
            ("Step size", "step_v", self.sweep_step_edit),
        )):
            edit.setText(str(DEFAULT_PARAMETERS["sweep"][key]))
            range_grid.addWidget(QLabel(label), index, 0)
            range_grid.addWidget(edit, index, 1)
            range_grid.addWidget(QLabel("V"), index, 2)
        self.sweep_step_edit.setToolTip(
            "Use a positive step. The scan follows start to stop, including "
            "the stop voltage; the final step may be shorter.")
        self.sweep_stack.addWidget(range_form)
        self.voltage_edit = QLineEdit()
        self.voltage_edit.setPlaceholderText("0, 0.9, 0.95, 1.0")
        self.voltage_edit.setMaxLength(MAX_SWEEP_POINTS * 32)
        points_form = QWidget()
        points_layout = QVBoxLayout(points_form)
        points_layout.setContentsMargins(0, 0, 0, 0)
        points_layout.addWidget(self.voltage_edit)
        points_layout.addStretch(1)
        self.sweep_stack.addWidget(points_form)
        grid.addWidget(self.sweep_stack, row, 0, 1, 4)
        row += 1
        self.sweep_preview = QLabel("")
        self.sweep_preview.setWordWrap(True)
        grid.addWidget(self.sweep_preview, row, 0, 1, 4)
        row += 1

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

        grid.addWidget(QLabel("Abs. std floor"), row, 0)
        self.abs_std_spin = QDoubleSpinBox()
        self.abs_std_spin.setRange(0.0, 1.0)
        self.abs_std_spin.setDecimals(9)
        grid.addWidget(self.abs_std_spin, row, 1)
        grid.addWidget(QLabel("W"), row, 2)
        self.abs_std_none = QCheckBox("unset")
        self.abs_std_none.setToolTip(
            "When checked, the absolute floor is cleared (null) and only the "
            "relative tolerance applies.")
        grid.addWidget(self.abs_std_none, row, 3)
        row += 1

        grid.addWidget(QLabel("Timeout"), row, 0)
        self.timeout_spin = QDoubleSpinBox()
        self.timeout_spin.setRange(0.1, 3600.0)
        self.timeout_spin.setValue(30.0)
        grid.addWidget(self.timeout_spin, row, 1)
        grid.addWidget(QLabel("s"), row, 2)
        row += 1

        grid.addWidget(QLabel("AO channel"), row, 0)
        self.channel_edit = QLineEdit()
        self.channel_edit.setPlaceholderText("Dev1/ao0")
        grid.addWidget(self.channel_edit, row, 1, 1, 2)
        row += 1

        self.monitor_cb = QCheckBox("Check stability during sampling")
        self.monitor_cb.setChecked(True)
        grid.addWidget(self.monitor_cb, row, 0, 1, 4)
        row += 1

        left_layout.addWidget(params)

        self.abs_std_none.toggled.connect(
            lambda on: self.abs_std_spin.setEnabled(not on))
        self.sweep_mode.currentIndexChanged.connect(self._on_sweep_mode_changed)
        for edit in (self.sweep_start_edit, self.sweep_stop_edit,
                     self.sweep_step_edit, self.voltage_edit):
            edit.textChanged.connect(self._update_sweep_preview)

    # ------------------------------------------------------------------
    @staticmethod
    def _role_binding(instruments, role: str) -> dict:
        """Return one role binding; null means unset, non-objects are errors."""
        raw = (instruments or {}).get(role)
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise ValueError(
                f"Instruments binding {role!r} must be a JSON object or "
                f"null, got {type(raw).__name__}.")
        return dict(raw)

    @staticmethod
    def _optional_wavelength(binding: dict) -> float | None:
        value = binding.get("wavelength_nm")
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError(
                "power_meter.wavelength_nm must be a positive number or null.")
        try:
            wavelength = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "power_meter.wavelength_nm must be a positive number or "
                "null.") from exc
        if not math.isfinite(wavelength) or wavelength <= 0:
            raise ValueError(
                "power_meter.wavelength_nm must be a positive number or null.")
        return wavelength

    @staticmethod
    def _device_resource(device) -> str | None:
        """Best available actual resource address, without any device I/O."""
        value = getattr(device, "resource", None)
        if value is not None and str(value).strip():
            return str(value)
        transport = getattr(device, "transport", None)
        if transport is not None:
            for name in ("resource", "address"):
                value = getattr(transport, name, None)
                if value is not None and str(value).strip():
                    return str(value)
            host = getattr(transport, "host", None)
            port = getattr(transport, "port", None)
            if host is not None and port is not None:
                return f"{host}:{port}"
            baud = getattr(transport, "baudrate", None)
            if port is not None and baud is not None:
                return f"{port} @ {baud}"
            if port is not None:
                return str(port)
            description = getattr(transport, "description", None)
            if isinstance(description, str) and description.strip():
                return description
        address = getattr(device, "address", None)
        if address is not None and str(address).strip():
            return str(address)
        return None

    @staticmethod
    def _device_identity(device) -> dict:
        """Cached identity fields only; never query VISA/SCPI here."""
        identity = {}
        for name in ("idn", "sensor_idn"):
            value = getattr(device, name, None)
            if isinstance(value, str) and value.strip():
                identity[name] = value
        describe = getattr(device, "describe", None)
        if callable(describe):
            try:
                text = describe()
            except Exception:                        # noqa: BLE001
                text = None
            if isinstance(text, str) and text.strip():
                identity["identity"] = text
        return identity

    @staticmethod
    def _device_model(device, identity: dict) -> str:
        model = getattr(device, "model", None)
        if isinstance(model, str) and model.strip():
            return model
        idn = identity.get("idn")
        if idn:
            parts = [part.strip() for part in idn.split(",")]
            if len(parts) >= 2 and parts[1]:
                return parts[1]
            return idn
        return type(device).__name__

    def _applied_device_binding(self, device, base) -> dict:
        binding = dict(base) if isinstance(base, dict) else {}
        for key in ("resource", "address", "host", "port", "baudrate",
                    "driver", "model", "identity", "idn", "sensor_idn",
                    "transport"):
            binding.pop(key, None)
        binding["resource"] = self._device_resource(device)
        binding["driver"] = type(device).__name__
        identity = self._device_identity(device)
        binding.update(identity)
        binding["model"] = self._device_model(device, identity)
        return binding

    def _collect_applied_instruments(self, daq, meter, channel,
                                     wavelength) -> dict:
        """Build the applied binding from connected objects (worker thread)."""
        base = ((self._run_config or {}).get("instruments")
                if isinstance(self._run_config, dict) else {})
        instruments = copy.deepcopy(base) if isinstance(base, dict) else {}
        daq_binding = self._applied_device_binding(
            daq, instruments.get("daq"))
        if channel:
            daq_binding["channel"] = str(channel)
        instruments["daq"] = daq_binding
        meter_binding = self._applied_device_binding(
            meter, instruments.get("power_meter"))
        if wavelength is not None:
            meter_binding["wavelength_nm"] = float(wavelength)
        instruments["power_meter"] = meter_binding
        return instruments

    # ------------------------------------------------------------------
    def _load_config_into_form(self) -> None:
        self.mode_label.setText(self.config.mode)
        instruments = self.config.instruments or {}
        daq_binding = self._role_binding(instruments, "daq")
        channel = daq_binding.get("channel")
        if channel:
            self.channel_edit.setText(str(channel))
        meter_binding = self._role_binding(instruments, "power_meter")
        wavelength = self._optional_wavelength(meter_binding)
        if wavelength is not None:
            self._wavelength_nm = wavelength

        params = self.config.parameters or {}
        sweep = params.get("sweep", {})
        for key, edit in (("start_v", self.sweep_start_edit),
                          ("stop_v", self.sweep_stop_edit),
                          ("step_v", self.sweep_step_edit)):
            edit.setText(str(sweep.get(key, DEFAULT_PARAMETERS["sweep"][key])))
        if "voltage_points_v" in sweep:
            self.voltage_edit.setText(", ".join(str(v) for v in sweep["voltage_points_v"]))
            self.sweep_mode.setCurrentIndex(1)
        else:
            self.sweep_mode.setCurrentIndex(0)
        self._update_sweep_preview()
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
        absolute = settling.get("absolute_std_tolerance_w")
        if absolute is None:
            self.abs_std_none.setChecked(True)
        else:
            self.abs_std_spin.setValue(float(absolute))
        if "timeout_s" in settling:
            self.timeout_spin.setValue(float(settling["timeout_s"]))

    # ------------------------------------------------------------------
    def _sweep_from_form(self) -> dict:
        if self.sweep_mode.currentIndex() == 0:
            sweep = {}
            for key, label, edit in (
                ("start_v", "Start voltage", self.sweep_start_edit),
                ("stop_v", "Stop voltage", self.sweep_stop_edit),
                ("step_v", "Step size", self.sweep_step_edit),
            ):
                try:
                    sweep[key] = float(edit.text().strip())
                except ValueError as exc:
                    raise ValueError(f"{label} must be a number.") from exc
            return sweep
        text = self.voltage_edit.text().strip()
        if not text:
            raise ValueError("Enter at least one voltage point.")
        points = []
        for chunk in text.replace(";", ",").split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            try:
                points.append(float(chunk))
            except ValueError as exc:
                raise ValueError(f"{chunk!r} is not a number.") from exc
        if not points:
            raise ValueError("Enter at least one voltage point.")
        return {"voltage_points_v": points}

    def _parse_points(self) -> list[float]:
        return voltage_points_from(self._sweep_from_form())

    def _on_sweep_mode_changed(self, index: int) -> None:
        self.sweep_stack.setCurrentIndex(index)
        if index == 1 and not self.voltage_edit.text().strip():
            try:
                points = voltage_points_from({
                    "start_v": float(self.sweep_start_edit.text()),
                    "stop_v": float(self.sweep_stop_edit.text()),
                    "step_v": float(self.sweep_step_edit.text()),
                })
            except ValueError:
                pass
            else:
                self.voltage_edit.setText(", ".join(str(v) for v in points))
        self._update_sweep_preview()

    def _update_sweep_preview(self, *_args) -> None:
        try:
            points = self._parse_points()
        except ValueError as exc:
            self.sweep_preview.setText(str(exc))
            return
        text = f"{len(points):,} point(s) · {points[0]:g} → {points[-1]:g} V"
        if self.sweep_mode.currentIndex() == 0:
            text += "\nStop included; the final step may be shorter."
        self.sweep_preview.setText(text)

    def _collect_parameters(self) -> dict:
        """把表单里的值合并回**导入的配置**，不凭空重写没编辑的字段。

        原来这里整个重建字典，把 minimum_wait_s 写成 0、连续稳定窗口写成 1、
        漂移容差换成标准差容差 —— 用户没碰过的字段被静默改写。
        现在以 config.parameters 为底，只覆盖表单上真正存在的项。
        """
        import copy

        sweep_values = self._sweep_from_form()
        voltage_points_from(sweep_values)

        merged = copy.deepcopy(self.config.parameters or {})
        sweep = merged.setdefault("sweep", {})
        for key in ("voltage_points_v", "start_v", "stop_v", "step_v"):
            sweep.pop(key, None)
        sweep.update(sweep_values)
        settling = merged.setdefault("settling", {})
        settling["window_readings"] = int(self.window_spin.value())
        settling["relative_std_tolerance"] = float(self.std_spin.value())
        # 绝对容差：勾了 unset 就写成 null，否则写表单值。
        # 0 是**合法值**（表示没有底限），不能被当成"没填"而沿用旧值。
        if self.abs_std_none.isChecked():
            settling["absolute_std_tolerance_w"] = None
        else:
            settling["absolute_std_tolerance_w"] = float(
                self.abs_std_spin.value())
        settling["timeout_s"] = float(self.timeout_spin.value())
        # 用户没在表单里暴露的字段（minimum_wait_s、
        # consecutive_stable_windows、漂移容差）保持导入值不动。

        acquisition = merged.setdefault("acquisition", {})
        acquisition["valid_readings_per_point"] = int(self.n_spin.value())
        acquisition["read_interval_s"] = (
            float(self.interval_spin.value()) or None)
        acquisition["monitor_stability_during_acquisition"] = (
            self.monitor_cb.isChecked())
        return merged

    # ------------------------------------------------------------------
    def _mode_problem(self, daq, meter) -> str | None:
        """模式标记必须和设备实际类型一致。

        placeholder 只是界面上的一个字，不代表没有连真机 —— 反过来也一样。
        真实驱动不能被"模拟模式"悄悄调用，模拟读数也不能被记成硬件结果。
        两个角色都要查，不能只看 DAQ。
        """
        from core.nidaq import PlaceholderDaq
        from core.pm100d import PlaceholderPowerMeter

        daq_simulated = isinstance(daq, PlaceholderDaq)
        meter_simulated = isinstance(meter, PlaceholderPowerMeter)

        if self.config.mode == "placeholder":
            if not (daq_simulated and meter_simulated):
                return ("This run is marked placeholder, but at least one "
                        "selector is bound to a real device. Switch the mode "
                        "to hardware, or select the placeholder device.")
            return None

        # hardware 模式：两个角色都必须是真实驱动
        simulated = []
        if daq_simulated:
            simulated.append("DAQ")
        if meter_simulated:
            simulated.append("power meter")
        if simulated:
            return ("This run is marked hardware, but "
                    + " and ".join(simulated)
                    + " is the placeholder device. A mixed run cannot be "
                      "saved as a hardware measurement — select the real "
                      "instrument or switch the mode to placeholder.")
        return None

    def _range_problem(self, daq, points: list[float]) -> str | None:
        """整条电压计划必须落在 AO 的允许范围内。

        驱动的 clamp 会静默截断越界值 —— 那样"设定 6 V"会被记成 5 V
        并标记成功，实验记录与实际输出不符。
        """
        low = getattr(daq, "V_MIN", None)
        high = getattr(daq, "V_MAX", None)
        if low is None or high is None:
            return None
        bad = [v for v in points if not (low <= v <= high)]
        if bad:
            return (f"These points are outside the AO channel range "
                    f"[{low:g}, {high:g}] V: {bad}. Adjust them and start "
                    f"again.")
        return None

    def _confirm_laser_safety(self, daq, points: list[float]) -> bool:
        """沿用 DAQ 页面已有的激光确认规则，不另起一套。"""
        needs = getattr(daq, "needs_warning", None)
        if not callable(needs):
            return True
        from PySide6.QtWidgets import QMessageBox as _Box

        for voltage in points:
            if not needs(voltage):
                continue
            answer = _Box.warning(
                self, "LASER SAFETY",
                f"The scan will output {voltage:g} V. Make sure the beam "
                f"path is safe before continuing.",
                _Box.StandardButton.Yes | _Box.StandardButton.No,
                _Box.StandardButton.No)
            if answer != _Box.StandardButton.Yes:
                self.log.append(
                    f"Output of {voltage:g} V was cancelled by the user")
                return False
            acknowledge = getattr(daq, "acknowledge_warning", None)
            if callable(acknowledge):
                acknowledge()
            break          # 一次确认覆盖本次会话
        return True

    # ------------------------------------------------------------------
    @staticmethod
    def _prepare_instruments(daq, meter, channel: str,
                             wavelength: float | None) -> str | None:
        """把确认过的通道和波长真正下发；返回错误文本或 None。

        **接收的是普通 Python 值**，不读任何 QWidget —— 这个函数在后台
        线程里跑，工作线程碰控件是未定义行为。表单在主线程冻结后传进来。
        """
        if channel:
            switch = getattr(daq, "switch_channel", None)
            if callable(switch) and getattr(daq, "channel", None) != channel:
                try:
                    switch(channel)
                except Exception as exc:             # noqa: BLE001
                    return str(exc)
        if wavelength is not None:
            setter = getattr(meter, "set_wavelength_nm", None)
            if callable(setter):
                try:
                    setter(wavelength)
                except Exception as exc:             # noqa: BLE001
                    return str(exc)
        return None

    def _effective_instruments_running(self) -> dict:
        """本次运行**实际**使用的绑定（来自后台准备后的读回）。

        只读缓存，**不做任何设备通信** —— 采集期间同一台仪器的 SCPI
        问答必须串行，主线程临时插一次查询会把后台在途的回复清掉。
        """
        if self._applied_instruments is not None:
            return copy.deepcopy(self._applied_instruments)
        if (isinstance(self._run_config, dict)
                and isinstance(self._run_config.get("instruments"), dict)):
            return copy.deepcopy(self._run_config["instruments"])
        return copy.deepcopy(self._requested_instruments())

    def _requested_instruments(self) -> dict:
        """用户此刻在表单里请求的绑定；不查设备。"""
        instruments = dict(self.config.instruments or {})
        channel = self.channel_edit.text().strip()
        if channel:
            daq_binding = self._role_binding(instruments, "daq")
            daq_binding["channel"] = channel
            instruments["daq"] = daq_binding
        if self._wavelength_nm is not None:
            meter_binding = self._role_binding(instruments, "power_meter")
            meter_binding["wavelength_nm"] = float(self._wavelength_nm)
            instruments["power_meter"] = meter_binding
        return instruments

    def _rewrite_config(self) -> str | None:
        """重写 config.json：请求值换成实际生效的绑定。

        **可以在后台线程调用** —— 只碰文件，不碰任何 QWidget 或日志控件。
        返回错误文本或 None。
        """
        if self._writer is None:
            return None
        snapshot = dict(self._run_config or {})
        snapshot["instruments"] = self._effective_instruments_running()
        try:
            self._writer.paths.config.write_text(
                __import__("json").dumps(snapshot, ensure_ascii=False,
                                         indent=2) + "\n",
                encoding="utf-8")
        except Exception as exc:                     # noqa: BLE001
            return f"Could not rewrite config.json: {exc}"
        return None

    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._runner is not None:
            return
        daq = self.daq_selector.device
        meter = self.meter_selector.device
        if daq is None or meter is None:
            QMessageBox.information(
                self, "Not ready",
                "Connect both the DAQ and the power meter first.")
            return
        problem = self._mode_problem(daq, meter)
        if problem is not None:
            QMessageBox.warning(self, "Mode mismatch", problem)
            return
        try:
            params = self._collect_parameters()
            experiment = ex.get_type(self.config.experiment_type)
            experiment.validate_parameters(params)
            plan = self._plan_from_parameters(params)
        except (ValueError, ex.RegistryError) as exc:
            QMessageBox.warning(self, "Invalid parameters", str(exc))
            return
        points = self._plan_voltages(plan)
        problem = self._range_problem(daq, points)
        if problem is not None:
            QMessageBox.warning(self, "Voltage out of range", problem)
            return
        if not self._confirm_laser_safety(daq, points):
            return

        # 每次运行重置本次状态，避免沿用上一轮
        self._exit_zero_state = None
        self._cancelled = False
        self._rows = []
        self.table.setRowCount(0)
        self._redraw()

        # 在主线程冻结表单：后台线程不许读 QWidget
        channel = self.channel_edit.text().strip()
        wavelength = self._wavelength_nm
        self._requested_channel = channel
        self._requested_wavelength = wavelength
        self._applied_channel = None
        self._applied_wavelength = None
        self._applied_instruments = None

        directory = self.config.results.get("directory") or str(
            Path.home() / "Documents" / "experiments")
        run_config = self.config.to_dict()
        run_config["parameters"] = params
        # 初版 config 记**请求值**；准备成功后会被实际值覆盖
        run_config["instruments"] = self._requested_instruments()
        self.config.parameters = params
        self.config.instruments = run_config["instruments"]
        self._run_config = run_config
        try:
            self._writer = self._open_writer(directory, run_config)
        except Exception as exc:                     # noqa: BLE001
            QMessageBox.critical(self, "Cannot start", str(exc))
            return

        self.live_label.setText("Preparing instruments…")
        self.log.append(f"Results directory: {self._writer.paths.directory}")

        runner = self._make_runner(daq, meter, plan, params)
        self._runner = runner
        self._update_controls()

        import threading

        def work() -> None:
            # 准备阶段和正式运行共享同一条退出收尾：
            # 准备失败也要尝试归零，不能因为 return 跳过。
            problem_text: str | None = None
            try:
                problem_text = self._prepare_instruments(
                    daq, meter, channel, wavelength)
            except Exception as exc:                 # noqa: BLE001
                problem_text = f"{type(exc).__name__}: {exc}"
            if problem_text is not None:
                runner.zero_output()                 # 与 run() 的 finally 同一条路径
                self._bridge.finished.emit(
                    [], f"instrument setup failed: {problem_text}")
                return
            # 记录准备后实际生效的绑定，并**立刻**落盘。
            # 等到 finished 才写的话，提前关窗就只剩请求值 ——
            # 已采到的数据会缺少对应的实际设置。
            applied_channel = getattr(daq, "channel", None)
            self._applied_channel = str(applied_channel) if applied_channel else None
            getter = getattr(meter, "wavelength_nm", None)
            if callable(getter):
                try:
                    self._applied_wavelength = float(getter())
                except Exception:                    # noqa: BLE001
                    self._applied_wavelength = None
            self._applied_instruments = self._collect_applied_instruments(
                daq, meter,
                self._applied_channel or channel,
                (self._applied_wavelength
                 if self._applied_wavelength is not None else wavelength))
            warning = self._rewrite_config()
            if warning is not None:
                self._bridge.status.emit(warning)
            try:
                results = runner.run()
                self._bridge.finished.emit(results, "")
            except Exception as exc:                 # noqa: BLE001
                runner.zero_output()
                self._bridge.finished.emit(
                    [], f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, daemon=True).start()

    def _open_writer(self, directory, run_config):
        return ResultWriter.open(directory, run_config)

    def _configure_table(self) -> None:
        """Subclass hook for an experiment with a different result schema."""

    def _plan_from_parameters(self, params):
        return sweep_from(params)

    def _plan_voltages(self, plan) -> list[float]:
        return plan.voltages

    def _make_runner(self, daq, meter, plan, params):
        return LaserPowerRunner(
            daq=daq, meter=meter, writer=self._writer,
            plan=plan, stability=stability_from(params),
            on_reading=lambda r, v, ph: self._bridge.reading.emit(r, v, ph),
            on_point=lambda p: self._bridge.point.emit(p),
            on_status=lambda m: self._bridge.status.emit(m),
        )

    def toggle_pause(self) -> None:
        runner = self._runner
        if runner is None:
            return
        if runner.pause.is_set():
            runner.pause.clear()
            self.pause_btn.setText("Pause")
            self._bridge.status.emit("Resuming")
        else:
            runner.pause.set()
            self.pause_btn.setText("Resume")
            # 只是发出了暂停请求：后台可能还卡在一次 measure() 里，
            # 归零尚未发生。不能在这里宣称 output zeroed。
            self._bridge.status.emit(
                "Pausing… (output zeroed once the read returns)")

    def stop(self) -> None:
        if self._runner is not None:
            self._cancelled = True
            self._runner.cancel.set()
            self._runner.pause.clear()
            self.pause_btn.setText("Pause")
            self._bridge.status.emit("Stopping…")

    # ------------------------------------------------------------------
    def _on_status(self, message: str) -> None:
        self.log.append(message)
        self.live_label.setText(message)
        # 后台确认归零后才把按钮文案改回来
        if message.startswith("Paused:") and self._runner is not None:
            self.pause_btn.setText("Resume")

    def _on_reading(self, reading, voltage, phase: str) -> None:
        if reading.usable:
            from core.pm100d import format_power
            number, unit = format_power(reading.watts)
            self.live_label.setText(
                f"{voltage:g} V  ·  {number} {unit}  ·  {phase}")
        else:
            self.live_label.setText(
                f"{voltage:g} V  ·  invalid reading: {reading.error}")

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
        # **先**取本次运行的归零结果，再构建结束状态。
        # 顺序反了会让显示落后一轮（上一轮失败、这一轮成功却仍报未知）。
        runner = self._runner
        if runner is not None:
            zero_ok = getattr(runner, "exit_zero_ok", None)
            # True = 确认归零；False / None = 未知（不能宣称已归零）
            self._exit_zero_state = (
                None if zero_ok is True else "unknown")
        cancelled = bool(self._cancelled)
        self._cancelled = False

        # 完成数和中断数必须分开：results 里包含被 Stop 打断的那个点，
        # 直接 len(results) 会把"采到一半"算成"已完成"。
        completed = [r for r in results if r.status == "ok"]
        not_ok = [r for r in results if r.status != "ok"]
        if error:
            self.log.append(f"Run failed: {error}")
            text = f"Failed: {error}"
        elif cancelled:
            text = f"Stopped: {len(completed)} completed"
            if not_ok:
                text += f", {len(not_ok)} interrupted"
        elif not_ok:
            text = (f"Finished: {len(completed)} completed, "
                    f"{len(not_ok)} not ok")
        else:
            text = f"Completed: {len(completed)} point(s)"
        if self._exit_zero_state == "unknown":
            text += " · output state UNKNOWN (zero on exit failed)"
        self.live_label.setText(text)

        if self._writer is not None:
            problem = self._rewrite_config()
            if problem is not None:
                self.log.append(problem)
            self.log.append(f"Results saved to {self._writer.paths.directory}")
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
        # 另存只写**请求值**，不做任何设备通信：运行期间主线程插一次
        # SCPI 查询会打断后台在途的问答（丢回复）。
        self.config.instruments = self._requested_instruments()
        self.config.save(path)
        self.log.append(f"Config saved to {path}")

    # ------------------------------------------------------------------
    def _update_controls(self) -> None:
        running = self._runner is not None
        self.start_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)
        self.pause_btn.setEnabled(running)
        # 运行中锁定参数与设备：执行器用的是 Start 时的快照，
        # 现在改值不会生效；断开还会打断正在进行的采集。
        for widget in (self.sweep_mode, self.sweep_start_edit,
                       self.sweep_stop_edit, self.sweep_step_edit,
                       self.voltage_edit, self.n_spin, self.interval_spin,
                       self.window_spin, self.std_spin, self.abs_std_spin,
                       self.abs_std_none, self.timeout_spin, self.monitor_cb,
                       self.channel_edit):
            widget.setEnabled(not running)
        for selector in (self.daq_selector, self.meter_selector):
            lock = getattr(selector, "set_locked", None)
            if callable(lock):
                lock(running)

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
