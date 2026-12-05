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

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from core.afg3102 import (
    WAVEFORM_LABELS,
    AfgError,
    ChannelState,
    HIGH_Z,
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
        self.phase_spin.setEnabled(mnemonic not in NO_PHASE_WAVEFORMS)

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


class Afg3102Page(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self._session = 0
        self._busy = False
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

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(body)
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
            self._busy = False
            if on_done is not None:
                on_done(value)
            self._update_controls()

        def failed(message: str) -> None:
            self._busy = False
            self._log(f"Operation failed: {message}")
            self.identify_label.setText(f"Failed: {message}")
            self._update_controls()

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

        def failed(message: str) -> None:
            # 开输出失败时状态是 UNKNOWN，不能显示成已经关了
            panel.output_label.setText("UNKNOWN")
            panel.status.setText(f"CH{channel} output state UNKNOWN: {message}")
            self._log(f"CH{channel} output change failed: {message}")
            self._update_controls()

        self._busy = True
        self._update_controls()
        self._tasks.submit(
            work,
            on_done=lambda value: (
                setattr(self, "_busy", False), done(value),
                self._update_controls())[1],
            on_failed=lambda message: (
                setattr(self, "_busy", False), failed(message))[1],
        )

    def all_outputs_off(self) -> None:
        """两个通道一起关，并核对结果。"""
        device = self.device
        if device is None:
            self._log("Connect to the AFG first")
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
            self._update_controls()

        def failed(message: str) -> None:
            self._busy = False
            for panel in self.panels.values():
                panel.output_label.setText("UNKNOWN")
                panel.status.setText(f"Output state UNKNOWN: {message}")
            self.identify_label.setText(f"All Outputs OFF failed: {message}")
            self._log(f"All Outputs OFF failed: {message}")
            self._update_controls()

        self._tasks.submit(work, on_done=done, on_failed=failed,
                           still_valid=lambda: True)

    # ------------------------------------------------------------------
    def _log(self, text: str) -> None:
        if hasattr(self, "log"):
            self.log.append(text)

    def _update_controls(self) -> None:
        connected = self.device is not None
        idle = connected and not self._busy
        self.all_off_btn.setEnabled(idle)
        for panel in self.panels.values():
            for widget in (panel.apply_btn, panel.read_btn, panel.on_btn,
                           panel.off_btn, panel.waveform_box,
                           panel.freq_spin, panel.amp_spin, panel.offset_spin,
                           panel.phase_spin, panel.load_box, panel.load_spin):
                widget.setEnabled(idle)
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
