"""Plotter：读 CSV/TSV 并画图。

计算与绘制在 core/csvdata.py（无 GUI 依赖，已用 Agg 后端验证）。
本页只负责把控件值填进 PlotSpec。

左侧两个标签页（Data & Series / Plot Settings），右侧 matplotlib 画布
带完整导航工具栏（缩放、平移、保存图片）。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
import os
import math

import matplotlib

matplotlib.use("QtAgg")

from matplotlib.backend_bases import MouseButton
from matplotlib.backends.backend_qtagg import (
    FigureCanvasQTAgg as FigureCanvas,
    NavigationToolbar2QT as NavigationToolbar,
)
from matplotlib.figure import Figure
from PySide6.QtCore import Qt, Signal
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


@dataclass(frozen=True)
class _Selection:
    """One X-range selection owned by the axes where it was dragged."""

    axes_index: int
    xmin: float
    xmax: float


class _PlotToolbar(NavigationToolbar):
    """Default X selection is independent of Matplotlib's zoom/pan modes."""

    def __init__(self, canvas, parent=None, *, on_selection=None,
                 on_home=None, valid_axes=None, on_mode_changed=None):
        self._on_selection = on_selection
        self._on_home = on_home
        self._valid_axes = valid_axes
        self._on_mode_changed = on_mode_changed
        self._select_x_active = False
        self._selection_drag = None
        super().__init__(canvas, parent)

    @property
    def selecting_x(self):
        return self._select_x_active

    def _notify_mode(self):
        if self._on_mode_changed is not None:
            self._on_mode_changed(self._select_x_active)

    def select_x(self):
        """Leave navigation modes and explicitly select an X interval."""
        self.cancel_pending_interactions()
        mode = getattr(self.mode, "name", str(self.mode)).lower()
        if mode == "pan":
            super().pan()
        elif mode == "zoom":
            super().zoom()
        self._select_x_active = True
        self._notify_mode()

    def pan(self, *args):
        self.cancel_pending_interactions()
        self._select_x_active = False
        super().pan(*args)
        self._notify_mode()

    def zoom(self, *args):
        self.cancel_pending_interactions()
        self._select_x_active = False
        super().zoom(*args)
        self._notify_mode()

    def _zoom_pan_handler(self, event):
        if not self._select_x_active:
            return super()._zoom_pan_handler(event)
        if event.name == "button_press_event":
            self._press_selection(event)
        elif event.name == "button_release_event":
            self._release_selection(event)

    def _press_selection(self, event):
        self.cancel_selection_drag()
        button = getattr(event.button, "value", event.button)
        ax = event.inaxes
        if (button != MouseButton.LEFT.value or ax is None
                or event.x is None or event.y is None
                or not self.canvas.widgetlock.available(self)
                or (self._valid_axes is not None and not self._valid_axes(ax))):
            return
        self.canvas.widgetlock(self)
        cid = self.canvas.mpl_connect("motion_notify_event", self._drag_selection)
        self._selection_drag = (ax, float(event.x), float(event.y), cid)

    def _drag_selection(self, event):
        if self._selection_drag is None or event.x is None:
            return
        ax, x0, _y0, _cid = self._selection_drag
        x1 = min(max(float(event.x), ax.bbox.x0), ax.bbox.x1)
        # Draw an X band: Y is deliberately not a selection criterion.
        self.draw_rubberband(event, x0, ax.bbox.y0, x1, ax.bbox.y1)

    def cancel_selection_drag(self):
        drag, self._selection_drag = self._selection_drag, None
        if drag is None:
            return
        self.canvas.mpl_disconnect(drag[3])
        if self.canvas.widgetlock.isowner(self):
            self.canvas.widgetlock.release(self)
        self.remove_rubberband()
        self.canvas.draw_idle()

    def _finish_pan_fallback(self, info) -> None:
        """Disconnect and reset a native pan drag if release_pan is absent."""
        try:
            self.canvas.mpl_disconnect(info.cid)
        except Exception:                            # noqa: BLE001
            pass
        mouse_move = getattr(self, "mouse_move", None)
        if callable(mouse_move):
            try:
                self._id_drag = self.canvas.mpl_connect(
                    "motion_notify_event", mouse_move)
            except Exception:                        # noqa: BLE001
                pass
        for ax in getattr(info, "axes", ()):
            try:
                ax.end_pan()
            except Exception:                        # noqa: BLE001
                pass
        self._pan_info = None
        self.canvas.draw_idle()
        push_current = getattr(self, "push_current", None)
        if callable(push_current):
            try:
                push_current()
            except Exception:                        # noqa: BLE001
                pass

    def cancel_native_navigation(self) -> None:
        """Finish in-progress native Pan/Zoom drags, keeping the active tool."""
        pan_info = getattr(self, "_pan_info", None)
        if pan_info is not None:
            # release_pan() does not use the event argument. Calling it also
            # disconnects drag_pan, restores mouse_move, calls ax.end_pan(),
            # clears _pan_info and pushes the final view.
            release_pan = getattr(self, "release_pan", None)
            if callable(release_pan):
                try:
                    release_pan(None)
                except Exception:                    # noqa: BLE001
                    pass
            if getattr(self, "_pan_info", None) is not None:
                self._finish_pan_fallback(pan_info)

        zoom_info = getattr(self, "_zoom_info", None)
        if zoom_info is not None:
            cleanup = getattr(self, "_cleanup_post_zoom", None)
            if callable(cleanup):
                try:
                    cleanup()
                except Exception:                    # noqa: BLE001
                    pass
            if getattr(self, "_zoom_info", None) is not None:
                try:
                    self.canvas.mpl_disconnect(zoom_info.cid)
                except Exception:                    # noqa: BLE001
                    pass
                self.remove_rubberband()
                self._zoom_info = None
                self.canvas.draw_idle()

    def cancel_pending_interactions(self) -> None:
        self.cancel_selection_drag()
        self.cancel_native_navigation()

    def _release_selection(self, event):
        drag = self._selection_drag
        self.cancel_selection_drag()
        if drag is None or event.x is None or event.y is None:
            return
        ax, x0, y0, _cid = drag
        button = getattr(event.button, "value", event.button)
        if (button != MouseButton.LEFT.value
                or event.inaxes is not ax
                or not ax.bbox.contains(x0, y0)
                or not ax.bbox.contains(event.x, event.y)
                or abs(float(event.x)-x0) < 5
                or (self._valid_axes is not None and not self._valid_axes(ax))):
            return
        inverse = ax.transData.inverted()
        xmin = float(inverse.transform((x0, y0))[0])
        xmax = float(inverse.transform((event.x, event.y))[0])
        if not (math.isfinite(xmin) and math.isfinite(xmax)) or xmin == xmax:
            return
        if self._on_selection is not None:
            self._on_selection(ax, min(xmin, xmax), max(xmin, xmax))

    def home(self, *args):
        if self._on_home is not None:
            self._on_home()
            return
        super().home(*args)


