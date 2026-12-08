"""Tektronix AFG3102 的双通道控制面板。

一个窗口管 CH1、CH2，共用一个连接区和日志。所有 VISA I/O 都在后台
线程里，Qt 主线程只更新控件。

几条刻意的行为：

  * **连接不自动复位、不自动开输出**。接手时是什么样就是什么样。
  * **Apply 只设置和回读，不打开输出**。开输出是单独的动作。
  * **请求值和回读值分开显示**。一次成功的 ``write()`` 不等于仪器
    已经接受了整组参数。
  * **不适用于当前波形的参数会禁用**：DC / Noise / Pulse 没有相位。
  * **All Outputs OFF 是独立按钮**，且会作废在途的旧任务。
"""

from __future__ import annotations

from PySide6.QtCore import QItemSelectionModel, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.afg3102 import (
    HIGH_Z,
    USER_SLOTS,
    WAVEFORM_LABELS,
    AfgError,
    ChannelState,
    define_pulse_sequence,
    define_rect_pulse,
    define_sine,
    define_sine_noise,
    define_step,
    normalise_waveform,
)
from core.afg_waveform import (
    DEFAULT_PHASE,
    DEFAULT_TIME_UNIT,
    MAX_POINTS,
    MIN_POINTS,
    PERIODIC_MODES,
    TIME_UNITS,
    Recipe,
    Segment,
    WaveformError,
    build,
    default_recipe,
)
from ui.theme import apply_theme
from ui.widgets import DeviceSelector, LogPane
from ui.workers import DeviceTaskSession

#: 波形里没有相位概念的几种
NO_PHASE_WAVEFORMS = ("DC", "PRN", "PULS")


class _ChannelPanel(QFrame):
    """一个通道的参数区。只发信号，不做 I/O。"""

    def __init__(self, channel: int, owner: "Afg3102Page") -> None:
        super().__init__()
        self.setObjectName("formBox")
        self.channel = channel
        self._owner = owner
        self._build()

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(6)

        head = QHBoxLayout()
        title = QLabel(f"CH{self.channel}")
        title.setStyleSheet("font-size: 14px; font-weight: 700;")
        head.addWidget(title)
        head.addStretch(1)
        self.output_label = QLabel("—")
        self.output_label.setStyleSheet("color: #5b6470;")
        head.addWidget(self.output_label)
        outer.addLayout(head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(5)
        row = 0

        grid.addWidget(QLabel("Waveform"), row, 0)
        self.waveform_box = QComboBox()
        for label, mnemonic in WAVEFORM_LABELS.items():
            self.waveform_box.addItem(label, mnemonic)
        # 已上传的用户波形也要能显示和保留：否则选择 USER1 之后
        # 面板仍显示 Sine，Apply 会把仪器改回 SIN。
        for slot in USER_SLOTS:
            self.waveform_box.addItem(f"USER{slot}", f"USER{slot}")
        grid.addWidget(self.waveform_box, row, 1, 1, 3)
        row += 1

        grid.addWidget(QLabel("Frequency"), row, 0)
        self.freq_spin = QDoubleSpinBox()
        self.freq_spin.setRange(1e-6, 1e9)
        self.freq_spin.setDecimals(6)
        self.freq_spin.setValue(1000.0)
        grid.addWidget(self.freq_spin, row, 1)
        grid.addWidget(QLabel("Hz"), row, 2)
        row += 1

        grid.addWidget(QLabel("Amplitude"), row, 0)
        self.amp_spin = QDoubleSpinBox()
        self.amp_spin.setRange(0.0, 20.0)
        self.amp_spin.setDecimals(4)
        self.amp_spin.setValue(1.0)
        grid.addWidget(self.amp_spin, row, 1)
        grid.addWidget(QLabel("Vpp"), row, 2)
        row += 1

        grid.addWidget(QLabel("Offset"), row, 0)
        self.offset_spin = QDoubleSpinBox()
        self.offset_spin.setRange(-20.0, 20.0)
        self.offset_spin.setDecimals(4)
        grid.addWidget(self.offset_spin, row, 1)
        grid.addWidget(QLabel("V"), row, 2)
        row += 1

        grid.addWidget(QLabel("Phase"), row, 0)
        self.phase_spin = QDoubleSpinBox()
        self.phase_spin.setRange(-360.0, 360.0)
        self.phase_spin.setDecimals(2)
        grid.addWidget(self.phase_spin, row, 1)
        grid.addWidget(QLabel("deg"), row, 2)
        row += 1

        grid.addWidget(QLabel("Load"), row, 0)
        self.load_box = QComboBox()
        self.load_box.addItem("50 Ω", 50.0)
        self.load_box.addItem("High Z", "highz")
        self.load_box.addItem("Custom…", "custom")
        grid.addWidget(self.load_box, row, 1)
        self.load_spin = QDoubleSpinBox()
        self.load_spin.setRange(1.0, 10000.0)
        self.load_spin.setDecimals(1)
        self.load_spin.setValue(50.0)
        self.load_spin.setVisible(False)
        grid.addWidget(self.load_spin, row, 2)
        grid.addWidget(QLabel("Ω"), row, 3)
        row += 1

        outer.addLayout(grid)

        buttons = QHBoxLayout()
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.setObjectName("primary")
        self.read_btn = QPushButton("Read back")
        self.on_btn = QPushButton("Output ON")
        self.off_btn = QPushButton("Output OFF")
        self.off_btn.setObjectName("danger")
        for button in (self.apply_btn, self.read_btn, self.on_btn,
                       self.off_btn):
            buttons.addWidget(button)
        outer.addLayout(buttons)

        self.status = QLabel("Not connected")
        self.status.setWordWrap(True)
        self.status.setObjectName("pageSubtitle")
        outer.addWidget(self.status)

        self.waveform_box.currentIndexChanged.connect(self._update_phase_state)
        self.load_box.currentIndexChanged.connect(self._update_load_state)
        self._update_phase_state()
        self._update_load_state()

    # ------------------------------------------------------------------
    def _update_phase_state(self) -> None:
        mnemonic = self.waveform()
        self.phase_spin.setEnabled(
            mnemonic not in NO_PHASE_WAVEFORMS
            and not mnemonic.startswith("USER"))

    def _update_load_state(self) -> None:
        self.load_spin.setVisible(self.load_box.currentData() == "custom")

    # ------------------------------------------------------------------
    def waveform(self) -> str:
        return self.waveform_box.currentData()

    def load_value(self) -> float | None:
        data = self.load_box.currentData()
        if data == "highz":
            return HIGH_Z
        if data == "custom":
            return float(self.load_spin.value())
        return float(data)

    def state(self) -> ChannelState:
        """表单里的**请求值**（不是回读值）。"""
        return ChannelState(
            channel=self.channel,
            waveform=self.waveform(),
            frequency_hz=float(self.freq_spin.value()),
            amplitude_vpp=float(self.amp_spin.value()),
            offset_v=float(self.offset_spin.value()),
            load_ohm=self.load_value(),
            phase_deg=float(self.phase_spin.value()),
        )

    def mark_output_unknown(self) -> None:
        """输出状态无法确认时用它，**不要**沿用上一次的 ON/OFF。

        失败路径里如果读不到状态却保留旧标签，界面会说 Output OFF 而
        实际仍在输出。
        """
        self.output_label.setText("Output UNKNOWN")
        self.output_label.setStyleSheet(
            "color: #b4530a; font-weight: 700;")

    def show_state(self, state: ChannelState) -> None:
        """把**回读值**填回控件。"""
        index = self.waveform_box.findData(state.waveform)
        if index >= 0:
            self.waveform_box.setCurrentIndex(index)
        self.freq_spin.setValue(state.frequency_hz)
        self.amp_spin.setValue(state.amplitude_vpp)
        self.offset_spin.setValue(state.offset_v)
        self.phase_spin.setValue(state.phase_deg)
        if state.load_ohm is None:
            self.load_box.setCurrentIndex(self.load_box.findData("highz"))
        elif abs(state.load_ohm - 50.0) < 1e-9:
            self.load_box.setCurrentIndex(self.load_box.findData(50.0))
        else:
            self.load_box.setCurrentIndex(
                self.load_box.findData("custom"))
            self.load_spin.setValue(state.load_ohm)
        self.output_label.setText(
            "Output ON" if state.output_on else "Output OFF")
        self.output_label.setStyleSheet(
            "color: #1a7f37;" if state.output_on else "color: #5b6470;")
        self._update_phase_state()
        self._update_load_state()

    def show_unreadable(self) -> None:
        self.status.setText("Could not read this channel")


class _PeriodicParams(QFrame):
    """选中周期段时展开的参数面板（Low/High/Cycles/Phase，Square 加 Duty）。"""

    changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("formBox")
        grid = QGridLayout(self)
        grid.setContentsMargins(10, 8, 10, 8)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)

        grid.addWidget(QLabel("Low (V)"), 0, 0)
        self.low_spin = QDoubleSpinBox()
        self.low_spin.setRange(-100.0, 100.0)
        self.low_spin.setDecimals(6)
        grid.addWidget(self.low_spin, 0, 1)

        grid.addWidget(QLabel("High (V)"), 0, 2)
        self.high_spin = QDoubleSpinBox()
        self.high_spin.setRange(-100.0, 100.0)
        self.high_spin.setDecimals(6)
        self.high_spin.setValue(1.0)
        grid.addWidget(self.high_spin, 0, 3)

        grid.addWidget(QLabel("Cycles"), 1, 0)
        self.cycles_spin = QSpinBox()
        self.cycles_spin.setRange(1, 10000)
        self.cycles_spin.setValue(1)
        grid.addWidget(self.cycles_spin, 1, 1)

        grid.addWidget(QLabel("Phase (deg)"), 1, 2)
        self.phase_spin = QDoubleSpinBox()
        self.phase_spin.setRange(-3600.0, 3600.0)
        self.phase_spin.setDecimals(2)
        grid.addWidget(self.phase_spin, 1, 3)

        self.duty_label = QLabel("Duty (%)")
        grid.addWidget(self.duty_label, 2, 0)
        self.duty_spin = QDoubleSpinBox()
        self.duty_spin.setRange(0.1, 99.9)
        self.duty_spin.setDecimals(2)
        self.duty_spin.setValue(50.0)
        grid.addWidget(self.duty_spin, 2, 1)

        self.hint = QLabel("")
        self.hint.setObjectName("pageSubtitle")
        self.hint.setWordWrap(True)
        grid.addWidget(self.hint, 3, 0, 1, 4)

        for widget in (self.low_spin, self.high_spin, self.cycles_spin,
                       self.phase_spin, self.duty_spin):
            widget.valueChanged.connect(lambda *_a: self.changed.emit())

    # ------------------------------------------------------------------
    def show_segment(self, segment: Segment | None) -> None:
        if segment is None or not segment.is_periodic:
            self.setVisible(False)
            return
        self.setVisible(True)
        for widget in (self.low_spin, self.high_spin, self.cycles_spin,
                       self.phase_spin):
            widget.blockSignals(True)
        self.duty_spin.blockSignals(True)
        try:
            self.low_spin.setValue(float(segment.low_v))
            self.high_spin.setValue(float(segment.high_v))
            self.cycles_spin.setValue(int(segment.cycles))
            self.phase_spin.setValue(float(segment.phase_deg))
            self.duty_spin.setValue(float(segment.duty) * 100.0)
        finally:
            for widget in (self.low_spin, self.high_spin, self.cycles_spin,
                           self.phase_spin):
                widget.blockSignals(False)
            self.duty_spin.blockSignals(False)
        is_square = segment.mode == "square"
        self.duty_label.setVisible(is_square)
        self.duty_spin.setVisible(is_square)
        self._update_hint(segment.mode)

    def _update_hint(self, mode: str) -> None:
        if mode == "sine":
            self.hint.setText(
                "Sine starts at the mid level for 0°, at Low for −90° and at "
                "High for +90°. Phase is inside the segment, not on the "
                "channel.")
        elif mode == "square":
            self.hint.setText(
                "Square starts High at 0°; the High interval is [0, duty) of "
                "each cycle. Duty between 0 % and 100 % — use Hold for a "
                "constant level.")
        else:
            self.hint.setText(
                "Triangle is symmetric: 0° starts at Low, 180° at High.")

    # ------------------------------------------------------------------
    def values(self) -> dict:
        return {
            "low_v": float(self.low_spin.value()),
            "high_v": float(self.high_spin.value()),
            "cycles": int(self.cycles_spin.value()),
            "phase_deg": float(self.phase_spin.value()),
            "duty": float(self.duty_spin.value()) / 100.0,
        }


