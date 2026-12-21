"""Other Calculators：独立计算工具的集成入口。

这里只做**引导**：列出已注册的计算器，点击后以独立进程启动。计算器本身
不嵌进 Qt —— Lorentzian 拟合工作台与 Error Propagation 都是 Tkinter 写的，
在 Qt 应用里跑第二个事件循环不是一个受支持的用法。

和 ``Device Interface`` 的做法一致（``QProcess.startDetached``），所以
关掉主窗口不会带走正在用的计算器，计算器也不会因为主窗口忙碌而卡住。
"""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QProcess, Qt
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from calculators.registry import CALCULATORS, all_calculators

ROOT = Path(__file__).resolve().parent.parent.parent


class CalculatorCard(QFrame):
    """一张计算器卡片：标题 + 说明 + 启动按钮。"""

    def __init__(self, entry, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("navCard")
        self.setMinimumHeight(132)
        self._entry = entry

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(6)

        heading = QLabel(f"{entry.icon}  {entry.title}")
        heading.setObjectName("cardTitle")
        layout.addWidget(heading)

        body = QLabel(entry.summary)
        body.setWordWrap(True)
        body.setObjectName("cardDesc")
        layout.addWidget(body)

        self.button = QPushButton(
            "Open calculator" if entry.implemented else "Not available yet")
        self.button.setObjectName("primary")
        self.button.setFixedWidth(180)
        self.button.setEnabled(entry.implemented)
        layout.addWidget(self.button, alignment=Qt.AlignmentFlag.AlignLeft)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color: #5b6470;")
        layout.addWidget(self.status)


class CalculatorsHubPage(QWidget):
    """列出所有独立计算器，点击后启动独立进程。"""

    def __init__(self) -> None:
        super().__init__()
        self._cards: list[CalculatorCard] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 20, 24, 20)
        outer.setSpacing(14)

        heading = QLabel("Other Calculators")
        heading.setStyleSheet("font-size: 20px; font-weight: 700;")
        outer.addWidget(heading)

        intro = QLabel(
            "Standalone analysis tools. Each opens in its own window with its "
            "own dataset and settings; nothing here shares state with the "
            "pages above. Closing a calculator does not affect the main "
            "window, and closing the main window leaves a running calculator "
            "open.")
        intro.setWordWrap(True)
        intro.setStyleSheet("color: #5b6470;")
        outer.addWidget(intro)

        for entry in all_calculators():
            card = CalculatorCard(entry)
            card.button.clicked.connect(
                lambda _checked=False, key=entry.key: self.launch(key))
            outer.addWidget(card)
            self._cards.append(card)

        outer.addStretch(1)

    # ------------------------------------------------------------------
    def launch(self, key: str) -> None:
        """以独立进程启动指定计算器。"""
        entry = CALCULATORS[key]
        card = next((c for c in self._cards if c._entry.key == key), None)
        ok, pid = QProcess.startDetached(
            sys.executable, ["-m", entry.module], str(ROOT))
        if not ok:
            message = (
                f"Could not start {entry.title}. Run it from a terminal to "
                f"see the error:\n\n    python -m {entry.module}"
            )
            if card is not None:
                card.status.setText(message.replace("\n\n", " "))
            QMessageBox.warning(self, "Calculator did not start", message)
            return
        if card is not None:
            card.status.setText(
                f"Started {entry.title} (pid {pid}). Use that window; it is "
                f"independent of this one.")

    # ------------------------------------------------------------------
    def cleanup(self) -> None:
        """主窗口关闭时不做任何事 —— 计算器是独立进程，由用户自己关。"""
        return None
