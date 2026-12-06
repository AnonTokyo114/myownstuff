"""Plotter：读 CSV/TSV 并画图。

计算与绘制在 core/csvdata.py（无 GUI 依赖，已用 Agg 后端验证）。
本页只负责把控件值填进 PlotSpec。

左侧两个标签页（Data & Series / Plot Settings），右侧 matplotlib 画布
带完整导航工具栏（缩放、平移、保存图片）。
"""

from __future__ import annotations

import os
import math

import matplotlib

matplotlib.use("QtAgg")

from matplotlib.backends.backend_qtagg import (
    FigureCanvasQTAgg as FigureCanvas,
    NavigationToolbar2QT as NavigationToolbar,
)
from matplotlib.figure import Figure
from PySide6.QtCore import Qt
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core import csvdata as cd
from core import fitting as fit_mod
from ui.workers import run_async


def _field(text: str, width: int | None = None) -> QLineEdit:
    """一个带占位提示的输入框。

    默认**不锁死宽度**：布局分配多少就用多少，最小宽度保证能看清
    "-1.23e-05" 这种值。原来默认固定 10 px，输入框只剩一条细缝。
    """
    edit = QLineEdit()
    if width is not None:
        edit.setFixedWidth(width)
    else:
        # 能看清 "-1.23e-05" 就够了，再宽就浪费横向空间
        edit.setMinimumWidth(96)
        edit.setMaximumWidth(150)
        edit.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Fixed)
    edit.setPlaceholderText(text)
    return edit