# ======================================================================
# 一行 X/Y 对
# ======================================================================
class PairRow(QFrame):
    changed = Signal()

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
        self.x_box.currentIndexChanged.connect(
            lambda *_a: self.changed.emit())
        self.x_box.setFixedWidth(130)
        layout.addWidget(self.x_box)

        sep = QLabel("vs")
        sep.setObjectName("pageSubtitle")
        layout.addWidget(sep)

        self.y_box = QComboBox()
        self.y_box.addItems(columns)
        if y_default in columns:
            self.y_box.setCurrentText(y_default)
        self.y_box.currentIndexChanged.connect(
            lambda *_a: self.changed.emit())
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
        self._plot_series: list = []
        self._plot_spec: cd.PlotSpec | None = None
        self._data_axes: list = []
        self._selection: _Selection | None = None
        self._selection_overlay: list = []
        self._initial_views: list = []
        self._active_fit: dict | None = None
        self._fit_job: dict | None = None
        self._fit_job_token = 0
        self._fit_busy = False
        self._fit_busy_mode: str | None = None
        self._plot_fit_busy = False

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

        selection_box = QFrame()
        selection_box.setObjectName("formBox")
        selection_layout = QVBoxLayout(selection_box)
        selection_layout.setContentsMargins(10, 6, 10, 6)
        selection_layout.setSpacing(4)
        top_row = QHBoxLayout()
        self.selection_label = QLabel(
            "Series: —\nSelected X range: No selection\n"
            "Valid points: 0\nDistinct X: 0")
        self.selection_label.setWordWrap(True)
        top_row.addWidget(self.selection_label, 1)
        self.select_x_btn = QPushButton("Select X")
        self.select_x_btn.setCheckable(True)
        self.select_x_btn.setToolTip(
            "Left-drag to select an X interval without changing the view. "
            "Use the toolbar Zoom or Pan tools explicitly to change the view.")
        top_row.addWidget(self.select_x_btn, 0, Qt.AlignmentFlag.AlignTop)
        self.clear_selection_btn = QPushButton("Clear selection")
        self.clear_selection_btn.setObjectName("ghost")
        self.clear_selection_btn.setToolTip(
            "Clear the selected X range and disable Fit selected X range; "
            "the current plot view is kept.")
        top_row.addWidget(self.clear_selection_btn, 0, Qt.AlignmentFlag.AlignTop)
        selection_layout.addLayout(top_row)
        self.selection_reason_label = QLabel("")
        self.selection_reason_label.setObjectName("pageSubtitle")
        self.selection_reason_label.setWordWrap(True)
        selection_layout.addWidget(self.selection_reason_label)
        right_layout.addWidget(selection_box)

        self.toolbar = _PlotToolbar(
            self.canvas, right,
            on_selection=self._on_box_selected,
            on_home=self._home_view,
            valid_axes=self._is_data_axes,
            on_mode_changed=self._on_selection_mode_changed)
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
        self.x_combo.currentIndexChanged.connect(
            self._on_series_definition_changed)
        self.y_list.itemSelectionChanged.connect(
            self._on_series_definition_changed)
        self.fit_full_btn.clicked.connect(lambda: self._start_fit("full"))
        self.fit_selected_btn.clicked.connect(
            lambda: self._start_fit("selection"))
        self.clear_selection_btn.clicked.connect(self._clear_selection)
        self.select_x_btn.clicked.connect(self._activate_selection_mode)
        self.fit_series_box.currentIndexChanged.connect(
            self._on_fit_series_changed)
        self._update_selection_display()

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
            "Fit full data uses the complete valid data of all plotted series. "
            "Fit selected X range uses only the current Fit series inside the "
            "selected raw X interval. Select X never changes the view; "
            "Zoom/Pan are explicit navigation tools. "
            "A dashed fit line and the equation/R² note are shown on the plot.")
        self.fit_hint.setObjectName("pageSubtitle")
        self.fit_hint.setWordWrap(True)
        fit_grid.addWidget(self.fit_hint, 2, 0, 1, 4)

        fit_grid.addWidget(QLabel("Fit series:"), 3, 0)
        self.fit_series_box = QComboBox()
        self.fit_series_box.setToolTip(
            "Series used by Fit selected X range and shown in the selection "
            "status.")
        fit_grid.addWidget(self.fit_series_box, 3, 1, 1, 3)

        fit_buttons = QHBoxLayout()
        self.fit_full_btn = QPushButton("Fit full data")
        self.fit_selected_btn = QPushButton("Fit selected X range")
        self.fit_full_btn.setToolTip(
            "Fit all currently plotted series using their complete valid data. "
            "Box selection, zoom, pan and the dragged Y range do not restrict "
            "this fit.")
        self.fit_selected_btn.setToolTip(
            "Fit only the current Fit series using raw data with "
            "xmin <= x <= xmax from Select X. Selection does not zoom; "
            "Y is not used to truncate peaks or baselines.")
        fit_buttons.addWidget(self.fit_full_btn)
        fit_buttons.addWidget(self.fit_selected_btn)
        fit_buttons.addStretch(1)
        fit_grid.addLayout(fit_buttons, 4, 0, 1, 4)

        self.fit_status_label = QLabel("No fit yet.")
        self.fit_status_label.setObjectName("pageSubtitle")
        self.fit_status_label.setWordWrap(True)
        fit_grid.addWidget(self.fit_status_label, 5, 0, 1, 4)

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
        fit_grid.addWidget(self.peak_options, 6, 0, 1, 4)
        self.fit_box.currentIndexChanged.connect(self._on_fit_model_change)
        self.fit_box.currentIndexChanged.connect(self._on_fit_config_changed)
        self.fit_residuals_cb.toggled.connect(self._on_fit_config_changed)
        for edit in self.fit_initial_edits.values():
            edit.textChanged.connect(self._on_fit_config_changed)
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

    def _fit_options(self):
        kind = self.fit_box.currentData() or "none"
        initial = {}
        if kind in fit_mod.PEAK_KINDS:
            for name, edit in self.fit_initial_edits.items():
                if edit.text().strip():
                    value = cd.parse_float(edit.text())
                    if value is None or not math.isfinite(value):
                        raise ValueError(
                            f"Initial {name} must be a finite number.")
                    initial[name] = value
            if initial.get("width", 1.) <= 0:
                raise ValueError("Initial width must be positive.")
        return kind, initial or None

    def _fit_signature(self):
        """Identity of the data/model/plot inputs a background fit froze."""
        kind = self.fit_box.currentData() or "none"
        initial = ()
        if kind in fit_mod.PEAK_KINDS:
            initial = tuple((name, edit.text().strip())
                            for name, edit in self.fit_initial_edits.items())
        pairs = tuple(row.values() for row in self._pair_rows)
        y_cols = (tuple(item.text() for item in self.y_list.selectedItems())
                  if self.mode_one_x.isChecked() else ())
        df_state = None
        if self.df is not None:
            df_state = (id(self.df), tuple(self.columns),
                        tuple(self.df.shape))
        return (df_state, kind, initial, self.fit_residuals_cb.isChecked(),
                self.mode_one_x.isChecked(), self.x_combo.currentText(),
                y_cols, pairs, self.layout_separate.isChecked(),
                self.sharex_cb.isChecked())

    # ------------------------------------------------------------------ 选区
    def _is_data_axes(self, ax) -> bool:
        return ax in self._data_axes

    def _capture_views(self) -> list:
        views = []
        for ax in self._data_axes:
            try:
                views.append((tuple(ax.get_xlim()), tuple(ax.get_ylim())))
            except Exception:                        # noqa: BLE001
                return []
        return views

    def _restore_views(self, views) -> None:
        for ax, (xlim, ylim) in zip(self._data_axes, views):
            try:
                ax.set_xlim(xlim)
                ax.set_ylim(ylim)
            except Exception:                        # noqa: BLE001
                pass

    def _home_view(self) -> None:
        """Restore this plot's initial view; selection/fit state is untouched."""
        self.toolbar.cancel_pending_interactions()
        if self._initial_views and len(self._initial_views) == len(self._data_axes):
            self._restore_views(self._initial_views)
            self.canvas.draw_idle()

    def _activate_selection_mode(self, *_args) -> None:
        self.toolbar.select_x()

    def _on_selection_mode_changed(self, active) -> None:
        self.select_x_btn.setChecked(active)

    @staticmethod
    def _fmt_num(value: float) -> str:
        return f"{float(value):.8g}"

    def _fit_series_index(self) -> int | None:
        index = self.fit_series_box.currentIndex()
        if 0 <= index < len(self._plot_series):
            return index
        return None

    def _series_axes_index(self, series_index: int) -> int | None:
        if self._plot_spec is None:
            return None
        return series_index if self._plot_spec.separate else 0

    def _axes_label(self, axes_index: int) -> str:
        if self._plot_spec is not None and self._plot_spec.separate:
            if 0 <= axes_index < len(self._plot_series):
                return (f"axes {axes_index + 1}: "
                        f"{self._plot_series[axes_index][2]}")
            return f"axes {axes_index + 1}"
        return "combined axes"

    def _populate_fit_series(self, series) -> None:
        labels = [item[2] for item in series]
        current = self.fit_series_box.currentText()
        self.fit_series_box.blockSignals(True)
        try:
            self.fit_series_box.clear()
            self.fit_series_box.addItems(labels)
            index = self.fit_series_box.findText(current)
            if index < 0 and labels:
                index = 0
            self.fit_series_box.setCurrentIndex(index)
        finally:
            self.fit_series_box.blockSignals(False)

    def _update_selection_display(self) -> None:
        if not hasattr(self, "selection_label"):
            return
        series = self._plot_series
        fit_index = self._fit_series_index()
        series_label = series[fit_index][2] if fit_index is not None else "—"
        selection = self._selection
        range_text = "No selection"
        points_text = "Valid points: 0"
        distinct_text = "Distinct X: 0"
        point_error = None

        if selection is not None:
            range_text = (f"{self._fmt_num(selection.xmin)} … "
                          f"{self._fmt_num(selection.xmax)}")
            if fit_index is not None:
                try:
                    _xf, _yf, count, distinct = fit_mod.select_x_range(
                        series[fit_index][0], series[fit_index][1],
                        selection.xmin, selection.xmax)
                    points_text = f"Valid points: {count}"
                    distinct_text = f"Distinct X: {distinct}"
                except fit_mod.FitError as exc:
                    point_error = str(exc)

        self.selection_label.setText(
            f"Series: {series_label}\nSelected X range: {range_text}\n"
            f"{points_text}\n{distinct_text}")

        has_plot = bool(series) and self._plot_spec is not None
        model = self.fit_box.currentData() or "none"
        busy = self._fit_busy or self._plot_fit_busy
        if not has_plot:
            reason = "Plot data first."
        elif model in ("", "none"):
            reason = "Choose a fit model."
        elif selection is None:
            reason = "No selection: choose Select X and left-drag on the plot."
        elif fit_index is None:
            reason = "No Fit series is selected."
        elif self._series_axes_index(fit_index) != selection.axes_index:
            reason = (f"Fit series '{series_label}' is not on the selected "
                      f"axes ({self._axes_label(selection.axes_index)}); "
                      f"choose a series on that axes or drag a new box.")
        elif point_error:
            reason = point_error
        else:
            reason = (f"Fit series: {series_label}; selected raw X range "
                      f"{self._fmt_num(selection.xmin)} … "
                      f"{self._fmt_num(selection.xmax)}.")
        self.selection_reason_label.setText(reason)

        full_enabled = (has_plot and model not in ("", "none")
                        and not busy)
        selected_enabled = (
            full_enabled and selection is not None and fit_index is not None
            and self._series_axes_index(fit_index) == selection.axes_index)
        self.fit_full_btn.setEnabled(full_enabled)
        self.fit_selected_btn.setEnabled(selected_enabled)
        self.clear_selection_btn.setEnabled(selection is not None)
        self.select_x_btn.setEnabled(has_plot)

        self.fit_full_btn.setText(
            "Fitting…" if self._fit_busy_mode == "full" else "Fit full data")
        self.fit_selected_btn.setText(
            "Fitting…" if self._fit_busy_mode == "selection"
            else "Fit selected X range")
        if not has_plot:
            full_tip = "Plot data first."
        elif model in ("", "none"):
            full_tip = "Choose a fit model."
        else:
            full_tip = ("Fit all currently plotted series using their complete "
                        "valid data. Selection, display zoom and pan do not "
                        "restrict this fit.")
        self.fit_full_btn.setToolTip(full_tip)

        if not has_plot:
            selected_tip = "Plot data first."
        elif model in ("", "none"):
            selected_tip = "Choose a fit model."
        elif selection is None:
            selected_tip = ("No selection. Choose Select X and left-drag to select "
                            "an X range.")
        elif fit_index is None:
            selected_tip = "No Fit series is selected."
        elif self._series_axes_index(fit_index) != selection.axes_index:
            selected_tip = reason
        elif point_error:
            selected_tip = point_error
        else:
            selected_tip = (
                f"Fit {series_label} only using raw data with "
                f"{self._fmt_num(selection.xmin)} <= x <= "
                f"{self._fmt_num(selection.xmax)}. Selection does not zoom "
                f"and Y is not a data filter.")
        self.fit_selected_btn.setToolTip(selected_tip)

        if self._fit_busy_mode:
            status = ("Fitting selected X range…"
                      if self._fit_busy_mode == "selection"
                      else "Fitting full data…")
        elif self._active_fit is None:
            status = "No fit yet."
        else:
            state = self._active_fit
            prefix = "STALE — " if state.get("stale") else ""
            if state.get("mode") == "full":
                labels = state.get("series_labels") or []
                status = (prefix + f"Full data fit — model: "
                          f"{state.get('kind', '?')}; series: "
                          f"{', '.join(labels) if labels else '—'}")
            else:
                lo, hi = state.get("range") or (math.nan, math.nan)
                status = (
                    prefix + f"Selected X range fit — series: "
                    f"{state.get('series_label', '?')}; model: "
                    f"{state.get('kind', '?')}; X: {self._fmt_num(lo)} … "
                    f"{self._fmt_num(hi)}; N={state.get('n', 0)}; "
                    f"distinct X={state.get('distinct', 0)}")
            if state.get("outcome"):
                status += f"; {state['outcome']}"
            if state.get("stale") and state.get("stale_reason"):
                status += f" ({state['stale_reason']})"
        self.fit_status_label.setText(status)

    def _mark_fit_artists_stale(self) -> None:
        for ax in self.figure.axes:
            for text in ax.texts:
                if text.get_gid() == "plotter-fit-note":
                    current = text.get_text()
                    if not current.startswith("[STALE]"):
                        text.set_text("[STALE] " + current)
                    text.set_alpha(0.55)
            for line in ax.lines:
                if line.get_gid() in ("plotter-fit-line",
                                      "plotter-fit-residual"):
                    line.set_alpha(0.3)
        self.canvas.draw_idle()

    def _mark_selection_fit_stale(self, reason: str) -> None:
        state = self._active_fit
        if not state or state.get("mode") != "selection":
            return
        state["stale"] = True
        state["stale_reason"] = reason
        self._mark_fit_artists_stale()
        self._update_selection_display()

    def _invalidate_fit_job(self) -> None:
        self._fit_job_token += 1
        self._fit_job = None
        self._fit_busy = False
        self._fit_busy_mode = None
        self._update_selection_display()

    def _on_fit_config_changed(self, *_args) -> None:
        # Cancel both explicit fits and the legacy Plot peak-fit job: model,
        # initial values and residuals are inputs to both paths.
        self._cancel_fit()
        self._mark_selection_fit_stale("fit model or initial settings changed")
        self._update_selection_display()

    def _on_fit_series_changed(self, *_args) -> None:
        self._invalidate_fit_job()
        self._mark_selection_fit_stale("Fit series changed")
        self._update_selection_display()

    def _on_series_definition_changed(self, *_args) -> None:
        # Data/X/Y/mode/layout changes invalidate the Plot background fit too.
        self._cancel_fit()
        if self._selection is not None:
            self._selection = None
            self._mark_selection_fit_stale("plotted series/data changed")
            self._remove_selection_overlay()
        self._update_selection_display()

    def _remove_selection_overlay(self) -> None:
        for artist in self._selection_overlay:
            try:
                if artist.axes is not None:
                    artist.remove()
            except Exception:                        # noqa: BLE001
                pass
        self._selection_overlay = []

    def _draw_selection_overlay(self) -> None:
        if self._selection is None or not self._data_axes:
            return
        index = self._selection.axes_index
        if not 0 <= index < len(self._data_axes):
            return
        ax = self._data_axes[index]
        if ax not in self.figure.axes:
            return
        views = self._capture_views()
        try:
            span = ax.axvspan(
                self._selection.xmin, self._selection.xmax,
                color="#4c78a8", alpha=0.12, lw=0, zorder=0,
                label="_nolegend_")
            self._selection_overlay.append(span)
            for bound in (self._selection.xmin, self._selection.xmax):
                line = ax.axvline(
                    bound, color="#4c78a8", linestyle="--", linewidth=0.8,
                    alpha=0.55, zorder=0.5, label="_nolegend_")
                self._selection_overlay.append(line)
        except Exception:                            # noqa: BLE001
            pass
        self._restore_views(views)
        self.canvas.draw_idle()

    def _on_box_selected(self, ax, xmin: float, xmax: float) -> None:
        if ax not in self._data_axes:
            return
        if xmin > xmax:
            xmin, xmax = xmax, xmin
        if not (math.isfinite(xmin) and math.isfinite(xmax)) or xmin >= xmax:
            return
        self._selection = _Selection(
            self._data_axes.index(ax), float(xmin), float(xmax))
        self._mark_selection_fit_stale("selection changed")
        self._invalidate_fit_job()
        self._remove_selection_overlay()
        self._draw_selection_overlay()
        self._update_selection_display()

    def _clear_selection(self) -> None:
        self._invalidate_fit_job()
        if self._selection is not None:
            self._selection = None
            self._mark_selection_fit_stale("selection cleared")
            self._remove_selection_overlay()
        self._update_selection_display()

    def _show_fit_error(self, message: str) -> None:
        self.fit_status_label.setText(f"Fit selected X range failed: {message}")
        QMessageBox.warning(self, "Cannot fit", message)

    @staticmethod
    def _copy_series_snapshot(series):
        def copy_value(value):
            copier = getattr(value, "copy", None)
            if callable(copier):
                try:
                    return copier()
                except Exception:                    # noqa: BLE001
                    pass
            return copy.deepcopy(value)
        return [(copy_value(x), copy_value(y), label, xcol, ycol)
                for x, y, label, xcol, ycol in series]

    def _start_fit(self, mode: str) -> None:
        if self._fit_busy or self._plot_fit_busy:
            return
        if not self._plot_series or self._plot_spec is None:
            QMessageBox.warning(self, "Cannot fit", "Plot data first.")
            return
        try:
            kind, initial = self._fit_options()
        except ValueError as exc:
            QMessageBox.warning(self, "Cannot fit", str(exc))
            return
        if kind in ("", "none"):
            QMessageBox.warning(self, "Cannot fit", "Choose a fit model first.")
            return

        selection = self._selection
        fit_index = self._fit_series_index()
        target_label = None
        range_snapshot = None
        n_snapshot = distinct_snapshot = None
        x_work = y_work = None
        if mode == "selection":
            if selection is None:
                QMessageBox.warning(
                    self, "Cannot fit",
                    "No selection. Choose Select X and left-drag to select "
                    "an X range.")
                return
            if fit_index is None:
                QMessageBox.warning(
                    self, "Cannot fit", "No Fit series is selected.")
                return
            if self._series_axes_index(fit_index) != selection.axes_index:
                QMessageBox.warning(
                    self, "Cannot fit",
                    f"Fit series '{self._plot_series[fit_index][2]}' is not on "
                    f"the selected axes ({self._axes_label(selection.axes_index)}).")
                return
            target_label = self._plot_series[fit_index][2]
            try:
                x_work, y_work, n_snapshot, distinct_snapshot = (
                    fit_mod.select_x_range(
                        self._plot_series[fit_index][0],
                        self._plot_series[fit_index][1],
                        selection.xmin, selection.xmax))
            except fit_mod.FitError as exc:
                self._show_fit_error(str(exc))
                return
            needed = fit_mod.required_distinct_x(kind)
            if (n_snapshot < needed
                    or distinct_snapshot < needed):
                range_text = (f"{self._fmt_num(selection.xmin)} … "
                              f"{self._fmt_num(selection.xmax)}")
                self._show_fit_error(
                    f"Selected X range {range_text} for series "
                    f"'{target_label}' has {n_snapshot} valid point(s) and "
                    f"{distinct_snapshot} distinct X value(s); {kind} needs at "
                    f"least {needed} distinct X values. The range was not "
                    f"expanded and full data was not used.")
                return
            x_work = x_work.copy()
            y_work = y_work.copy()
            range_snapshot = (selection.xmin, selection.xmax)
            selection_snapshot = selection

        spec = copy.deepcopy(self._plot_spec)
        spec.fit = kind
        spec.fit_initial = copy.deepcopy(initial)
        spec.fit_residuals = (
            kind in fit_mod.PEAK_KINDS
            and self.fit_residuals_cb.isChecked())
        if mode == "selection":
            spec.fit_series_index = fit_index
            spec.fit_x_range = range_snapshot
        else:
            spec.fit_series_index = None
            spec.fit_x_range = None
            selection_snapshot = None
        series_snapshot = self._copy_series_snapshot(self._plot_series)
        signature = self._fit_signature()

        # Cancel any plot-background fit or previous explicit fit before the
        # new token is issued.  Results from older tokens are ignored.
        self._cancel_fit()
        self._fit_job_token += 1
        token = self._fit_job_token
        self._fit_job = {"token": token, "mode": mode}
        self._fit_busy = True
        self._fit_busy_mode = mode
        self._update_selection_display()

        def work():
            if mode == "selection":
                try:
                    result = fit_mod.fit(
                        x_work, y_work, kind, initial=initial)
                except fit_mod.FitError as exc:
                    result = exc
                results = [None] * len(series_snapshot)
                results[fit_index] = result
                return results
            results = []
            for x, y, *_rest in series_snapshot:
                try:
                    results.append(fit_mod.fit(x, y, kind, initial=initial))
                except fit_mod.FitError as exc:
                    results.append(exc)
            return results

        def done(results):
            if token != self._fit_job_token or not isValid(self):
                return
            if signature != self._fit_signature():
                self._fit_job = None
                self._fit_busy = False
                self._fit_busy_mode = None
                self._update_selection_display()
                return
            self._fit_job = None
            self._fit_busy = False
            self._fit_busy_mode = None
            if mode == "selection":
                result = results[fit_index]
                outcome = ("ok" if not isinstance(result, fit_mod.FitError)
                           else f"failed: {result}")
                state = {
                    "mode": "selection", "kind": kind,
                    "series_index": fit_index,
                    "series_label": target_label,
                    "range": range_snapshot,
                    "n": n_snapshot, "distinct": distinct_snapshot,
                    "stale": False, "stale_reason": "",
                    "outcome": outcome, "result": result,
                    "selection": selection_snapshot,
                }
            else:
                errors = [r for r in results
                          if isinstance(r, fit_mod.FitError)]
                outcome = ("ok" if not errors else
                           f"{len(errors)} of {len(results)} series failed: "
                           f"{errors[0]}")
                state = {
                    "mode": "full", "kind": kind,
                    "series_labels": [item[2] for item in series_snapshot],
                    "stale": False, "stale_reason": "",
                    "outcome": outcome, "results": results,
                }
            self._render_plot(
                series_snapshot, spec, fit_results=results,
                preserve_view=True, new_plot=False, fit_state=state)

        def failed(message):
            if token != self._fit_job_token or not isValid(self):
                return
            self._fit_job = None
            self._fit_busy = False
            self._fit_busy_mode = None
            self._update_selection_display()
            QMessageBox.critical(self, "Fit error", message)

        run_async(work, done, failed)

    def _on_mode_change(self, _checked=None) -> None:
        one_x = self.mode_one_x.isChecked()
        self.mode_pairs.setChecked(not one_x)
        self.onex_panel.setVisible(one_x)
        self.pairs_panel.setVisible(not one_x)
        self._on_series_definition_changed()

    def _on_layout_change(self, _checked=None) -> None:
        single = self.layout_single.isChecked()
        self.layout_separate.setChecked(not single)
        self.sharex_cb.setEnabled(not single)
        self._on_series_definition_changed()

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
            self._invalidate_fit_job()
            if self._selection is not None:
                self._selection = None
                self._mark_selection_fit_stale("data file changed")
                self._remove_selection_overlay()
            self.df = df
            self.columns = cd.column_names(df)
            self.info_label.setText(cd.summary(df) + " loaded")
            self._populate_columns()
            self._update_selection_display()

        def failed(msg: str) -> None:
            if request != self._load_request:
                return
            self.info_label.setText("Load failed")
            QMessageBox.critical(self, "Load error", msg)

        run_async(work, done, failed)

    def _populate_columns(self) -> None:
        self._on_series_definition_changed()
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
        row.changed.connect(self._on_series_definition_changed)
        # 插在末尾的 stretch 之前
        self.pairs_layout.insertWidget(self.pairs_layout.count() - 1, row)
        self._pair_rows.append(row)
        self._on_series_definition_changed()

    def remove_pair_row(self, row: PairRow) -> None:
        if row in self._pair_rows:
            self._pair_rows.remove(row)
        row.setParent(None)
        row.deleteLater()
        self._on_series_definition_changed()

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
            kind, initial = self._fit_options()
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
            signature = self._fit_signature()
            self.plot_btn.setEnabled(False)
            self.plot_btn.setText("Fitting…")
            self._plot_fit_busy = True
            self._update_selection_display()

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
                if signature != self._fit_signature():
                    self._plot_fit_busy = False
                    self.plot_btn.setEnabled(True)
                    self.plot_btn.setText("Plot")
                    self._update_selection_display()
                    return
                self._plot_fit_busy = False
                self.plot_btn.setEnabled(True)
                self.plot_btn.setText("Plot")
                state = self._full_fit_state(spec.fit, series, results)
                self._render_plot(series, spec, fit_results=results,
                                  new_plot=True, fit_state=state)

            def failed(message):
                if request != self._plot_request or not isValid(self):
                    return
                if signature != self._fit_signature():
                    self._plot_fit_busy = False
                    self.plot_btn.setEnabled(True)
                    self.plot_btn.setText("Plot")
                    self._update_selection_display()
                    return
                self._plot_fit_busy = False
                self.plot_btn.setEnabled(True)
                self.plot_btn.setText("Plot")
                self._update_selection_display()
                QMessageBox.critical(self, "Fit error", message)

            run_async(work, done, failed)
            return
        state = None
        if spec.fit not in ("", "none"):
            state = self._full_fit_state(spec.fit, series, None)
        self._render_plot(series, spec, new_plot=True, fit_state=state)

    def _full_fit_state(self, kind, series, results):
        labels = [item[2] for item in series]
        if results is None:
            outcome = ""
        else:
            errors = [item for item in results
                      if isinstance(item, fit_mod.FitError)]
            outcome = ("ok" if not errors else
                       f"{len(errors)} of {len(results)} series failed: "
                       f"{errors[0]}")
        return {
            "mode": "full", "kind": kind, "series_labels": labels,
            "stale": False, "stale_reason": "", "outcome": outcome,
            "results": results,
        }

    def _render_plot(self, series, spec, *, fit_results=None,
                     preserve_view=False, new_plot=True, fit_state=None):
        self.toolbar.cancel_pending_interactions()
        previous_views = self._capture_views() if preserve_view else []
        self._selection_overlay = []
        try:
            axes = cd.render(self.figure, series, spec,
                             fit_results=fit_results)
        except Exception as exc:
            QMessageBox.critical(self, "Plot error",
                                 f"Could not plot the selected data:\n\n{exc}")
            self.figure.clear()
            self.canvas.draw_idle()
            self._plot_series = []
            self._plot_spec = None
            self._data_axes = []
            self._selection = None
            self._active_fit = None
            self._initial_views = []
            self._selection_overlay = []
            self._populate_fit_series([])
            self._update_selection_display()
            return
        self._data_axes = list(axes or [])
        self._plot_series = series
        self._plot_spec = copy.deepcopy(spec)
        self._active_fit = fit_state
        if (preserve_view and previous_views
                and len(previous_views) == len(self._data_axes)):
            self._restore_views(previous_views)
        if new_plot:
            self._initial_views = self._capture_views()
        elif (not self._initial_views
              or len(self._initial_views) != len(self._data_axes)):
            self._initial_views = self._capture_views()
        self._populate_fit_series(series)
        if (self._selection is not None
                and self._selection.axes_index >= len(self._data_axes)):
            self._selection = None
        self.toolbar.update()
        if new_plot:
            self._activate_selection_mode()
        self._draw_selection_overlay()
        self.canvas.draw_idle()
        self._update_selection_display()

    def clear_plot(self) -> None:
        self.toolbar.cancel_pending_interactions()
        self._cancel_fit()
        self._selection = None
        self._selection_overlay = []
        self._active_fit = None
        self._plot_series = []
        self._plot_spec = None
        self._data_axes = []
        self._initial_views = []
        self.fit_series_box.blockSignals(True)
        self.fit_series_box.clear()
        self.fit_series_box.blockSignals(False)
        self.figure.clear()
        self.toolbar.update()
        self.canvas.draw_idle()
        self._update_selection_display()

    def _cancel_fit(self) -> None:
        self._plot_request += 1
        self._plot_fit_busy = False
        self.plot_btn.setEnabled(True)
        self.plot_btn.setText("Plot")
        self._invalidate_fit_job()

    def cleanup(self) -> None:
        self.toolbar.cancel_pending_interactions()
        self._plot_request += 1
        self._load_request = getattr(self, "_load_request", 0) + 1
        self._fit_job_token += 1
        self._fit_job = None
        self._fit_busy = False
        self._fit_busy_mode = None
        self._plot_fit_busy = False

    def closeEvent(self, event) -> None:  # noqa: N802
        self.cleanup()
        super().closeEvent(event)