class _WaveformPanel(QFrame):
    """任意波形：模板、分段编辑、预览与上传。只发信号，不做 I/O。"""

    #: 上传进度。后台线程只能 emit，不能直接改控件。
    progress = Signal(str)

    def __init__(self, owner: "Afg3102Page") -> None:
        super().__init__()
        self.setObjectName("formBox")
        self._owner = owner
        #: 模板 / CSV / NPY 路径的样本（只表达形状）
        self._samples = None
        #: Custom 路径构建好的波形（带绝对电压标定）
        self._built = None
        #: 草稿是否已修改 —— 修改后旧上传不能冒充当前内容
        self._draft_dirty = True
        #: 已验证的上传快照：(设备 id, 槽, 草稿签名)。
        #: **只有上传成功才写它** —— Build preview 不写。
        self._uploaded = None
        #: 最近一次校验失败的说明。非 None 时草稿处于**非法状态**，
        #: 任何构建/上传/应用都会被拒绝，直到输入改正确。
        self._draft_error = None
        self._build()
        self.progress.connect(self.status.setText)
        self._load_default_segments()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(6)

        title = QLabel("Arbitrary waveform")
        title.setStyleSheet("font-size: 13px; font-weight: 700;")
        outer.addWidget(title)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(5)
        row = 0

        grid.addWidget(QLabel("Template"), row, 0)
        self.template_box = QComboBox()
        for label, key in (
            ("Sine", "sine"),
            ("Sine + noise", "sine_noise"),
            ("Repeat ramp", "step"),
            ("Rectangular pulse", "rect_pulse"),
            ("Custom / Piecewise", "custom"),
        ):
            self.template_box.addItem(label, key)
        grid.addWidget(self.template_box, row, 1, 1, 3)
        row += 1

        grid.addWidget(QLabel("Points"), row, 0)
        self.points_spin = QSpinBox()
        self.points_spin.setRange(MIN_POINTS, MAX_POINTS)
        self.points_spin.setValue(1000)
        grid.addWidget(self.points_spin, row, 1)
        grid.addWidget(QLabel("per period"), row, 2, 1, 2)
        row += 1

        grid.addWidget(QLabel("Time unit"), row, 0)
        self.unit_box = QComboBox()
        for label, key in (("ns", "ns"), ("µs", "us"),
                           ("ms", "ms"), ("s", "s")):
            self.unit_box.addItem(label, key)
        self.unit_box.setCurrentIndex(self.unit_box.findData("us"))
        grid.addWidget(self.unit_box, row, 1)
        self.unit_hint = QLabel("display only; stored in seconds")
        self.unit_hint.setObjectName("pageSubtitle")
        grid.addWidget(self.unit_hint, row, 2, 1, 2)
        row += 1

        grid.addWidget(QLabel("Target USER slot"), row, 0)
        self.slot_box = QComboBox()
        for slot in USER_SLOTS:
            self.slot_box.addItem(f"USER{slot}", slot)
        grid.addWidget(self.slot_box, row, 1)
        row += 1

        outer.addLayout(grid)

        # ---- 分段表格（仅 Custom）----
        self.segment_box = QWidget()
        segment_layout = QVBoxLayout(self.segment_box)
        segment_layout.setContentsMargins(0, 0, 0, 0)
        segment_layout.setSpacing(4)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            ["Duration", "Start (V)", "End (V)", "Mode"])
        self.table.verticalHeader().setVisible(True)
        self.table.setMinimumHeight(150)
        self.table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch)
        segment_layout.addWidget(self.table)

        segment_buttons = QHBoxLayout()
        self.add_seg_btn = QPushButton("Add segment")
        self.remove_seg_btn = QPushButton("Remove selected")
        self.up_seg_btn = QPushButton("Move up")
        self.down_seg_btn = QPushButton("Move down")
        for button in (self.add_seg_btn, self.remove_seg_btn,
                       self.up_seg_btn, self.down_seg_btn):
            segment_buttons.addWidget(button)
        segment_buttons.addStretch(1)
        segment_layout.addLayout(segment_buttons)

        self._params = _PeriodicParams()
        self._params.setVisible(False)
        self._params.changed.connect(self._on_params_changed)
        segment_layout.addWidget(self._params)

        self.segment_summary = QLabel("—")
        self.segment_summary.setWordWrap(True)
        self.segment_summary.setObjectName("pageSubtitle")
        segment_layout.addWidget(self.segment_summary)

        outer.addWidget(self.segment_box)

        buttons = QHBoxLayout()
        self.build_btn = QPushButton("Build preview")
        self.import_btn = QPushButton("Import CSV/NPY…")
        self.save_btn = QPushButton("Save waveform…")
        self.load_btn = QPushButton("Load waveform…")
        self.upload_btn = QPushButton("Upload")
        self.upload_btn.setObjectName("primary")
        self.select_btn = QPushButton("Use on CH")
        self.cancel_btn = QPushButton("Cancel")
        for button in (self.build_btn, self.import_btn, self.save_btn,
                       self.load_btn, self.upload_btn, self.select_btn,
                       self.cancel_btn):
            buttons.addWidget(button)
        outer.addLayout(buttons)

        target_row = QHBoxLayout()
        self.channel_box = QComboBox()
        self.channel_box.addItem("CH1", 1)
        self.channel_box.addItem("CH2", 2)
        target_row.addWidget(self.channel_box)
        self.auto_output_box = QCheckBox(
            "Turn output ON after a successful apply")
        self.auto_output_box.setToolTip(
            "Only after the waveform, frequency, amplitude, offset and load "
            "are all applied and read back. A failed apply leaves the "
            "output off.")
        target_row.addWidget(self.auto_output_box)
        target_row.addStretch(1)
        outer.addLayout(target_row)

        self.status = QLabel("No waveform loaded")
        self.status.setWordWrap(True)
        self.status.setObjectName("pageSubtitle")
        outer.addWidget(self.status)

        preview_grid = QGridLayout()
        preview_grid.setHorizontalSpacing(8)
        preview_grid.addWidget(QLabel("Preview"), 0, 0)
        self.preview_label = QLabel("—")
        self.preview_label.setWordWrap(True)
        self.preview_label.setObjectName("pageSubtitle")
        preview_grid.addWidget(self.preview_label, 0, 1, 1, 3)
        outer.addLayout(preview_grid)

        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure
        self.figure = Figure(figsize=(5.2, 1.8), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setMinimumHeight(160)
        outer.addWidget(self.canvas)

        # ---- 接线 ----
        self.template_box.currentIndexChanged.connect(self._on_template_changed)
        self.points_spin.valueChanged.connect(self._on_points_changed)
        self.unit_box.currentIndexChanged.connect(self._refresh_table_units)
        self.table.itemChanged.connect(self._on_table_edited)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.add_seg_btn.clicked.connect(self.add_segment)
        self.remove_seg_btn.clicked.connect(self.remove_segment)
        self.up_seg_btn.clicked.connect(lambda: self.move_segment(-1))
        self.down_seg_btn.clicked.connect(lambda: self.move_segment(+1))
        self.build_btn.clicked.connect(self.build_preview)
        self.import_btn.clicked.connect(self.import_file)
        self.save_btn.clicked.connect(self.save_waveform)
        self.load_btn.clicked.connect(self.load_waveform)
        self.upload_btn.clicked.connect(self.upload)
        self.select_btn.clicked.connect(self.use_on_channel)
        self.cancel_btn.clicked.connect(self.cancel)
        self.slot_box.currentIndexChanged.connect(self._on_slot_changed)

        self._apply_mode_visibility()

    # ------------------------------------------------------------------
    # 时间单位
    # ------------------------------------------------------------------
    def time_unit(self) -> str:
        return self.unit_box.currentData() or DEFAULT_TIME_UNIT

    def unit_scale(self) -> float:
        return TIME_UNITS[self.time_unit()]

    # ------------------------------------------------------------------
    # 分段表格
    # ------------------------------------------------------------------
    def _load_default_segments(self) -> None:
        self._recipe = default_recipe()
        self._sync_table_from_recipe()

    def _sync_table_from_recipe(self) -> None:
        """把 recipe 填进表格（会切到 CurrentUnit 显示）。

        重建之后必须刷新参数面板：重建时信号被屏蔽，选中行的
        ``itemSelectionChanged`` 不会触发，面板会继续显示上一份配置
        的 Phase/Duty，随后一次 Cycles 编辑就会把旧值写进新波形。
        """
        scale = self.unit_scale()
        selected = sorted({index.row()
                           for index in self.table.selectedIndexes()})
        self.table.blockSignals(True)
        try:
            self.table.setRowCount(len(self._recipe.segments))
            for row, segment in enumerate(self._recipe.segments):
                self._put(row, 0, self._SHOW.format(segment.duration_s / scale))
                if segment.is_periodic:
                    # 周期段的 Start/End 是**只读边界值**：起点是 t=0⁺，
                    # 终点是结束前的左极限。不能把它们当成 Low/High。
                    self._put_ro(row, 1, self._SHOW.format(segment.start_voltage()))
                    self._put_ro(row, 2, self._SHOW.format(segment.end_voltage()))
                else:
                    self._put(row, 1, self._SHOW.format(segment.start_v))
                    self._put(row, 2, self._SHOW.format(segment.end_v))
                mode = QComboBox()
                for label, key in (("Hold", "hold"),
                                   ("Linear ramp", "ramp"),
                                   ("Square", "square"),
                                   ("Triangle", "triangle"),
                                   ("Sine", "sine")):
                    mode.addItem(label, key)
                mode.setCurrentIndex(mode.findData(segment.mode))
                mode.currentIndexChanged.connect(self._on_table_edited)
                self.table.setCellWidget(row, 3, mode)
        finally:
            self.table.blockSignals(False)

        # 恢复之前的选中，然后无条件刷新一次参数面板。
        # 用 selection model 的 Select|Rows **累加**：selectRow() 每次
        # 都会替换掉之前的选择，多行选中切个时间单位就只剩最后一行了。
        self.table.blockSignals(True)
        try:
            model = self.table.selectionModel()
            if model is not None and selected:
                model.clearSelection()
                flags = (QItemSelectionModel.SelectionFlag.Select
                         | QItemSelectionModel.SelectionFlag.Rows)
                for row in selected:
                    if row < self.table.rowCount():
                        model.select(self.table.model().index(row, 0), flags)
        finally:
            self.table.blockSignals(False)
        self._on_selection_changed()

    def _put(self, row: int, column: int, text: str) -> None:
        item = QTableWidgetItem(text)
        self.table.setItem(row, column, item)

    def _sync_boundary_cells(self, row: int) -> None:
        """更新某一行的只读 Start/End 边界值（不重建整张表）。"""
        segment = self._recipe.segments[row]
        if not segment.is_periodic:
            return
        self.table.blockSignals(True)
        try:
            for column, value in ((1, segment.start_voltage()),
                                  (2, segment.end_voltage())):
                item = self.table.item(row, column)
                if item is not None:
                    item.setText(self._SHOW.format(value))
        finally:
            self.table.blockSignals(False)

    def _put_ro(self, row: int, column: int, text: str) -> None:
        item = QTableWidgetItem(text)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        self.table.setItem(row, column, item)

    def _mode_at(self, row: int) -> str:
        widget = self.table.cellWidget(row, 3)
        return widget.currentData() if isinstance(widget, QComboBox) else "hold"

    def _refresh_table_units(self) -> None:
        """只改显示：从 recipe 重新格式化，物理值不变。

        **不能**标记草稿已修改 —— 切 µs→ms 不改变任何电压或时长，
        已经成功的上传依然对应这份波形。
        """
        self._recipe.display_time_unit = self.time_unit()
        self._sync_table_from_recipe()

    def _on_selection_changed(self) -> None:
        """选中行变化时，把该周期段的参数展开到面板。"""
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        segment = None
        if len(rows) == 1 and 0 <= rows[0] < len(self._recipe.segments):
            segment = self._recipe.segments[rows[0]]
        self._params.show_segment(segment)

    def _on_params_changed(self) -> None:
        """参数面板改动 —— 写回**当前这一行**，然后标记草稿已修改。"""
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        if len(rows) != 1 or rows[0] >= len(self._recipe.segments):
            return
        row = rows[0]
        segment = self._recipe.segments[row]
        if not segment.is_periodic:
            return
        params = self._params.values()
        try:
            self._recipe.segments[row] = Segment(
                duration_s=segment.duration_s, mode=segment.mode,
                low_v=params["low_v"], high_v=params["high_v"],
                cycles=params["cycles"], phase_deg=params["phase_deg"],
                duty=params["duty"] if segment.mode == "square" else 0.5,
            )
        except WaveformError as exc:
            # **保持非法状态**：不仅失效旧上传，还要让后续 Preview /
            # Upload / Use 全部拒绝，直到参数改对。
            self._draft_error = str(exc)
            self._mark_dirty()
            self.status.setText(f"Draft error: {exc}")
            return
        # 这一行现在合法了 —— 清掉可能残留的旧错误
        self._draft_error = None
        self._sync_boundary_cells(row)
        self._mark_dirty()

    def _on_table_edited(self, *_args) -> None:
        self._sync_hold_end()
        try:
            self._recipe = self.recipe_from_table(revalidate=True)
        except WaveformError as exc:
            # 时长/电平填了非数字之类：失效并保持非法状态
            self._draft_error = str(exc)
            self._mark_dirty()
            self.status.setText(f"Draft error: {exc}")
            return
        self._draft_error = None
        self._refresh_row_properties()
        self._mark_dirty()

    def _refresh_row_properties(self) -> None:
        """按每行的 mode 刷新 Start/End 的可编辑性和边界显示。

        切换 Mode 之后如果不同步，会出现"切成 Sine 了但边界还能编辑"
        或"切回 Ramp 了却还是只读"。
        """
        self.table.blockSignals(True)
        try:
            for row, segment in enumerate(self._recipe.segments):
                for column in (1, 2):
                    item = self.table.item(row, column)
                    if item is None:
                        continue
                    editable = not segment.is_periodic
                    flags = item.flags()
                    if editable:
                        item.setFlags(flags | Qt.ItemFlag.ItemIsEditable)
                    else:
                        item.setFlags(flags & ~Qt.ItemFlag.ItemIsEditable)
                if segment.is_periodic:
                    for column, value in ((1, segment.start_voltage()),
                                          (2, segment.end_voltage())):
                        item = self.table.item(row, column)
                        if item is not None:
                            item.setText(self._SHOW.format(value))
        finally:
            self.table.blockSignals(False)
        self._on_selection_changed()

    def _sync_hold_end(self) -> None:
        """Hold 段的 End 始终等于 Start。

        不这样做的话，把 Start 从 1 改成 2、End 还是 1，普通的电平编辑
        就会变成非法的 Hold。
        """
        self.table.blockSignals(True)
        try:
            for row in range(self.table.rowCount()):
                if self._mode_at(row) != "hold":
                    continue
                start = self.table.item(row, 1)
                end = self.table.item(row, 2)
                if start is None or end is None:
                    continue
                if end.text() != start.text():
                    end.setText(start.text())
        finally:
            self.table.blockSignals(False)

    def _on_points_changed(self, value: int) -> None:
        self._recipe.points = int(value)
        self._mark_dirty()

    def _on_template_changed(self, _index: int) -> None:
        self._apply_mode_visibility()
        self._mark_dirty()

    def _on_slot_changed(self, _index: int) -> None:
        # 换槽等于换目标：旧上传不能算数
        self._mark_dirty()

    def _apply_mode_visibility(self) -> None:
        custom = self.is_custom()
        self.segment_box.setVisible(custom)
        self.unit_box.setVisible(custom)
        self.unit_hint.setVisible(custom)
        self.save_btn.setVisible(custom)
        self.load_btn.setVisible(custom)
        self.import_btn.setVisible(not custom)
        if custom:
            self.select_btn.setToolTip(
                "Select USER and apply waveform settings")
        else:
            self.select_btn.setToolTip("")

    def is_custom(self) -> bool:
        return self.template_box.currentData() == "custom"

    # ------------------------------------------------------------------
    # 草稿
    # ------------------------------------------------------------------
    def _mark_dirty(self) -> None:
        """任何影响物理波形的修改都要让旧上传失效。"""
        self._draft_dirty = True
        self._built = None
        self._uploaded = None
        self.status.setText("Draft changed — upload again before using on a "
                            "channel.")
        self.segment_summary.setText("—")

    def recipe_from_table(self, revalidate: bool = False) -> "Recipe":
        """从表格读出一份 recipe。任何一项不合法都抛 WaveformError。

        ``revalidate=False``（默认，给 Preview/Upload/Use 用）时，只要
        上次编辑留下未修正的错误就直接拒绝，避免静默退回旧参数。

        ``revalidate=True`` 只给**编辑回调**用：它们本来就该重新校验
        当前输入，成功后才能把 ``_draft_error`` 清掉。否则输入改对了也
        永远解不开。
        """
        if self._draft_error is not None and not revalidate:
            raise WaveformError(
                f"The draft has an uncorrected error: {self._draft_error}")
        scale = self.unit_scale()
        segments = []
        for row in range(self.table.rowCount()):
            try:
                duration = float(self.table.item(row, 0).text())
                start = float(self.table.item(row, 1).text())
                end = float(self.table.item(row, 2).text())
            except (AttributeError, ValueError) as exc:
                raise WaveformError(
                    f"Segment {row + 1}: duration and voltages must be "
                    f"numbers.") from exc
            mode = self._mode_at(row)
            if mode in PERIODIC_MODES:
                # **每段参数独立**：从 _recipe 里这一行取值，而不是从
                # 共享的参数面板读 —— 否则选中哪一行，其他周期段都会
                # 被改成那一行的 Cycles/Phase。
                existing = (self._recipe.segments[row]
                            if row < len(self._recipe.segments) else None)
                if (existing is not None and existing.is_periodic
                        and existing.mode == mode):
                    low = float(existing.low_v)
                    high = float(existing.high_v)
                    cycles = int(existing.cycles)
                    phase = float(existing.phase_deg)
                    duty = float(existing.duty)
                else:
                    # 刚切到周期模式：用该模式的默认值
                    low, high, cycles, duty = 0.0, 1.0, 1, 0.5
                    phase = DEFAULT_PHASE[mode]
                segments.append(Segment(
                    duration_s=duration * scale, mode=mode,
                    low_v=low, high_v=high, cycles=cycles,
                    phase_deg=phase,
                    duty=duty if mode == "square" else 0.5,
                ))
            else:
                segments.append(Segment(
                    duration_s=duration * scale,
                    start_v=start,
                    end_v=end,
                    mode=mode,
                ))
        return Recipe(points=int(self.points_spin.value()),
                      segments=segments,
                      display_time_unit=self.time_unit())

    # ------------------------------------------------------------------
    # 段编辑
    # ------------------------------------------------------------------
    def add_segment(self) -> None:
        recipe = self._safe_recipe()
        if recipe is None:
            return
        last = recipe.segments[-1]
        # 周期段的 end_v 是 None —— 要取它的**边界电压**（结束前左极限）
        level = last.end_voltage() if last.is_periodic else float(last.end_v)
        recipe.segments.append(Segment(
            duration_s=last.duration_s, start_v=level,
            end_v=level, mode="hold"))
        self._recipe = recipe
        self._sync_table_from_recipe()
        self._mark_dirty()

    def remove_segment(self) -> None:
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        if not rows:
            self.status.setText("Select a row to remove.")
            return
        recipe = self._safe_recipe()
        if recipe is None:
            return
        # 一次删完会留下空表，而 Recipe 不接受空表 —— 编辑器就再也
        # 加不回第一段了。这里直接拒绝"删空"。
        if len(recipe.segments) - len(rows) < 1:
            self.status.setText(
                "A waveform needs at least one segment; deselect at least "
                "one row before removing.")
            return
        for row in reversed(rows):
            del recipe.segments[row]
        self._recipe = recipe
        self._sync_table_from_recipe()
        self._mark_dirty()

    def move_segment(self, delta: int) -> None:
        rows = sorted({index.row() for index in self.table.selectedIndexes()})
        if len(rows) != 1:
            self.status.setText("Select exactly one row to move.")
            return
        row = rows[0]
        target = row + delta
        recipe = self._safe_recipe()
        if recipe is None:
            return
        if not (0 <= target < len(recipe.segments)):
            return
        recipe.segments[row], recipe.segments[target] = (
            recipe.segments[target], recipe.segments[row])
        self._recipe = recipe
        self._sync_table_from_recipe()
        self.table.selectRow(target)
        self._mark_dirty()

    def _safe_recipe(self) -> "Recipe | None":
        try:
            return self.recipe_from_table()
        except WaveformError as exc:
            self.status.setText(f"Draft error: {exc}")
            return None

    # ------------------------------------------------------------------
    # 构建与预览
    # ------------------------------------------------------------------
    def samples(self):
        return self._samples

    def built(self):
        return self._built

    def build_preview(self) -> None:
        if self.is_custom():
            self._build_custom()
            return
        key = self.template_box.currentData()
        points = int(self.points_spin.value())
        try:
            if key == "sine":
                self._samples = define_sine(points)
            elif key == "sine_noise":
                self._samples = define_sine_noise(points)
            elif key == "step":
                self._samples = define_step(points)
            elif key == "rect_pulse":
                self._samples = define_rect_pulse(points)
            else:
                raise ValueError(f"Unknown template {key!r}")
            self._built = None
            self._describe()
        except ValueError as exc:
            self.status.setText(str(exc))
            self._samples = None
            self._built = None

    def _build_custom(self) -> None:
        try:
            recipe = self.recipe_from_table()
            built = build(recipe)
        except WaveformError as exc:
            self.status.setText(str(exc))
            self._built = None
            self.segment_summary.setText("—")
            self.figure.clear()
            self.canvas.draw_idle()
            return
        self._recipe = recipe
        self._built = built
        self._samples = None
        # Build preview **不**改变上传状态：预览只是本地计算，
        # 槽里可能还是上一份数据。
        self.segment_summary.setText("\n".join(built.summary_lines()))
        self.status.setText(
            f"Preview built: {built.points} points. Upload to write it into "
            f"USER{self.slot_box.currentData()}.")
        self.preview_label.setText(self._custom_preview_text(built))
        self._draw_custom(built)

    def _custom_preview_text(self, built) -> str:
        text = (f"{built.points} pts · T={built.period_s * 1e6:.6g} µs · "
                f"f={built.frequency_hz:.6g} Hz · "
                f"Vpp={built.vpp_v:g} V · Offset={built.offset_v:g} V")
        if abs(built.wrap_jump_v) > 1e-9:
            text += f" · period boundary jumps {built.wrap_jump_v:+g} V"
        return text

    def _draw_custom(self, built) -> None:
        import numpy as np
        self.figure.clear()
        ax = self.figure.add_subplot(111)
        t = np.arange(built.points) * built.dt_s * 1e6
        ax.plot(t, built.voltages, linewidth=1.0, color="#2f6fb0")
        # 段边界用竖线标出
        for boundary in built.boundaries[1:-1]:
            ax.axvline(boundary * built.dt_s * 1e6, color="#9bb7d4",
                       linestyle=":", linewidth=0.8)
        ax.set_xlabel("Time (µs)")
        ax.set_ylabel("V")
        ax.set_title("One period (absolute volts)", fontsize=9)
        ax.tick_params(labelsize=7)
        ax.grid(True, alpha=0.25)
        self.canvas.draw_idle()

    def _describe(self) -> None:
        wave = normalise_waveform(self._samples)
        key = self.template_box.currentData()
        text = (f"{wave.points} points, peak {wave.peak:.4g}, "
                f"DAC {min(wave.dac)}..{max(wave.dac)}")
        if key == "step":
            text += (" · one period; the ramp restarts every period, "
                     "this is not a single step")
        self.status.setText(text)
        self.preview_label.setText(text)
        self._redraw()

    def _redraw(self) -> None:
        self.figure.clear()
        if self._samples is None:
            self.canvas.draw_idle()
            return
        import numpy as np
        ax = self.figure.add_subplot(111)
        ax.plot(np.asarray(self._samples, dtype=float), linewidth=1.0,
                color="#2f6fb0")
        ax.set_title("One period (normalised to peak)", fontsize=9)
        ax.tick_params(labelsize=7)
        ax.grid(True, alpha=0.25)
        self.canvas.draw_idle()

    def import_file(self) -> None:
        """导入一维 CSV / NPY。两列「时间、电压」会被拒绝而不是打平。"""
        path, _f = QFileDialog.getOpenFileName(
            self, "Import waveform", "",
            "Waveform data (*.csv *.npy);;All files (*)")
        if not path:
            return
        try:
            import numpy as np
            if path.lower().endswith(".npy"):
                data = np.load(path)
            else:
                data = np.loadtxt(path, delimiter=",")
            array = np.asarray(data, dtype=float)
            if array.ndim != 1:
                raise ValueError(
                    f"{array.shape} is not a single-column waveform. Export "
                    f"just the voltage column (or a .npy of shape (N,)) and "
                    f"import that.")
            normalise_waveform(array)
        except Exception as exc:                     # noqa: BLE001
            self.status.setText(f"Import failed: {exc}")
            self._samples = None
            self._built = None
            return
        self._samples = array
        self._built = None
        self._draft_dirty = False
        self.status.setText(
            f"Imported {array.size} points from {Path(path).name}")
        self._describe()

    # ------------------------------------------------------------------
    #: 签名的量化位数。时间用秒，12 位小数足够分辨到 1 ps；
    #: 电压同理。**必须量化**：文件里的 0.0001 s 经 µs 换算再读回会
    #: 变成 9.999999999999999e-5，精确比较会把同一份波形判成"已修改"。
    _SIG_DIGITS = 12
    #: 表格里数值的显示格式。15 位有效数字能完整往返 100000.00001 µs
    #: 这种值；用 .10g 会把它显示成 100000，重载后误判草稿已修改。
    _SHOW = "{:.15g}"

    @classmethod
    def _q(cls, value) -> float:
        return round(float(value), cls._SIG_DIGITS)

    @classmethod
    def _signature(cls, recipe) -> tuple:
        """草稿的物理内容指纹（与显示单位无关）。

        周期段必须把 Low/High/Cycles/Phase/Duty 都算进去 —— 只签
        duration/start/end/mode 会让"改了 Cycles 但没改时长"的草稿
        看起来像同一份波形。
        """
        parts = [recipe.points]
        for segment in recipe.segments:
            if segment.is_periodic:
                parts.append((
                    cls._q(segment.duration_s), segment.mode,
                    cls._q(segment.low_v), cls._q(segment.high_v),
                    int(segment.cycles), cls._q(segment.phase_deg),
                    cls._q(segment.duty),
                ))
            else:
                parts.append((
                    cls._q(segment.duration_s), segment.mode,
                    cls._q(segment.start_v), cls._q(segment.end_v),
                ))
        return tuple(parts)

    def mark_uploaded(self, device, slot: int, built=None) -> None:
        """上传成功后调用：记下**实际发送的那份快照**。

        ``built`` 是上传时构建的波形。如果上传期间用户改了参数，用当前
        ``_recipe`` 签名会把新草稿错误地标成"已上传"；只有记下真正发出去
        的那一份才安全。
        """
        recipe = built.recipe if built is not None else self._recipe
        self._uploaded = (id(device), int(slot), self._signature(recipe))
        self._draft_dirty = False
        self.status.setText(f"Uploaded to USER{slot}. Output is unchanged — "
                            f"use «Use on CH» then Output ON when ready.")

    def use_blocked_reason(self, device, slot: int) -> str | None:
        """检查是否可以把槽里的数据应用到通道；None 表示可以。"""
        if self._uploaded is None:
            return ("Upload this waveform first. A preview is not an "
                    "upload — the slot may still hold older data.")
        device_id, uploaded_slot, signature = self._uploaded
        if device_id != id(device):
            return ("The uploaded waveform went to a different device. "
                    "Upload again on this one.")
        if uploaded_slot != int(slot):
            return (f"The uploaded waveform is in USER{uploaded_slot}, "
                    f"not USER{slot}. Upload to the selected slot first.")
        if signature != self._signature(self._recipe):
            return ("The draft changed since the last upload. Upload again "
                    "before applying it.")
        return None

    # ------------------------------------------------------------------
    def mark_draft_dirty(self) -> None:
        """外部（重连、换设备）触发的失效。"""
        self._mark_dirty()

    # ------------------------------------------------------------------
    def upload(self) -> None:
        if self.is_custom():
            # Upload 内部重新构建当前草稿，不要求先点 Build preview
            try:
                recipe = self.recipe_from_table()
                built = build(recipe)
            except WaveformError as exc:
                self._mark_dirty()
                self.status.setText(f"Cannot upload this draft: {exc}")
                return
            slot = int(self.slot_box.currentData())
            self._owner.upload_built(built, slot, self)
            return
        if self._samples is None:
            self.status.setText("Build or import a waveform first")
            return
        slot = int(self.slot_box.currentData())
        self._owner.upload_waveform(self._samples, slot, self)

    def use_on_channel(self) -> None:
        slot = int(self.slot_box.currentData())
        channel = int(self.channel_box.currentData())
        if self.is_custom():
            reason = self.use_blocked_reason(self._owner.device, slot)
            if reason is not None:
                self.status.setText(reason)
                return
            try:
                built = self._built
                if built is None:
                    built = build(self.recipe_from_table())
            except WaveformError as exc:
                # 草稿里有非法值时，Use 必须报错而不是抛出去
                self._mark_dirty()
                self.status.setText(f"Cannot use this draft: {exc}")
                return
            self._owner.apply_built(
                channel, slot, built, self,
                turn_on=bool(self.auto_output_box.isChecked()))
            return
        if self._samples is None:
            self.status.setText("Build or import a waveform first")
            return
        self._owner.select_user_waveform(
            channel, slot, self,
            turn_on=bool(self.auto_output_box.isChecked()))

    def cancel(self) -> None:
        self._owner.cancel_operations()

    # ------------------------------------------------------------------
    # 保存 / 加载
    # ------------------------------------------------------------------
    def save_waveform(self) -> None:
        try:
            recipe = self.recipe_from_table()
        except WaveformError as exc:
            self.status.setText(f"Nothing to save: {exc}")
            return
        path, _f = QFileDialog.getSaveFileName(
            self, "Save waveform", "waveform.afg3102.json",
            "AFG3102 waveform (*.json)")
        if not path:
            return
        try:
            recipe.save(path)
        except Exception as exc:                     # noqa: BLE001
            self.status.setText(f"Could not save: {exc}")
            return
        self.status.setText(f"Saved {len(recipe.segments)} segments to "
                            f"{path}")

    def load_waveform(self) -> None:
        path, _f = QFileDialog.getOpenFileName(
            self, "Load waveform", "", "AFG3102 waveform (*.json);;All files (*)")
        if not path:
            return
        try:
            recipe = Recipe.load(path)
            build(recipe)          # 先完整校验，失败不替换草稿
        except WaveformError as exc:
            self.status.setText(f"Could not load: {exc}")
            return
        self._recipe = recipe
        # 加载的是一份**已经整体校验过**的配置，旧的编辑错误作废
        self._draft_error = None
        self.points_spin.blockSignals(True)
        self.points_spin.setValue(recipe.points)
        self.points_spin.blockSignals(False)
        index = self.unit_box.findData(recipe.display_time_unit)
        if index >= 0:
            self.unit_box.blockSignals(True)
            self.unit_box.setCurrentIndex(index)
            self.unit_box.blockSignals(False)
        self._sync_table_from_recipe()
        self._draft_dirty = True
        self._built = None
        self.status.setText(f"Loaded {len(recipe.segments)} segments; "
                            f"upload before using it on a channel.")

    # ------------------------------------------------------------------
    def set_busy(self, busy: bool) -> None:
        for button in (self.build_btn, self.import_btn, self.save_btn,
                       self.load_btn, self.upload_btn, self.select_btn,
                       self.add_seg_btn, self.remove_seg_btn,
                       self.up_seg_btn, self.down_seg_btn):
            button.setEnabled(not busy)
        # Cancel 在忙的时候也要能点：它至少能作废回调、让界面恢复可用。
        self.cancel_btn.setEnabled(True)
        for widget in (self.template_box, self.points_spin, self.slot_box,
                       self.channel_box, self.unit_box, self.table,
                       self._params, self.auto_output_box):
            widget.setEnabled(not busy)


class Afg3102Page(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self._session = 0
        self._busy = False
        #: 忙碌期间排队的关断请求。用集合合并，且**全关优先** ——
        #: 先点 All Outputs OFF 再点 CH1 OFF，不能退化成只关 CH1。
        self._pending_all_off = False
        self._pending_channels: set[int] = set()
        self._tasks = DeviceTaskSession(self)
        self._build()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(8)

        title = QLabel("Tektronix AFG3102")
        title.setStyleSheet("font-size: 17px; font-weight: 700;")
        outer.addWidget(title)

        subtitle = QLabel(
            "Dual-channel function generator over VISA. Amplitude is Vpp; "
            "Load is the value used for amplitude/offset maths, not the "
            "physical 50 Ω output impedance.")
        subtitle.setStyleSheet("color: #5b6470;")
        subtitle.setWordWrap(True)
        outer.addWidget(subtitle)

        self.selector = DeviceSelector(
            kind="afg3102",
            hint="Choose 'Placeholder device' to try the whole flow without "
                 "hardware.",
        )
        self.selector.connected.connect(self._on_connected)
        self.selector.disconnected.connect(self._on_disconnected)
        self.selector.failed.connect(self._on_failed)
        self.selector.log.connect(self._log)
        outer.addWidget(self.selector)

        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(10)
        self.panels = {1: _ChannelPanel(1, self), 2: _ChannelPanel(2, self)}
        for channel, panel in self.panels.items():
            body_layout.addWidget(panel)
            panel.apply_btn.clicked.connect(
                lambda _=False, c=channel: self.apply_channel(c))
            panel.read_btn.clicked.connect(
                lambda _=False, c=channel: self.read_channel(c))
            panel.on_btn.clicked.connect(
                lambda _=False, c=channel: self.set_output(c, True))
            panel.off_btn.clicked.connect(
                lambda _=False, c=channel: self.set_output(c, False))

        # 通道和波形放进**同一个**滚动区：否则波形面板会把通道区
        # 挤成只剩标题行。
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(10)
        content_layout.addWidget(body)
        self.waveform_panel = _WaveformPanel(self)
        content_layout.addWidget(self.waveform_panel)
        content_layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        global_row = QHBoxLayout()
        self.all_off_btn = QPushButton("All Outputs OFF")
        self.all_off_btn.setObjectName("danger")
        self.all_off_btn.setFixedWidth(170)
        self.identify_label = QLabel("Not connected")
        self.identify_label.setObjectName("pageSubtitle")
        global_row.addWidget(self.all_off_btn)
        global_row.addSpacing(10)
        global_row.addWidget(self.identify_label, 1)
        outer.addLayout(global_row)

        self.log = LogPane()
        outer.addWidget(self.log, 1)

        self.all_off_btn.clicked.connect(self.all_outputs_off)
        apply_theme(self)
        self._update_controls()

    # ------------------------------------------------------------------
    @property
    def device(self):
        return self.selector.device

    def _on_connected(self, device) -> None:
        self._session += 1
        # 换设备 / 重连：本地上传有效性作废
        if hasattr(self, "waveform_panel"):
            self.waveform_panel.mark_draft_dirty()
        self._busy = False
        self.identify_label.setText(device.describe())
        self._log(f"Connected: {device.describe()}")
        self._update_controls()
        self.refresh_all()

    def _on_disconnected(self) -> None:
        self._session += 1
        self._busy = False
        self.identify_label.setText("Not connected")
        for panel in self.panels.values():
            panel.status.setText("Not connected")
        self._update_controls()

    def _on_failed(self, message: str) -> None:
        self._log(f"Connection failed: {message}")
        self.identify_label.setText(f"Connection failed: {message}")

    # ------------------------------------------------------------------
    def _submit(self, action, *, on_done=None, label: str = "") -> None:
        """把一个设备操作提交到后台。"""
        device = self.device
        if device is None:
            self._log("Connect to the AFG first")
            return
        if self._busy:
            self._log("Busy, try again in a moment")
            return
        self._busy = True
        self._update_controls()
        if label:
            self.identify_label.setText(label)

        def done(value) -> None:
            if on_done is not None:
                on_done(value)
            self._finish_operation()

        def failed(message: str) -> None:
            self._log(f"Operation failed: {message}")
            self.identify_label.setText(f"Failed: {message}")
            self._finish_operation()

        self._tasks.submit(action, on_done=done, on_failed=failed)

    # ------------------------------------------------------------------
    def refresh_all(self) -> None:
        device = self.device
        if device is None:
            return

        def work():
            return {c: device.read_channel_state(c) for c in (1, 2)}

        def done(states) -> None:
            for channel, state in states.items():
                self.panels[channel].show_state(state)
            self.identify_label.setText(device.describe())

        self._submit(work, on_done=done, label="Reading state…")

    def read_channel(self, channel: int) -> None:
        device = self.device
        if device is None:
            return

        def work():
            return device.read_channel_state(channel)

        def done(state) -> None:
            self.panels[channel].show_state(state)
            self.panels[channel].status.setText(
                f"Read back: {state.waveform} {state.frequency_hz:g} Hz, "
                f"{state.amplitude_vpp:g} Vpp, offset {state.offset_v:g} V")

        self._submit(work, on_done=done, label=f"Reading CH{channel}…")

    def apply_channel(self, channel: int) -> None:
        """设置参数并回读。**不打开输出。**"""
        device = self.device
        if device is None:
            return
        panel = self.panels[channel]
        try:
            requested = panel.state()
        except ValueError as exc:
            panel.status.setText(str(exc))
            return

        def work():
            return device.apply_channel(channel, requested)

        def done(actual) -> None:
            panel.show_state(actual)
            mismatches = _diff_state(requested, actual)
            if mismatches:
                panel.status.setText(
                    "Applied, but the instrument reports different values: "
                    + "; ".join(mismatches))
            else:
                panel.status.setText(
                    f"Applied and verified. Output is still "
                    f"{'ON' if actual.output_on else 'OFF'}.")

        self._submit(work, on_done=done, label=f"Applying CH{channel}…")

    def set_output(self, channel: int, enabled: bool) -> None:
        device = self.device
        if device is None:
            return
        panel = self.panels[channel]
        # 关输出在忙碌时排队；开输出不排队（那需要明确的当前状态）
        if self._busy and not enabled:
            self._queue_off(channel)
            panel.status.setText(
                f"CH{channel} output OFF queued — will run when the current "
                f"operation returns")
            self._log(f"CH{channel} OFF queued")
            return

        def work():
            device.set_output(channel, enabled)
            return device.read_output(channel)

        def done(on_now) -> None:
            panel.output_label.setText(
                "Output ON" if on_now else "Output OFF")
            panel.output_label.setStyleSheet(
                "color: #1a7f37;" if on_now else "color: #5b6470;")
            if on_now == enabled:
                panel.status.setText(
                    f"CH{channel} output {'ON' if enabled else 'OFF'}")
            else:
                panel.status.setText(
                    f"CH{channel} did not change state (still "
                    f"{'ON' if on_now else 'OFF'})")
            self._finish_operation()

        def failed(message: str) -> None:
            # 开输出失败时状态是 UNKNOWN，不能显示成已经关了
            panel.output_label.setText("UNKNOWN")
            panel.status.setText(f"CH{channel} output state UNKNOWN: {message}")
            self._log(f"CH{channel} output change failed: {message}")
            self._finish_operation()

        self._busy = True
        self._update_controls()
        self._tasks.submit(work, on_done=done, on_failed=failed)

    def all_outputs_off(self) -> None:
        """两个通道一起关，并核对结果。

        操作进行中时**排队**：当前通信返回后再执行，而不是把按钮禁掉。
        否则上传卡住时用户没有任何办法关输出。
        """
        device = self.device
        if device is None:
            self._log("Connect to the AFG first")
            return
        if self._busy:
            self._queue_off(None)
            self.identify_label.setText(
                "All Outputs OFF queued — will run when the current "
                "operation returns")
            self._log("All Outputs OFF queued")
            return
        # 作废在途任务：否则旧任务可能在关断之后又把输出打开
        self._session += 1
        self._busy = True
        self._update_controls()
        self.identify_label.setText("Turning all outputs off…")

        def work():
            device.all_outputs_off()
            return device.outputs_off_confirmed()

        def done(confirmed: bool) -> None:
            self._busy = False
            for channel, panel in self.panels.items():
                if confirmed:
                    panel.output_label.setText("Output OFF")
                    panel.output_label.setStyleSheet("color: #5b6470;")
                    panel.status.setText("All outputs OFF (confirmed)")
                else:
                    panel.output_label.setText("UNKNOWN")
                    panel.status.setText(
                        "All Outputs OFF was sent but the instrument did "
                        "not confirm it")
            self.identify_label.setText(
                "All outputs OFF" if confirmed
                else "All outputs OFF: NOT confirmed")
            self._log("All Outputs OFF" if confirmed
                      else "All Outputs OFF was not confirmed")
            # 走统一收尾：不然排队中的重试永远不会执行
            self._finish_operation()

        def failed(message: str) -> None:
            for panel in self.panels.values():
                panel.output_label.setText("UNKNOWN")
                panel.status.setText(f"Output state UNKNOWN: {message}")
            self.identify_label.setText(f"All Outputs OFF failed: {message}")
            self._log(f"All Outputs OFF failed: {message}")
            self._finish_operation()

        self._tasks.submit(work, on_done=done, on_failed=failed,
                           still_valid=lambda: True)

    # ------------------------------------------------------------------
    def upload_waveform(self, samples, slot: int, panel) -> None:
        """上传事务。

        **上传本身不可中途取消** —— VISA 的二进制传输一旦开始就要等它
        结束或超时。Cancel 只作废这次的回调，避免旧事务的结果覆盖界面；
        仪器端的状态以事务结束后的读回为准。
        """
        device = self.device
        if device is None:
            panel.status.setText("Connect to the AFG first")
            return
        if self._busy:
            panel.status.setText("Busy, try again in a moment")
            return
        self._session += 1
        session = self._session
        self._busy = True
        self._update_controls()
        panel.set_busy(True)
        panel.status.setText(f"Uploading to USER{slot}…")

        def progress(message: str) -> None:
            # 这个回调在**后台线程**里跑：只能 emit，真正的 setText
            # 由面板的 progress 信号排到主线程执行。
            panel.progress.emit(message)

        def work():
            return device.upload_waveform(samples, slot=slot,
                                          on_progress=progress)

        def done(wave) -> None:
            panel.set_busy(False)
            if session != self._session:
                self._finish_operation()
                return
            panel.status.setText(
                f"USER{slot} ready: {wave.points} points, "
                f"peak {wave.peak:.4g}. Output is unchanged — use "
                f"«Use on CH» then Output ON when ready.")
            self._log(f"Uploaded {wave.points} points to USER{slot}")
            self._finish_operation()

        def failed(message: str) -> None:
            panel.set_busy(False)
            if session != self._session:
                self._log(f"Upload failed (superseded): {message}")
                self._finish_operation()
                return
            panel.status.setText(f"Upload failed: {message}")
            self._log(f"Upload failed: {message}")
            self._finish_operation()

        self.waveform_panel.set_busy(True)
        self._tasks.submit(work, on_done=done, on_failed=failed,
                           still_valid=lambda: True)

    def upload_built(self, built, slot: int, panel) -> None:
        """上传**电压标定**好的分段波形。

        与模板路径共用同一条事务（关占用通道 → 上传 → 回读 → 复制），
        区别只在于不按峰值归一化 —— 所以用户填的绝对电压会被保留。
        """
        device = self.device
        if device is None:
            panel.status.setText("Connect to the AFG first")
            return
        if self._busy:
            panel.status.setText("Busy, try again in a moment")
            return
        self._session += 1
        session = self._session
        self._busy = True
        self._update_controls()
        panel.set_busy(True)
        panel.status.setText(f"Uploading to USER{slot}…")

        def progress(message: str) -> None:
            panel.progress.emit(message)

        def work():
            return device.upload_calibrated(built, slot=slot,
                                           on_progress=progress)

        def done(wave) -> None:
            panel.set_busy(False)
            if session != self._session:
                self._finish_operation()
                return
            # **只有这里**记录"这份草稿已进这个槽" —— 预览不算；
            # 传的是**实际发送的 built**，不是可能已被编辑的 _recipe
            panel.mark_uploaded(device, slot, built)
            self._log(f"Uploaded {wave.points} calibrated points to "
                      f"USER{slot}")
            self._finish_operation()

        def failed(message: str) -> None:
            panel.set_busy(False)
            if session != self._session:
                self._log(f"Upload failed (superseded): {message}")
                self._finish_operation()
                return
            panel.status.setText(f"Upload failed: {message}")
            self._log(f"Upload failed: {message}")
            self._finish_operation()

        self._tasks.submit(work, on_done=done, on_failed=failed,
                           still_valid=lambda: True)

    def apply_built(self, channel: int, slot: int, built, panel,
                    turn_on: bool = False) -> None:
        """把已上传的分段波形应用到通道，并回读核对。

        顺序：关输出并确认 → 选 USER → 写频率/幅度/偏置/负载 → 查错 →
        回读 →（可选）开输出并确认。

        ``turn_on`` 只在**整套参数都已经应用成功**之后才执行：任何一步
        失败都会中止，输出保持关闭，并显示具体原因。默认关闭。
        """
        device = self.device
        if device is None:
            panel.status.setText("Connect to the AFG first")
            return
        if self._busy:
            panel.status.setText("Busy, try again in a moment")
            return
        channel_panel = self.panels[channel]
        load_ohm = channel_panel.load_value()
        frequency = built.frequency_hz
        amplitude = built.vpp_v
        offset = built.offset_v

        session = self._session
        #: 失败时由后台线程填入真实状态，前台 failed() 只负责显示。
        #: **不能**在 failed() 里做 VISA 查询 —— 那会阻塞主线程。
        failure = {"state": None}

        def cancelled() -> bool:
            """Cancel / All OFF / 新操作都会让 _session 变化。"""
            return self._session != session

        def work():
            try:
                device.set_output(channel, False)
                if device.read_output(channel):
                    raise AfgError(
                        f"CH{channel} did not turn off; refusing to change "
                        f"its waveform.")
                if cancelled():
                    raise AfgError("Cancelled before any parameter was "
                                   "written.")
                device.select_user_waveform(channel, slot)
                state = device.read_channel_state(channel)
                state.frequency_hz = frequency
                state.amplitude_vpp = amplitude
                state.offset_v = offset
                state.load_ohm = load_ohm
                # 段内相位已经编码在数组里；通道级相位必须归零
                state.phase_deg = 0.0
                device.apply_channel(channel, state)
                errors = device.check_error()
                if errors:
                    raise AfgError("; ".join(errors))
                actual = device.read_channel_state(channel)
                requested = ChannelState(
                    channel=channel, waveform=f"USER{slot}",
                    frequency_hz=frequency, amplitude_vpp=amplitude,
                    offset_v=offset, load_ohm=load_ohm)
                mismatches = _diff_state(requested, actual)
                if not turn_on:
                    return actual, False, mismatches

                # ---- 只有到这里才考虑开输出 ----
                if mismatches:
                    raise AfgError(
                        f"CH{channel}: the instrument reports different "
                        f"values ({'; '.join(mismatches)}); the output was "
                        f"left OFF.")
                # 取消之后绝不能再打开输出 —— Cancel / All OFF 的意图
                # 优先于这个后台任务
                if cancelled():
                    raise AfgError(
                        "Cancelled before the output was enabled; it stays "
                        "OFF.")
                device.set_output(channel, True)
                if not device.read_output(channel):
                    raise AfgError(
                        f"CH{channel}: the waveform settings WERE applied, "
                        f"but the output did not turn on. Turn it on "
                        f"manually and check the instrument.")
                errors = device.check_error()
                if errors:
                    raise AfgError(
                        f"CH{channel}: the output turned on, but the "
                        f"instrument reported: {'; '.join(errors)}")
                return device.read_channel_state(channel), True, []
            except Exception as exc:                 # noqa: BLE001
                if cancelled():
                    # 会话已经变了：用户可能已经 Cancel 并手动开了输出。
                    # 此时**不能**回滚 —— 那会把新操作的结果关掉。
                    try:
                        failure["state"] = device.read_channel_state(channel)
                    except Exception:                # noqa: BLE001
                        failure["state"] = None
                    raise AfgError(
                        f"{exc}   (the session was cancelled; this task did "
                        f"not change the output state)") from exc
                # 任何失败都尝试关断并**确认**，然后如实报告状态。
                # 状态回读也在**后台线程**里做完，主线程不再阻塞。
                off = _force_off(device, channel)
                try:
                    failure["state"] = device.read_channel_state(channel)
                except Exception:                    # noqa: BLE001
                    failure["state"] = None
                raise AfgError(
                    f"{exc}   ({_output_text(channel, off)})") from exc

        def done(result) -> None:
            actual, turned_on, mismatches = result
            panel.set_busy(False)
            self.panels[channel].show_state(actual)
            if mismatches:
                panel.status.setText(
                    "Applied, but the instrument reports different values: "
                    + "; ".join(mismatches))
            else:
                panel.status.setText(
                    f"CH{channel} applied USER{slot} · "
                    f"f={actual.frequency_hz:g} Hz · "
                    f"Vpp={actual.amplitude_vpp:g} V · "
                    f"Offset={actual.offset_v:g} V · "
                    f"Output {'ON' if turned_on else 'OFF'}")
            self._finish_operation()

        def failed(message: str) -> None:
            panel.set_busy(False)
            # 状态是在后台线程读好的，这里只负责显示 —— 主线程不做 VISA
            state = failure["state"]
            if state is not None:
                self.panels[channel].show_state(state)
            else:
                self.panels[channel].mark_output_unknown()
            panel.status.setText(f"Apply failed: {message}")
            self._log(f"Apply USER{slot} to CH{channel} failed: {message}")
            self._finish_operation()

        self._busy = True
        self._update_controls()
        panel.set_busy(True)
        self._tasks.submit(work, on_done=done, on_failed=failed,
                           still_valid=lambda: True)

    def select_user_waveform(self, channel: int, slot: int, panel,
                             turn_on: bool = False) -> None:
        """模板 / 导入路径：只切换 USER 槽。

        ``turn_on`` 与分段路径同一套保护 —— 选槽成功并且回读确认之后
        才开输出；取消过就不再动它。
        """
        device = self.device
        if device is None:
            panel.status.setText("Connect to the AFG first")
            return
        if self._busy:
            panel.status.setText("Busy, try again in a moment")
            return
        session = self._session
        target = f"USER{slot}"
        failure = {"state": None}

        def cancelled() -> bool:
            return self._session != session

        def work():
            try:
                device.select_user_waveform(channel, slot)
                state = device.read_channel_state(channel)
                # 选槽是否真的生效，必须回读确认 —— 否则会在仪器仍在
                # 输出别的波形时去开输出
                if state.waveform != target:
                    raise AfgError(
                        f"CH{channel} reports {state.waveform!r} instead of "
                        f"{target}; the output was left OFF.")
                if not turn_on:
                    return state
                if cancelled():
                    raise AfgError(
                        "Cancelled before the output was enabled; it stays "
                        "OFF.")
                device.set_output(channel, True)
                if not device.read_output(channel):
                    raise AfgError(
                        f"CH{channel}: the output did not turn on. Turn it "
                        f"on manually and check the instrument.")
                errors = device.check_error()
                if errors:
                    raise AfgError(
                        f"CH{channel}: the output turned on, but the "
                        f"instrument reported: {'; '.join(errors)}")
                return device.read_channel_state(channel)
            except Exception as exc:                 # noqa: BLE001
                if cancelled():
                    try:
                        failure["state"] = device.read_channel_state(channel)
                    except Exception:                # noqa: BLE001
                        failure["state"] = None
                    raise AfgError(
                        f"{exc}   (the session was cancelled; this task did "
                        f"not change the output state)") from exc
                off = _force_off(device, channel)
                try:
                    failure["state"] = device.read_channel_state(channel)
                except Exception:                    # noqa: BLE001
                    failure["state"] = None
                raise AfgError(
                    f"{exc}   ({_output_text(channel, off)})") from exc

        def done(state) -> None:
            self.panels[channel].show_state(state)
            # 用**回读的** output_on，而不是"这次有没有开" —— 之前已经
            # 开着时，取消勾选再 Use 会错误地显示 OFF。
            panel.status.setText(
                f"CH{channel} now outputs {state.waveform}. Output is "
                f"{'ON' if state.output_on else 'OFF'}.")
            self._finish_operation()

        def failed(message: str) -> None:
            state = failure["state"]
            if state is not None:
                self.panels[channel].show_state(state)
            else:
                self.panels[channel].mark_output_unknown()
            panel.status.setText(f"Select USER{slot} failed: {message}")
            self._log(f"Select USER{slot} on CH{channel} failed: {message}")
            self._finish_operation()

        self._busy = True
        self._update_controls()
        self._tasks.submit(work, on_done=done, on_failed=failed)

    def cancel_operations(self) -> None:
        """作废当前会话的回调。

        注意：**不会**中止已经开始的 VISA 传输 —— 那需要仪器支持，
        这里只保证旧事务的结果不再改动界面。
        """
        self._session += 1
        self._busy = False
        self._update_controls()
        self.waveform_panel.set_busy(False)
        self.waveform_panel.status.setText(
            "Cancelled in the UI; any transfer already in progress will "
            "finish or time out on its own.")
        self._drain_pending_off()
        self._log("Cancelled pending callbacks")

    def _queue_off(self, channel: int | None) -> None:
        """记录一个排队的关断请求。

        ``None`` 表示全关。全关一旦被请求就压过单通道请求 —— 否则
        "All OFF → CH1 OFF" 的点击顺序会让 CH2 继续输出。
        """
        if channel is None:
            self._pending_all_off = True
            self._pending_channels.clear()
        elif not self._pending_all_off:
            self._pending_channels.add(int(channel))

    def _drain_pending_off(self) -> None:
        """把排队中的关断请求执行掉（在当前操作已经结束后）。"""
        if self._pending_all_off:
            self._pending_all_off = False
            self._pending_channels.clear()
            self._log("Running queued All Outputs OFF")
            self.all_outputs_off()
            return
        channels, self._pending_channels = self._pending_channels, set()
        if not channels:
            return
        for channel in sorted(channels):
            self._log(f"Running queued CH{channel} OFF")
            self.set_output(channel, False)

    # ------------------------------------------------------------------
    def _log(self, text: str) -> None:
        if hasattr(self, "log"):
            self.log.append(text)

    def _finish_operation(self) -> None:
        """一次后台操作结束后的统一收尾。

        **每个** done/failed 都要走这里 —— 之前上传成功路径漏了排空，
        排队中的关断请求就一直不执行。
        """
        self._busy = False
        self._update_controls()
        self._drain_pending_off()

    def _update_controls(self) -> None:
        connected = self.device is not None
        idle = connected and not self._busy
        # **关断类**在操作进行中依然可点：它们会排队，等当前通信返回
        # 再执行。把这个也禁掉的话，上传卡住时连输出都关不了。
        self.all_off_btn.setEnabled(connected)
        if hasattr(self, "waveform_panel"):
            self.waveform_panel.set_busy(self._busy)
        for panel in self.panels.values():
            for widget in (panel.apply_btn, panel.read_btn, panel.on_btn,
                           panel.waveform_box, panel.freq_spin,
                           panel.amp_spin, panel.offset_spin,
                           panel.phase_spin, panel.load_box, panel.load_spin):
                widget.setEnabled(idle)
            panel.off_btn.setEnabled(connected)
            if idle:
                panel._update_phase_state()

    # ------------------------------------------------------------------
    def cleanup(self) -> None:
        """关窗前：先关输出，再断开。

        关闭输出本身也是 VISA I/O，但这里在主线程做是**有意的** ——
        窗口已经要关了，不能把一个后台任务留在那里，而它还会去碰
        已经被销毁的控件。超时由 transport 自身保证。
        """
        self._session += 1
        device = self.device
        if device is not None:
            try:
                device.all_outputs_off()
            except Exception:                        # noqa: BLE001
                pass
        try:
            self.selector.force_disconnect()
        except Exception:                            # noqa: BLE001
            pass

    def closeEvent(self, event) -> None:      # noqa: N802
        self.cleanup()
        super().closeEvent(event)


# ----------------------------------------------------------------------
def _force_off(device, channel: int) -> bool | None:
    """尝试关断并回读确认。

    返回 True = 已确认 OFF；False = 仍然 ON；None = 无法确认。
    """
    try:
        device.set_output(channel, False)
        return not device.read_output(channel)
    except Exception:                                # noqa: BLE001
        return None


def _output_text(channel: int, off: bool | None) -> str:
    if off is True:
        return f"CH{channel} output is OFF"
    if off is False:
        return f"CH{channel} output is UNKNOWN (it did not confirm OFF)"
    return f"CH{channel} output state is UNKNOWN"


def _diff_state(requested: ChannelState, actual: ChannelState) -> list[str]:
    """比较请求值和回读值；返回不一致的项（人类可读）。"""
    out: list[str] = []
    if requested.waveform != actual.waveform:
        out.append(f"waveform {requested.waveform}→{actual.waveform}")
    for label, want, got, tol in (
        ("frequency", requested.frequency_hz, actual.frequency_hz, 1e-6),
        ("amplitude", requested.amplitude_vpp, actual.amplitude_vpp, 1e-6),
        ("offset", requested.offset_v, actual.offset_v, 1e-6),
    ):
        if want == 0:
            same = abs(got) <= tol
        else:
            same = abs(got - want) <= max(tol, abs(want) * 1e-6)
        if not same:
            out.append(f"{label} {want:g}→{got:g}")
    if requested.load_ohm is None and actual.load_ohm is not None:
        out.append("load High Z→" + actual.load_label)
    elif requested.load_ohm is not None and actual.load_ohm is None:
        out.append(f"load {requested.load_ohm:g}→High Z")
    elif (requested.load_ohm is not None and actual.load_ohm is not None
          and abs(requested.load_ohm - actual.load_ohm) > 1e-6):
        out.append(f"load {requested.load_ohm:g}→{actual.load_ohm:g}")
    if (requested.waveform not in NO_PHASE_WAVEFORMS
            and abs(requested.phase_deg - actual.phase_deg) > 1e-3):
        out.append(f"phase {requested.phase_deg:g}→{actual.phase_deg:g}")
    return out
