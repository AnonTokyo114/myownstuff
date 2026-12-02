"""Thorlabs PM100D 功率计的独立控制面板。

结构与其它设备页一致：走 ``DeviceSelector`` 的「选设备 → 配连接 → Connect」，
读数通过 ``DeviceTaskSession`` 提交到后台线程，回调前校验会话。

几条刻意的行为：

  * **读数失败不是 0 W**。无效、过载、超时都显示成「未知」并把原因写进
    日志，不参与任何平均 —— 功率计最容易被误会的地方就是把通信失败
    当成"光真的没了"。
  * **连续读数是定时器驱动的**，每次只提交一个后台任务，不并发。
  * **未连接 / 忙碌 / 读数中** 时相关按钮按状态禁用，不做静默丢弃。
"""

from __future__ import annotations

from PySide6.QtCore import QTime, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from core.pm100d import format_power
from ui.theme import apply_theme
from ui.widgets import DeviceSelector, LogPane
from ui.workers import DeviceTaskSession

#: 连续读数的间隔（毫秒）
READ_INTERVAL_MS = 200


class Pm100dPage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self._session = 0
        self._tasks = DeviceTaskSession(self)
        self._busy = False
        self._reading = False
        self._latest: str = "---"
        self._unit: str = "W"
        self._build()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 14, 16, 14)
        outer.setSpacing(10)

        title = QLabel("Thorlabs PM100D")
        title.setStyleSheet("font-size: 17px; font-weight: 700;")
        outer.addWidget(title)

        subtitle = QLabel(
            "Live optical power. Internal unit is watts; the display picks "
            "an SI prefix.")
        subtitle.setStyleSheet("color: #5b6470;")
        outer.addWidget(subtitle)

        # ---- 设备选择 ----
        self.selector = DeviceSelector(
            kind="pm100d",
            hint="Choose 'Placeholder device' to try the readout flow without "
                 "hardware.",
        )
        self.selector.connected.connect(self._on_connected)
        self.selector.disconnected.connect(self._on_disconnected)
        self.selector.failed.connect(self._on_failed)
        self.selector.log.connect(self._log)
        outer.addWidget(self.selector)

        # ---- 读数显示 ----
        readout = QFrame()
        readout.setObjectName("navCard")
        row = QHBoxLayout(readout)
        row.setContentsMargins(18, 12, 18, 12)
        row.setSpacing(10)

        self.value_label = QLabel("---")
        self.value_label.setStyleSheet(
            "font-family: Consolas; font-size: 52px; font-weight: 700;")
        row.addWidget(self.value_label)

        self.unit_label = QLabel("W")
        self.unit_label.setStyleSheet("font-size: 28px;")
        row.addWidget(self.unit_label)
        row.addStretch(1)

        side = QVBoxLayout()
        self.status_label = QLabel("Idle (not connected)")
        self.status_label.setObjectName("pageSubtitle")
        self.status_label.setWordWrap(True)
        side.addWidget(self.status_label)
        self.updated_label = QLabel("")
        self.updated_label.setStyleSheet("color: #5b6470; font-size: 11px;")
        side.addWidget(self.updated_label)
        row.addLayout(side)
        outer.addWidget(readout)

        # ---- 控制 ----
        controls = QHBoxLayout()
        controls.setSpacing(8)

        self.start_btn = QPushButton("Start reading")
        self.start_btn.setObjectName("primary")
        self.start_btn.setFixedWidth(130)
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setFixedWidth(90)
        self.zero_btn = QPushButton("Zero (cover sensor)")
        self.zero_btn.setFixedWidth(150)
        controls.addWidget(self.start_btn)
        controls.addWidget(self.stop_btn)
        controls.addWidget(self.zero_btn)
        controls.addStretch(1)
        outer.addLayout(controls)

        # ---- 设置 ----
        settings = QFrame()
        settings.setObjectName("navCard")
        grid = QGridLayout(settings)
        grid.setContentsMargins(16, 12, 16, 12)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)

        grid.addWidget(QLabel("Wavelength"), 0, 0)
        self.wl_spin = QDoubleSpinBox()
        self.wl_spin.setRange(1.0, 20000.0)
        self.wl_spin.setDecimals(2)
        self.wl_spin.setValue(633.0)
        self.wl_spin.setFixedWidth(110)
        grid.addWidget(self.wl_spin, 0, 1)
        grid.addWidget(QLabel("nm"), 0, 2)
        self.wl_btn = QPushButton("Set")
        self.wl_btn.setFixedWidth(70)
        grid.addWidget(self.wl_btn, 0, 3)

        grid.addWidget(QLabel("Averaging"), 1, 0)
        self.avg_spin = QSpinBox()
        self.avg_spin.setRange(1, 10000)
        self.avg_spin.setValue(1)
        self.avg_spin.setFixedWidth(110)
        grid.addWidget(self.avg_spin, 1, 1)
        grid.addWidget(QLabel("samples"), 1, 2)
        self.avg_btn = QPushButton("Set")
        self.avg_btn.setFixedWidth(70)
        grid.addWidget(self.avg_btn, 1, 3)

        self.auto_cb = QCheckBox("Auto range")
        self.auto_cb.setChecked(True)
        grid.addWidget(self.auto_cb, 2, 0, 1, 2)

        self.lowbw_cb = QCheckBox("Low bandwidth (15 Hz)")
        grid.addWidget(self.lowbw_cb, 2, 2, 1, 2)

        outer.addWidget(settings)

        # ---- 日志 ----
        self.log = LogPane()
        outer.addWidget(self.log, 1)

        # ---- 信号 ----
        self.start_btn.clicked.connect(self.start_reading)
        self.stop_btn.clicked.connect(self.stop_reading)
        self.zero_btn.clicked.connect(self.zero)
        self.wl_btn.clicked.connect(self.apply_wavelength)
        self.avg_btn.clicked.connect(self.apply_average)
        self.auto_cb.toggled.connect(self.apply_auto_range)
        self.lowbw_cb.toggled.connect(self.apply_bandwidth)

        self._timer = QTimer(self)
        self._timer.setInterval(READ_INTERVAL_MS)
        self._timer.timeout.connect(self._tick)

        apply_theme(self)
        self._update_controls()

    # ------------------------------------------------------------------
    @property
    def device(self):
        return self.selector.device

    def _on_connected(self, device) -> None:
        self._session += 1
        # 新会话必须从干净状态开始：上一轮在途的读任务会被会话守卫
        # 丢弃，它们的 _busy=False 永远不会执行。
        self._busy = False
        self._log(f"Connected: {device.describe()}")
        self.status_label.setText(device.describe())
        self._update_controls()
        # 设置读回可能阻塞（每条都是 SCPI 往返）：放到后台串行读一次，
        # 回来再套到控件上。不能为了快就把同一条仪器的查询并发出去。
        self._pull_settings(device)

    def _on_disconnected(self) -> None:
        self._session += 1
        self._busy = False
        self._stop_timer()
        self._reading = False
        self._latest, self._unit = "---", "W"
        self._show_reading()
        self.status_label.setText("Idle (not connected)")
        self._update_controls()

    def _on_failed(self, message: str) -> None:
        self._log(f"Connection failed: {message}")
        self.status_label.setText(f"Connection failed: {message}")

    def _pull_settings(self, device) -> None:
        """在后台串行读一次设置快照，回到主线程再套到控件上。

        四条 getter 都是 SCPI 往返；在主线程直接读会让界面停住，
        真机的超时可能远大于模拟值。
        """
        getters = (
            ("wavelength_nm", getattr(device, "wavelength_nm", None)),
            ("average_count", getattr(device, "average_count", None)),
            ("auto_range", getattr(device, "auto_range", None)),
            ("low_bandwidth", getattr(device, "low_bandwidth", None)),
        )

        def snapshot() -> dict:
            out = {}
            for name, getter in getters:
                if not callable(getter):
                    continue
                try:
                    out[name] = getter()
                except Exception:                    # noqa: BLE001
                    continue          # 单项失败不影响其它项
            return out

        def on_done(values) -> None:
            self._busy = False
            pairs = (
                ("wavelength_nm", self.wl_spin),
                ("average_count", self.avg_spin),
                ("auto_range", self.auto_cb),
                ("low_bandwidth", self.lowbw_cb),
            )
            for name, widget in pairs:
                if name not in values:
                    continue
                widget.blockSignals(True)
                try:
                    if isinstance(widget, QCheckBox):
                        widget.setChecked(bool(values[name]))
                    elif isinstance(widget, QSpinBox):
                        widget.setValue(int(values[name]))
                    else:
                        widget.setValue(float(values[name]))
                finally:
                    widget.blockSignals(False)
            self._update_controls()

        def on_failed(message: str) -> None:
            self._busy = False
            self._log(f"读取仪器设置失败：{message}")
            self._update_controls()

        self._busy = True
        self._update_controls()
        self._tasks.submit(snapshot, on_done=on_done, on_failed=on_failed)

    # ------------------------------------------------------------------
    def start_reading(self) -> None:
        if self._reading:
            return
        if self._no_device():
            return
        self._reading = True
        self._log("Continuous reading started")
        self._update_controls()
        self._timer.start()
        self._tick()

    def stop_reading(self) -> None:
        if not self._reading:
            return
        self._reading = False
        self._stop_timer()
        self._log("Reading stopped")
        self._update_controls()

    def _stop_timer(self) -> None:
        if self._timer.isActive():
            self._timer.stop()

    def _tick(self) -> None:
        """定时器回调：一次只提交一个后台读任务。"""
        if not self._reading or self._busy:
            return
        dev = self.device
        if dev is None:
            self.stop_reading()
            return
        self._busy = True
        # 立刻锁住设置控件：读任务在途时勾选/改值不会真的写进仪器，
        # 界面必须先反映出"现在不能改"。
        self._update_controls()

        def on_done(reading) -> None:
            self._busy = False
            if reading.usable:
                self._latest, self._unit = format_power(reading.watts)
                self._show_reading()
                self.status_label.setText(f"Reading {reading.watts:.6g} W")
            else:
                # 无效读数：不能显示成 0 W
                self._latest, self._unit = "—", ""
                self._show_reading()
                self.status_label.setText(
                    f"读数无效：{reading.error or '未知原因'}")
                self._log(f"Invalid reading: {reading.error}")
            self.updated_label.setText(
                "updated " + QTime.currentTime().toString("hh:mm:ss"))
            self._update_controls()

        def on_failed(message: str) -> None:
            self._busy = False
            self.status_label.setText(f"Read failed: {message}")
            self._log(f"Read failed: {message}")
            self._update_controls()

        self._tasks.submit(lambda: dev.measure(),
                           on_done=on_done, on_failed=on_failed)

    def _show_reading(self) -> None:
        self.value_label.setText(self._latest)
        self.unit_label.setText(self._unit)

    # ------------------------------------------------------------------
    def apply_wavelength(self) -> None:
        dev = self.device
        if self._no_device():
            return
        nm = self.wl_spin.value()
        self._run_setting(
            lambda: dev.set_wavelength_nm(nm),
            f"波长设为 {nm:g} nm")

    def apply_average(self) -> None:
        dev = self.device
        if self._no_device():
            return
        count = self.avg_spin.value()
        self._run_setting(
            lambda: dev.set_average_count(count),
            f"平均次数设为 {count}")

    def apply_auto_range(self, on: bool) -> None:
        dev = self.device
        if self._no_device():
            return
        self._run_setting(
            lambda: dev.set_auto_range(on),
            f"自动量程 {'开' if on else '关'}")

    def apply_bandwidth(self, low: bool) -> None:
        dev = self.device
        if self._no_device():
            return
        self._run_setting(
            lambda: dev.set_low_bandwidth(low),
            f"低带宽 {'开' if low else '关'}")

    def zero(self) -> None:
        dev = self.device
        if self._no_device():
            return
        from PySide6.QtWidgets import QMessageBox
        if not QMessageBox.question(
                self, "Zero adjustment",
                "完全遮住探头，确保没有光进入，然后按 Yes。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No
        ) == QMessageBox.StandardButton.Yes:
            return
        self._run_setting(getattr(dev, "zero", None), "Zero adjustment complete")

    def _run_setting(self, action, success_text: str) -> None:
        """把一次设置提交到后台，失败写进日志。"""
        if not callable(action):
            self._log("This device does not support that setting")
            return
        if self._busy:
            self._log("Busy, try again in a moment")
            return
        self._busy = True
        self._update_controls()

        def on_done(value) -> None:
            self._busy = False
            self._log(success_text)
            self.status_label.setText(success_text)
            self._update_controls()

        def on_failed(message: str) -> None:
            self._busy = False
            self._log(f"Setting failed: {message}")
            self.status_label.setText(f"Setting failed: {message}")
            self._update_controls()

        self._tasks.submit(action, on_done=on_done, on_failed=on_failed)

    # ------------------------------------------------------------------
    def _no_device(self) -> bool:
        if self.device is None:
            self.status_label.setText("Connect to the power meter first")
            return True
        return False

    def _log(self, text: str) -> None:
        if hasattr(self, "log"):
            self.log.append(text)

    def _update_controls(self) -> None:
        connected = self.device is not None
        idle = not self._busy
        self.start_btn.setEnabled(connected and idle and not self._reading)
        self.stop_btn.setEnabled(connected and self._reading)
        self.zero_btn.setEnabled(connected and idle and not self._reading)
        for widget in (self.wl_spin, self.avg_spin, self.auto_cb,
                       self.lowbw_cb):
            widget.setEnabled(connected and idle)
        for button in (self.wl_btn, self.avg_btn):
            button.setEnabled(connected and idle)

    # ------------------------------------------------------------------
    def cleanup(self) -> None:
        """页面关闭时停读数、断开设备。"""
        self._session += 1
        self._reading = False
        self._busy = False
        self._stop_timer()
        try:
            self.selector.force_disconnect()
        except Exception:                            # noqa: BLE001
            pass

    def closeEvent(self, event) -> None:      # noqa: N802
        """独立窗口关闭时也要走收尾 —— 否则定时器还在跑、设备还连着。"""
        self.cleanup()
        super().closeEvent(event)
