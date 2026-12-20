"""Experiment 选择页：模板列表 + 导入 experiment file。

主菜单只到这里；真正的实验窗口是这个页面打开的独立窗口，各自持有
自己的运行状态和设备。

导入本身**不执行任何东西**：不连接设备、不输出电压、不执行文件里的
内容。它只解析 JSON、检查 schema 和实验类型是否已注册，然后把配置
交给窗口去填表单。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

import core.experiments as ex
from ui.theme import apply_theme


def _merge_defaults(parameters: dict, defaults: dict) -> dict:
    """把类型默认值填进没写的字段；已写的保持原样。

    这不是"宽松校验" —— 合并之后仍然走该类型的严格校验。它只是让
    "只写 schema_version 和 experiment_type"的最小文件能工作。
    """
    import copy

    merged = copy.deepcopy(defaults or {})
    for key, value in (parameters or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_defaults(value, merged[key])
        else:
            merged[key] = copy.deepcopy(value)
    return merged


class ExperimentHubPage(QWidget):
    """列出已注册实验，允许导入配置并打开实验窗口。"""

    def __init__(self) -> None:
        super().__init__()
        self._windows: list[QWidget] = []
        self._build()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(12)

        title = QLabel("Experiment")
        title.setStyleSheet("font-size: 20px; font-weight: 700;")
        outer.addWidget(title)

        intro = QLabel(
            "Pick a registered experiment, or import an .experiment.json "
            "file. Loading a file does not connect anything or output a "
            "voltage — you bind instruments and press Start in the window.")
        intro.setWordWrap(True)
        intro.setStyleSheet("color: #5b6470;")
        outer.addWidget(intro)

        outer.addWidget(QLabel("Registered experiments"))
        self.list = QListWidget()
        self.list.setMaximumHeight(160)
        outer.addWidget(self.list)
        self._populate()

        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.detail.setObjectName("mirrorish")
        outer.addWidget(self.detail)

        buttons = QHBoxLayout()
        self.open_btn = QPushButton("Open experiment")
        self.open_btn.setObjectName("primary")
        self.open_btn.setFixedWidth(160)
        self.import_btn = QPushButton("Import experiment file…")
        self.import_btn.setFixedWidth(200)
        self.help_btn = QPushButton("Help")
        self.help_btn.setFixedWidth(80)
        buttons.addWidget(self.open_btn)
        buttons.addWidget(self.import_btn)
        buttons.addWidget(self.help_btn)
        buttons.addStretch(1)
        outer.addLayout(buttons)

        self.status = QLabel("")
        self.status.setStyleSheet("color: #5b6470;")
        self.status.setWordWrap(True)
        outer.addWidget(self.status)

        outer.addStretch(1)

        self.list.currentRowChanged.connect(self._on_selected)
        self.open_btn.clicked.connect(self.open_selected)
        self.import_btn.clicked.connect(self.import_file)
        self.help_btn.clicked.connect(self.open_help)
        self.list.itemDoubleClicked.connect(lambda _i: self.open_selected())

        apply_theme(self)
        if self.list.count():
            self.list.setCurrentRow(0)
        self._update_controls()

    # ------------------------------------------------------------------
    def _populate(self) -> None:
        self.list.clear()
        for experiment in ex.all_types():
            item = QListWidgetItem(experiment.title)
            item.setData(Qt.ItemDataRole.UserRole, experiment.key)
            self.list.addItem(item)

    def _current_key(self) -> str | None:
        item = self.list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _on_selected(self, _row: int) -> None:
        key = self._current_key()
        if key is None:
            self.detail.setText("")
            self._update_controls()
            return
        experiment = ex.get_type(key)
        roles = "、".join(r.label for r in experiment.instruments if r.required)
        self.detail.setText(
            f"<b>{experiment.title}</b><br>{experiment.description}<br>"
            f"<i>需要：</i>{roles or '（无）'}")
        self._update_controls()

    def _update_controls(self) -> None:
        self.open_btn.setEnabled(self._current_key() is not None)

    # ------------------------------------------------------------------
    def open_selected(self) -> None:
        """打开当前选中的实验（用模板默认参数）。"""
        key = self._current_key()
        if key is None:
            return
        experiment = ex.get_type(key)
        config = ex.ExperimentFile.from_dict({
            "schema_version": ex.SCHEMA_VERSION,
            "experiment_type": experiment.key,
            "title": experiment.title,
            "mode": "placeholder",
            "parameters": experiment.default_parameters,
            "results": {"directory": None},
        })
        try:
            self._open_window(config)
        except Exception as exc:                     # noqa: BLE001
            message = f"Cannot open experiment window: {exc}"
            QMessageBox.warning(self, "Cannot open experiment", message)
            self.status.setText(message)

    def import_file(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self, "Import experiment file", "",
            "Experiment files (*.experiment.json *.json);;All files (*)")
        if not path:
            return
        try:
            config = ex.ExperimentFile.load(Path(path))
            experiment = ex.get_type(config.experiment_type)
            # 未填的字段落到该类型的默认值，然后再严格校验 ——
            # README 里的最小示例只写 format/type，其他靠默认。
            config.parameters = _merge_defaults(
                config.parameters, experiment.default_parameters)
            config.validate_parameters(experiment)
        except (ex.ConfigError, ex.RegistryError, ValueError) as exc:
            QMessageBox.warning(self, "Import failed", str(exc))
            self.status.setText(f"Import failed: {exc}")
            return
        try:
            self._open_window(config)
        except Exception as exc:                     # noqa: BLE001
            message = f"Import failed: could not open window: {exc}"
            QMessageBox.warning(self, "Import failed", message)
            self.status.setText(message)
            return
        self.status.setText(
            f"Imported {Path(path).name} ({config.mode})")

    def _open_window(self, config) -> None:
        if config.experiment_type == "wetlab_laser_power_trim":
            from ui.experiments.laser_power_trim_window import LaserPowerTrimWindow
            window = LaserPowerTrimWindow(config)
        elif config.experiment_type == "wetlab_laser_power_vs_voltage":
            from ui.experiments.laser_power_window import LaserPowerWindow
            window = LaserPowerWindow(config)
        else:
            QMessageBox.warning(self, "No experiment window",
                                f"No window is implemented for {config.experiment_type!r}.")
            return
        window.show()
        self._windows.append(window)
        window.destroyed.connect(
            lambda *_: self._windows.remove(window)
            if window in self._windows else None)

    def open_help(self) -> None:
        """打开当前实验的 README；没有专属说明时打开通用说明。"""
        key = self._current_key()
        relative = "experiments/README.md"
        if key is not None:
            experiment = ex.get_type(key)
            if experiment.help_path:
                relative = experiment.help_path
        path = Path(__file__).resolve().parents[2] / relative
        if not path.exists():
            QMessageBox.information(
                self, "Help",
                f"找不到说明文件：{relative}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    # ------------------------------------------------------------------
    def cleanup(self) -> None:
        for window in list(self._windows):
            try:
                window.close()
            except Exception:                        # noqa: BLE001
                pass
        self._windows.clear()