def _label(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setObjectName("fieldLabel")
    return lab


# ======================================================================
# 一行 X/Y 对
# ======================================================================
class PairRow(QFrame):
    def __init__(self, columns: list[str], x_default: str, y_default: str,
                 on_remove) -> None:
        super().__init__()
        self.setObjectName("formBox")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(6)

        self.x_box = QComboBox()
        self.x_box.addItems(columns)
        if x_default in columns:
            self.x_box.setCurrentText(x_default)
        self.x_box.setFixedWidth(130)
        layout.addWidget(self.x_box)

        sep = QLabel("vs")
        sep.setObjectName("pageSubtitle")
        layout.addWidget(sep)

        self.y_box = QComboBox()
        self.y_box.addItems(columns)
        if y_default in columns:
            self.y_box.setCurrentText(y_default)
        self.y_box.setFixedWidth(130)
        layout.addWidget(self.y_box)

        self.label_edit = QLineEdit()
        self.label_edit.setPlaceholderText("legend label (optional)")
        layout.addWidget(self.label_edit, 1)

        remove = QPushButton("✕")
        remove.setObjectName("ghost")
        remove.setFixedWidth(32)
        remove.clicked.connect(lambda: on_remove(self))
        layout.addWidget(remove)

    def set_columns(self, columns: list[str]) -> None:
        for box in (self.x_box, self.y_box):
            current = box.currentText()
            box.blockSignals(True)
            box.clear()
            box.addItems(columns)
            if current in columns:
                box.setCurrentText(current)
            box.blockSignals(False)

    def values(self) -> tuple[str, str, str]:
        return self.x_box.currentText(), self.y_box.currentText(), \
            self.label_edit.text()


# ======================================================================
# 页面
# ======================================================================
class PlotterPage(QWidget):
    page_title = "Plotter"

    def __init__(self) -> None:
        super().__init__()
        self.df = None
        self.columns: list[str] = []
        self._pair_rows: list[PairRow] = []
        self._plot_request = 0

        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 16, 18, 16)
        outer.setSpacing(10)

        title = QLabel("Plotter")
        title.setObjectName("pageTitle")
        outer.addWidget(title)
        subtitle = QLabel(
            "Load a CSV / TSV file and plot its columns. Delimiter is detected "
            "automatically; .tsv is read as tab-separated.")
        subtitle.setObjectName("pageSubtitle")
        outer.addWidget(subtitle)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # ---------------------------------------------- 左：控制面板
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)

        self.notebook = QTabWidget()
        self.notebook.setObjectName("mainTabs")
        self.notebook.addTab(self._build_data_tab(), "  Data && Series  ")
        self.notebook.addTab(self._build_settings_tab(), "  Plot Settings  ")
        left_layout.addWidget(self.notebook, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        self.plot_btn = QPushButton("Plot")
        self.plot_btn.setObjectName("primary")
        self.clear_btn = QPushButton("Clear")
        self.clear_btn.setObjectName("ghost")
        btn_row.addWidget(self.plot_btn, 1)
        btn_row.addWidget(self.clear_btn, 1)
        left_layout.addLayout(btn_row)

        left.setMinimumWidth(430)
        splitter.addWidget(left)

        # ---------------------------------------------- 右：画布
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(4)

        self.figure = Figure(figsize=(8, 6), dpi=100)
        self.canvas = FigureCanvas(self.figure)
        right_layout.addWidget(self.canvas, 1)

        self.toolbar = NavigationToolbar(self.canvas, right)
        right_layout.addWidget(self.toolbar)

        splitter.addWidget(right)
        splitter.setSizes([460, 900])
        outer.addWidget(splitter, 1)

        # ---------------------------------------------- 信号
        self.plot_btn.clicked.connect(self.plot_data)
        self.clear_btn.clicked.connect(self.clear_plot)
        self.browse_btn.clicked.connect(self.browse_file)
        self.path_edit.returnPressed.connect(self.load_file)
        self.load_btn.clicked.connect(self.load_file)
        self.mode_one_x.toggled.connect(self._on_mode_change)
        self.add_pair_btn.clicked.connect(lambda: self.add_pair_row())
        self.sharex_cb.setEnabled(False)
        self.layout_single.toggled.connect(self._on_layout_change)

    # ------------------------------------------------------------------ UI
    def _build_data_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # ---- 文件 ----
        file_box = QFrame()
        file_box.setObjectName("formBox")
        file_layout = QVBoxLayout(file_box)
        file_layout.setContentsMargins(10, 8, 10, 8)
        file_layout.setSpacing(6)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("no file selected")
        row.addWidget(self.path_edit, 1)
        self.browse_btn = QPushButton("Browse…")
        self.browse_btn.setObjectName("ghost")
        self.load_btn = QPushButton("Load")
        self.load_btn.setObjectName("ghost")
        row.addWidget(self.browse_btn)
        row.addWidget(self.load_btn)
        file_layout.addLayout(row)

        self.info_label = QLabel("No file loaded")
        self.info_label.setObjectName("pageSubtitle")
        file_layout.addWidget(self.info_label)
        layout.addWidget(file_box)

        # ---- 模式 ----
        mode_box = QFrame()
        mode_box.setObjectName("formBox")
        mode_layout = QVBoxLayout(mode_box)
        mode_layout.setContentsMargins(10, 8, 10, 8)
        mode_layout.setSpacing(4)

        mode_layout.addWidget(_label("Mode"))
        self.mode_one_x = QCheckBox("One X  →  many Y")
        self.mode_one_x.setChecked(True)
        mode_layout.addWidget(self.mode_one_x)
        self.mode_pairs = QCheckBox("Multiple X/Y pairs")
        mode_layout.addWidget(self.mode_pairs)
        # 两个复选互斥（用 QCheckBox 是为了和整体样式一致）
        self.mode_pairs.toggled.connect(
            lambda on: self.mode_one_x.setChecked(not on) if on else None)
        layout.addWidget(mode_box)

        # ---- one_x 面板 ----
        self.onex_panel = QFrame()
        self.onex_panel.setObjectName("formBox")
        onex = QVBoxLayout(self.onex_panel)
        onex.setContentsMargins(10, 8, 10, 8)
        onex.setSpacing(6)

        x_row = QHBoxLayout()
        x_row.setSpacing(6)
        x_row.addWidget(_label("X column"))
        self.x_combo = QComboBox()
        x_row.addWidget(self.x_combo, 1)
        onex.addLayout(x_row)

        onex.addWidget(_label("Y columns (Ctrl / ⌘-click for multiple)"))
        self.y_list = QListWidget()
        self.y_list.setSelectionMode(
            QListWidget.SelectionMode.ExtendedSelection)
        self.y_list.setMinimumHeight(150)
        onex.addWidget(self.y_list, 1)
        layout.addWidget(self.onex_panel, 1)

        # ---- pairs 面板 ----
        self.pairs_panel = QFrame()
        self.pairs_panel.setObjectName("formBox")
        pairs = QVBoxLayout(self.pairs_panel)
        pairs.setContentsMargins(10, 8, 10, 8)
        pairs.setSpacing(6)

        pairs.addWidget(_label("X column   /   Y column   /   legend label"))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        holder = QWidget()
        self.pairs_layout = QVBoxLayout(holder)
        self.pairs_layout.setContentsMargins(0, 0, 0, 0)
        self.pairs_layout.setSpacing(4)
        self.pairs_layout.addStretch(1)
        scroll.setWidget(holder)
        pairs.addWidget(scroll, 1)

        self.add_pair_btn = QPushButton("+ Add X/Y pair")
        self.add_pair_btn.setObjectName("ghost")
        pairs.addWidget(self.add_pair_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self.pairs_panel.setVisible(False)
        layout.addWidget(self.pairs_panel, 1)

        return page

    def _build_settings_tab(self) -> QWidget:
        page = QWidget()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        holder = QWidget()
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        # ---- 布局 ----
        lay = QFrame()
        lay.setObjectName("formBox")
        lay_box = QVBoxLayout(lay)
        lay_box.setContentsMargins(10, 8, 10, 8)
        lay_box.setSpacing(4)
        lay_box.addWidget(_label("Layout"))
        self.layout_single = QCheckBox("Everything in one plot")
        self.layout_single.setChecked(True)
        lay_box.addWidget(self.layout_single)
        self.layout_separate = QCheckBox("Separate subplots (stacked)")
        lay_box.addWidget(self.layout_separate)
        self.layout_separate.toggled.connect(
            lambda on: self.layout_single.setChecked(not on) if on else None)
        self.sharex_cb = QCheckBox("Subplots share X axis")
        self.sharex_cb.setChecked(True)
        lay_box.addWidget(self.sharex_cb)
        layout.addWidget(lay)

        # ---- 标题与标签 ----
        lab = QFrame()
        lab.setObjectName("formBox")
        lab_grid = QGridLayout(lab)
        lab_grid.setContentsMargins(10, 8, 10, 8)
        lab_grid.setSpacing(6)
        lab_grid.addWidget(_label("Title && labels"), 0, 0, 1, 2)
        self.title_edit = QLineEdit()
        self.xlabel_edit = QLineEdit()
        self.ylabel_edit = QLineEdit()
        for row, (text, edit) in enumerate(
                [("Title:", self.title_edit),
                 ("X label:", self.xlabel_edit),
                 ("Y label:", self.ylabel_edit)], start=1):
            lab_grid.addWidget(QLabel(text), row, 0)
            lab_grid.addWidget(edit, row, 1)
        hint = QLabel("(leave blank to use column names)")
        hint.setObjectName("pageSubtitle")
        lab_grid.addWidget(hint, 4, 0, 1, 2)
        layout.addWidget(lab)

        # ---- 范围与刻度 ----
        lim = QFrame()
        lim.setObjectName("formBox")
        lim_grid = QGridLayout(lim)
        lim_grid.setContentsMargins(10, 8, 10, 8)
        lim_grid.setSpacing(6)
        lim_grid.addWidget(_label("Axis limits && tick spacing (blank = auto)"),
                           0, 0, 1, 4)

        self.xmin_edit = _field("X min")
        self.xmax_edit = _field("X max")
        self.ymin_edit = _field("Y min")
        self.ymax_edit = _field("Y max")
        self.xtick_edit = _field("X tick")
        self.ytick_edit = _field("Y tick")

        lim_grid.addWidget(QLabel("X min:"), 1, 0)
        lim_grid.addWidget(self.xmin_edit, 1, 1)
        lim_grid.addWidget(QLabel("X max:"), 1, 2)
        lim_grid.addWidget(self.xmax_edit, 1, 3)
        lim_grid.addWidget(QLabel("Y min:"), 2, 0)
        lim_grid.addWidget(self.ymin_edit, 2, 1)
        lim_grid.addWidget(QLabel("Y max:"), 2, 2)
        lim_grid.addWidget(self.ymax_edit, 2, 3)
        lim_grid.addWidget(QLabel("X tick:"), 3, 0)
        lim_grid.addWidget(self.xtick_edit, 3, 1)
        lim_grid.addWidget(QLabel("Y tick:"), 3, 2)
        lim_grid.addWidget(self.ytick_edit, 3, 3)

        self.logx_cb = QCheckBox("Log X")
        self.logy_cb = QCheckBox("Log Y")
        lim_grid.addWidget(self.logx_cb, 4, 0, 1, 2)
        lim_grid.addWidget(self.logy_cb, 4, 2, 1, 2)
        layout.addWidget(lim)

        # ---- 外观 ----
        app = QFrame()
        app.setObjectName("formBox")
        app_grid = QGridLayout(app)
        app_grid.setContentsMargins(10, 8, 10, 8)
        app_grid.setSpacing(6)
        app_grid.addWidget(_label("Appearance"), 0, 0, 1, 4)

        self.plottype_box = QComboBox()
        self.plottype_box.addItems(cd.PLOT_TYPES)
        app_grid.addWidget(QLabel("Plot type:"), 1, 0)
        app_grid.addWidget(self.plottype_box, 1, 1)

        self.markersize_edit = QLineEdit("6")
        self.markersize_edit.setFixedWidth(64)
        app_grid.addWidget(QLabel("Marker size:"), 1, 2)
        app_grid.addWidget(self.markersize_edit, 1, 3)

        self.grid_cb = QCheckBox("Grid")
        self.grid_cb.setChecked(True)
        app_grid.addWidget(self.grid_cb, 2, 0, 1, 2)

        self.legend_cb = QCheckBox("Legend")
        self.legend_cb.setChecked(True)
        app_grid.addWidget(self.legend_cb, 2, 2, 1, 2)

        self.legend_loc_box = QComboBox()
        self.legend_loc_box.addItems(cd.LEGEND_LOCS)
        app_grid.addWidget(QLabel("Location:"), 3, 0)
        app_grid.addWidget(self.legend_loc_box, 3, 1)

        self.marker_box = QComboBox()
        self.marker_box.addItems([m or "(none)" for m in cd.MARKERS])
        app_grid.addWidget(QLabel("Marker:"), 3, 2)
        app_grid.addWidget(self.marker_box, 3, 3)

        self.linestyle_box = QComboBox()
        self.linestyle_box.addItems(cd.LINESTYLES)
        app_grid.addWidget(QLabel("Line:"), 4, 0)
        app_grid.addWidget(self.linestyle_box, 4, 1)

        size_row = QHBoxLayout()
        self.figw_edit = QLineEdit("9")
        self.figw_edit.setFixedWidth(56)
        self.figh_edit = QLineEdit("6")
        self.figh_edit.setFixedWidth(56)
        size_row.addWidget(self.figw_edit)
        size_row.addWidget(QLabel("×"))
        size_row.addWidget(self.figh_edit)
        size_row.addStretch(1)
        size_wrap = QWidget()
        size_wrap.setLayout(size_row)
        size_row.setContentsMargins(0, 0, 0, 0)
        app_grid.addWidget(QLabel("Figure size (in):"), 4, 2)
        app_grid.addWidget(size_wrap, 4, 3)
        layout.addWidget(app)

        # ---- 曲线拟合 ----
        fit_frame = QFrame()
        fit_frame.setObjectName("formBox")
        fit_grid = QGridLayout(fit_frame)
        fit_grid.setContentsMargins(10, 8, 10, 8)
        fit_grid.setSpacing(6)
        fit_grid.addWidget(_label("Curve fitting"), 0, 0, 1, 4)

        self.fit_box = QComboBox()
        for kind in fit_mod.FIT_KINDS:
            self.fit_box.addItem(fit_mod.FIT_LABELS[kind], kind)
        fit_grid.addWidget(QLabel("Model:"), 1, 0)
        fit_grid.addWidget(self.fit_box, 1, 1, 1, 3)

        self.fit_hint = QLabel(
            "A dashed line is drawn per series, and the equation with R² "
            "(coefficient of determination) is shown on the plot. R² is "
            "undefined when y is constant.")
        self.fit_hint.setObjectName("pageSubtitle")
        self.fit_hint.setWordWrap(True)
        fit_grid.addWidget(self.fit_hint, 2, 0, 1, 4)
        self.peak_options = QFrame()
        peak_grid = QGridLayout(self.peak_options)
        peak_grid.setContentsMargins(0, 4, 0, 0)
        self.fit_initial_edits = {}
        for row, (name, label) in enumerate((
                ("background", "Background y0:"), ("amplitude", "Peak height A:"),
                ("center", "Center x0:"), ("width", "Width:"))):
            field_label = QLabel(label)
            if name == "width":
                self.fit_width_label = field_label
            edit = _field("auto")
            edit.setObjectName(f"fit_initial_{name}")
            edit.setToolTip("Optional initial guess in the original data units; shared by selected series. Blank = automatic.")
            self.fit_initial_edits[name] = edit
            peak_grid.addWidget(field_label, row, 0)
            peak_grid.addWidget(edit, row, 1)
        self.fit_residuals_cb = QCheckBox("Show residuals (data − fit)")
        self.fit_residuals_cb.setChecked(True)
        peak_grid.addWidget(self.fit_residuals_cb, 4, 0, 1, 2)
        peak_note = QLabel("Initial guesses are optional. Center stays within the data; width is positive. ± values are approximate 1σ from local covariance, using equal weights.")
        peak_note.setWordWrap(True)
        peak_note.setObjectName("pageSubtitle")
        peak_grid.addWidget(peak_note, 5, 0, 1, 2)
        fit_grid.addWidget(self.peak_options, 3, 0, 1, 4)
        self.fit_box.currentIndexChanged.connect(self._on_fit_model_change)
        self._on_fit_model_change()
        layout.addWidget(fit_frame)

        layout.addStretch(1)
        scroll.setWidget(holder)
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)
        return page

    # ------------------------------------------------------------------ 交互
    def _on_fit_model_change(self, *_args) -> None:
        kind = self.fit_box.currentData()
        self.peak_options.setVisible(kind in fit_mod.PEAK_KINDS)
        self.fit_width_label.setText("gamma (HWHM):" if kind == "lorentzian" else "sigma:")

    def _on_mode_change(self, _checked=None) -> None:
        one_x = self.mode_one_x.isChecked()
        self.mode_pairs.setChecked(not one_x)
        self.onex_panel.setVisible(one_x)
        self.pairs_panel.setVisible(not one_x)

    def _on_layout_change(self, _checked=None) -> None:
        single = self.layout_single.isChecked()
        self.layout_separate.setChecked(not single)
        self.sharex_cb.setEnabled(not single)

    # ------------------------------------------------------------------ 文件
    def browse_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Select a data file", "",
            "CSV / TSV files (*.csv *.tsv *.txt);;All files (*)")
        if path:
            self.path_edit.setText(path)
            self.load_file()

    def load_file(self) -> None:
        """读 CSV：解析放后台，控件更新回主线程。

        几十万行的表解析要几十到几百毫秒，直接放在按钮槽里会卡住窗口
        （文件对话框关掉后有一段明显的停顿）。
        """
        path = self.path_edit.text().strip()
        if not path:
            return
        if not os.path.isfile(path):
            QMessageBox.warning(self, "Load error",
                                f"File not found:\n{path}")
            return

        self._cancel_fit()
        self._load_request = getattr(self, "_load_request", 0) + 1
        request = self._load_request
        self.info_label.setText("Loading…")

        def work():
            return cd.read_table(path)

        def done(df) -> None:
            if request != self._load_request:
                return                     # 又选了别的文件，丢弃这次
            self.df = df
            self.columns = cd.column_names(df)
            self.info_label.setText(cd.summary(df) + " loaded")
            self._populate_columns()

        def failed(msg: str) -> None:
            if request != self._load_request:
                return
            self.info_label.setText("Load failed")
            QMessageBox.critical(self, "Load error", msg)

        run_async(work, done, failed)

    def _populate_columns(self) -> None:
        cols = self.columns

        self.x_combo.blockSignals(True)
        self.x_combo.clear()
        self.x_combo.addItems(cols)
        self.x_combo.blockSignals(False)

        self.y_list.clear()
        for c in cols:
            QListWidgetItem(c, self.y_list)
        for c in cd.default_y_candidates(self.df):
            if c in cols:
                self.y_list.item(cols.index(c)).setSelected(True)

        for row in list(self._pair_rows):
            row.setParent(None)
            row.deleteLater()
        self._pair_rows.clear()

        if len(cols) >= 2:
            self.add_pair_row(cols[0], cols[1])
        if len(cols) >= 3:
            self.add_pair_row(cols[0], cols[2])

    # ------------------------------------------------------------------ 配对行
    def add_pair_row(self, x_default: str | None = None,
                     y_default: str | None = None) -> None:
        if not self.columns:
            QMessageBox.information(self, "No data", "Load a CSV file first.")
            return
        x_default = x_default or self.columns[0]
        y_default = y_default or (self.columns[1] if len(self.columns) > 1
                                  else self.columns[0])
        row = PairRow(self.columns, x_default, y_default, self.remove_pair_row)
        # 插在末尾的 stretch 之前
        self.pairs_layout.insertWidget(self.pairs_layout.count() - 1, row)
        self._pair_rows.append(row)

    def remove_pair_row(self, row: PairRow) -> None:
        if row in self._pair_rows:
            self._pair_rows.remove(row)
        row.setParent(None)
        row.deleteLater()

    # ------------------------------------------------------------------ 绘图
    def _collect_series(self):
        if self.df is None:
            raise ValueError("Load a CSV file first.")
        if self.mode_one_x.isChecked():
            y_cols = [item.text() for item in self.y_list.selectedItems()]
            return cd.build_series(self.df, mode="one_x",
                                   x_col=self.x_combo.currentText(),
                                   y_cols=y_cols)
        pairs = [_row.values() for _row in self._pair_rows]
        return cd.build_series(self.df, mode="pairs", pairs=pairs)

    def _build_spec(self) -> cd.PlotSpec:
        def f(edit: QLineEdit):
            return cd.parse_float(edit.text())

        try:
            kind = self.fit_box.currentData() or "none"
            initial = {}
            if kind in fit_mod.PEAK_KINDS:
                for name, edit in self.fit_initial_edits.items():
                    if edit.text().strip():
                        value = f(edit)
                        if value is None or not math.isfinite(value):
                            raise ValueError(f"Initial {name} must be a finite number.")
                        initial[name] = value
                if initial.get("width", 1.) <= 0:
                    raise ValueError("Initial width must be positive.")
            figw = f(self.figw_edit) or 9.0
            figh = f(self.figh_edit) or 6.0
            try:
                markersize = float(self.markersize_edit.text())
            except ValueError:
                markersize = 6.0
            marker_text = self.marker_box.currentText()
            return cd.PlotSpec(
                title=self.title_edit.text().strip(),
                xlabel=self.xlabel_edit.text().strip(),
                ylabel=self.ylabel_edit.text().strip(),
                xmin=f(self.xmin_edit), xmax=f(self.xmax_edit),
                ymin=f(self.ymin_edit), ymax=f(self.ymax_edit),
                xtick=f(self.xtick_edit), ytick=f(self.ytick_edit),
                logx=self.logx_cb.isChecked(),
                logy=self.logy_cb.isChecked(),
                grid=self.grid_cb.isChecked(),
                legend=self.legend_cb.isChecked(),
                legend_loc=self.legend_loc_box.currentText(),
                plot_type=self.plottype_box.currentText(),
                marker=None if marker_text in ("", "(none)") else marker_text,
                linestyle=self.linestyle_box.currentText(),
                markersize=markersize,
                figsize=(figw, figh),
                separate=self.layout_separate.isChecked(),
                sharex=self.sharex_cb.isChecked(),
                fit=kind,
                fit_initial=initial or None,
                fit_residuals=kind in fit_mod.PEAK_KINDS and self.fit_residuals_cb.isChecked(),
            )
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    def plot_data(self) -> None:
        self._cancel_fit()
        request = self._plot_request
        try:
            series = self._collect_series()
            spec = self._build_spec()
        except ValueError as exc:
            QMessageBox.warning(self, "Cannot plot", str(exc))
            return

        if spec.fit in fit_mod.PEAK_KINDS:
            # 只把数组和参数送到后台；所有 Matplotlib / Qt 更新仍在主线程。
            series = [(x.copy(), y.copy(), *rest) for x, y, *rest in series]
            self.plot_btn.setEnabled(False)
            self.plot_btn.setText("Fitting…")

            def work():
                results = []
                for x, y, *_ in series:
                    try:
                        results.append(fit_mod.fit(x, y, spec.fit, initial=spec.fit_initial))
                    except fit_mod.FitError as exc:
                        results.append(exc)
                return results

            def done(results):
                if request != self._plot_request or not isValid(self):
                    return
                self.plot_btn.setEnabled(True)
                self.plot_btn.setText("Plot")
                self._render_plot(series, spec, fit_results=results)

            def failed(message):
                if request != self._plot_request or not isValid(self):
                    return
                self.plot_btn.setEnabled(True)
                self.plot_btn.setText("Plot")
                QMessageBox.critical(self, "Fit error", message)

            run_async(work, done, failed)
            return
        self._render_plot(series, spec)

    def _render_plot(self, series, spec, *, fit_results=None):
        try:
            cd.render(self.figure, series, spec, fit_results=fit_results)
        except Exception as exc:
            QMessageBox.critical(self, "Plot error",
                                 f"Could not plot the selected data:\n\n{exc}")
            self.figure.clear()
            self.canvas.draw_idle()
            return
        self.canvas.draw_idle()

    def clear_plot(self) -> None:
        self._cancel_fit()
        self.figure.clear()
        self.canvas.draw_idle()

    def _cancel_fit(self) -> None:
        self._plot_request += 1
        self.plot_btn.setEnabled(True)
        self.plot_btn.setText("Plot")

    def cleanup(self) -> None:
        self._plot_request += 1
        self._load_request = getattr(self, "_load_request", 0) + 1

    def closeEvent(self, event) -> None:  # noqa: N802
        self.cleanup()
        super().closeEvent(event)
