"""Interactive single-Lorentzian fitting workbench. Python 3 + Tkinter.

Run: ``python -m calculators.lorentzian_fit_app``
Dependencies: numpy pandas scipy matplotlib (Tkinter ships with most Python
installs).

This window is deliberately independent of the PySide6 application: it is
launched as a separate process, exactly like the device GUIs under
``devicegui/``. The calculators hub only starts it; nothing here imports Qt.
"""

from pathlib import Path
from threading import Thread
from queue import Queue, Empty
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import numpy as np
import pandas as pd
from scipy.optimize import curve_fit

from matplotlib.figure import Figure
from matplotlib.backends.backend_tkagg import (
    FigureCanvasTkAgg,
    NavigationToolbar2Tk,
)
from matplotlib.widgets import SpanSelector

NAMES = ("Baseline y0", "Amplitude A", "Center x0", "HWHM gamma")


def lorentzian(x, y0, A, x0, gamma):
    return y0 + A / (1 + ((x - x0) / gamma) ** 2)


def initial_guess(x, y):
    span = np.ptp(x)
    n = max(1, len(x) // 10)
    y0 = np.median(np.r_[y[:n], y[-n:]])
    i = np.argmax(np.abs(y - y0))
    A = y[i] - y0
    # Walk outward from the dominant feature and interpolate the first
    # bracketing crossing. Do not search distant noisy points for a match.
    half = y0 + A / 2
    sign = np.sign(A)

    def crossing(direction):
        j = i
        while 0 <= j + direction < len(x):
            k = j + direction
            if sign * (y[k] - half) <= 0:
                if y[k] == y[j]:
                    return float(x[k])
                return float(
                    x[j] + (half - y[j]) * (x[k] - x[j]) / (y[k] - y[j])
                )
            j = k
        return None

    left, right = crossing(-1), crossing(1)
    if left is not None and right is not None and right > left:
        gamma = (right - left) / 2
    elif left is not None and x[i] > left:
        gamma = x[i] - left
    elif right is not None and right > x[i]:
        gamma = right - x[i]
    else:
        gamma = span / 10
    return np.array([y0, A, x[i], max(gamma, span * 1e-6)])


def validate_data(x, y):
    if len(np.unique(x)) < 5 or np.ptp(y) == 0:
        raise ValueError(
            "Select at least five distinct x values with nonconstant y data."
        )


def default_bounds(x):
    return (
        np.array([-np.inf, -np.inf, x.min(), np.ptp(x) * 1e-12]),
        np.array([np.inf, np.inf, x.max(), np.inf]),
    )


def validate_bounds(lower, upper):
    lower, upper = np.asarray(lower, float), np.asarray(upper, float)
    for i, name in enumerate(NAMES):
        if np.isnan(lower[i]) or np.isnan(upper[i]) or lower[i] >= upper[i]:
            raise ValueError(
                f"{name}: minimum must be strictly below maximum. "
                f"Use Lock for a fixed value."
            )
    if not np.isfinite(lower[3]) or lower[3] <= 0:
        raise ValueError("HWHM minimum must be finite and strictly positive.")
    return lower, upper


def prepare_start(p, locked, lower, upper):
    """Project free starting values into the bounds; never change locked ones."""
    p = np.asarray(p, float).copy()
    locked = np.asarray(locked, bool)
    if not np.all(np.isfinite(p)) or p[3] <= 0:
        raise ValueError("Parameters must be finite and HWHM must be positive.")
    outside = (p < lower) | (p > upper)
    if np.any(outside & locked):
        names = ", ".join(NAMES[i] for i in np.flatnonzero(outside & locked))
        raise ValueError(
            f"Locked values outside bounds: {names}. Change the value, "
            f"bounds, or unlock."
        )
    adjusted = [NAMES[i] for i in np.flatnonzero(outside & ~locked)]
    p[~locked] = np.clip(p[~locked], lower[~locked], upper[~locked])
    return p, adjusted


def fit_warnings(x, p, errors, locked, lower, upper):
    dx = np.median(np.diff(np.unique(x)))
    notes = []
    if p[3] < dx and not np.isclose(p[3], dx, rtol=1e-9, atol=0):
        notes.append(
            f"FWHM < 2 sampling intervals (median dx={dx:.5g}); "
            f"linewidth may be unresolved."
        )
    if not x.min() <= p[2] <= x.max():
        notes.append("Center outside selected data; fit relies on extrapolation.")
    active = []
    for i in np.flatnonzero(~np.asarray(locked, bool)):
        # Compare offsets rather than absolute frequency to avoid a large
        # tolerance in Hz.
        scale = np.ptp(x) if i in (2, 3) else max(abs(p[i]), 1e-100)
        atol = max(1e-7 * scale, 8 * abs(np.spacing(p[i])))
        if np.isfinite(lower[i]) and abs(p[i] - lower[i]) <= atol:
            active.append(NAMES[i] + " min")
        elif np.isfinite(upper[i]) and abs(p[i] - upper[i]) <= atol:
            active.append(NAMES[i] + " max")
    if active:
        notes.append(
            "At/near bound: " + ", ".join(active) + ". "
            "Uncertainties may be unreliable."
        )
    free = ~np.asarray(locked, bool)
    if np.any(~np.isfinite(errors[free])) or any(
        free[i] and errors[i] > abs(p[i]) for i in (1, 3)
    ):
        notes.append(
            "Large or unavailable amplitude/linewidth uncertainty "
            "(or other nonfinite uncertainty)."
        )
    return notes


def fit_model(x, y, p, locked, tol=1e-8, bounds=None):
    """Fit unlocked parameters, holding locked parameters exactly constant."""
    validate_data(x, y)
    p = np.asarray(p, float).copy()
    locked = np.asarray(locked, bool)
    free = np.flatnonzero(~locked)
    if not len(free):
        raise ValueError("Unlock at least one parameter to optimize.")
    if not np.all(np.isfinite(p)) or p[3] <= 0:
        raise ValueError("Parameters must be finite and HWHM must be positive.")
    span = np.ptp(x)
    lower, upper = validate_bounds(
        *(default_bounds(x) if bounds is None else bounds)
    )
    p, _ = prepare_start(p, locked, lower, upper)
    #: 锁定参数的原始值 —— 归一化会用除法再乘法，不能让它改变锁定值
    locked_values = p.copy()

    # **先中心化，再按起伏尺度归一化**。
    #
    # 只除以 ptp(y) 时，如果基线是 1 而峰只有 2e-9，尺度会被背景吃掉：
    # 归一化后峰的形状仍然是 1e-9 量级，梯度和容差都在背景的噪声里，
    # 线宽会偏（实测 0.25 -> 0.2666）。减去基线估计之后，尺度只反映
    # 数据本身的起伏，弱峰也能正常收敛。
    #
    # 中心化同时解决小信号问题：曲线拟合的 ftol 相对 cost，cost =
    # 0.5·Σr²；nW 量级的残差让 cost ~1e-18，任何相对容差在第一次评估
    # 后就满足，优化器"收敛"在初值上。中心化后 cost 回到 O(1)。
    edge = max(1, len(y) // 10)
    baseline = float(np.median(np.r_[y[:edge], y[-edge:]]))
    y_shifted = y - baseline
    y_scale = max(float(np.ptp(y_shifted)), 1e-300)
    y_norm = y_shifted / y_scale
    p = p.copy()
    p[0] = (p[0] - baseline) / y_scale
    p[1] /= y_scale
    lower = lower.copy()
    upper = upper.copy()
    for bound in (lower, upper):
        bound[0] = (bound[0] - baseline) / y_scale
        bound[1] /= y_scale

    # Normalize parameters again to improve conditioning (especially Hz vs GHz).
    scale = np.array([
        max(np.ptp(y_norm), abs(p[0]), 1e-100),
        max(np.ptp(y_norm), abs(p[1]), 1e-100),
        span,
        span,
    ])
    offset = np.array([p[0], 0.0, x.min(), 0.0])

    def expand(q):
        v = p.copy()
        v[free] = offset[free] + scale[free] * q
        return v

    def model(xx, *q):
        return lorentzian(xx, *expand(q))

    q0 = (p[free] - offset[free]) / scale[free]
    lo = (lower[free] - offset[free]) / scale[free]
    hi = (upper[free] - offset[free]) / scale[free]
    # `gtol` 必须比 `ftol`/`xtol` 更严：参数已经缩放到 O(1)，缩放
    # 空间里的梯度天然很小。用 `gtol=tol` 时，tol=1e-8 会让优化在
    # **一步之后**就以 "gtol satisfied" 返回 —— 参数停在初值附近，
    # 看上去收敛了但并没有。这里把 gtol 固定收得更紧。
    q, cov, info, msg, ier = curve_fit(
        model, x, y_norm, p0=q0, bounds=(lo, hi),
        maxfev=50000, ftol=tol, xtol=tol, gtol=min(tol, 1e-12),
        full_output=True, absolute_sigma=False,
    )
    errors = np.full(4, np.nan)
    errors[free] = np.sqrt(np.maximum(np.diag(cov), 0)) * scale[free]
    result = expand(q)
    # 还原到原始 y 单位：y0 加上被减掉的基线，A 乘回尺度
    result[0] = result[0] * y_scale + baseline
    result[1] *= y_scale
    errors[0] *= y_scale
    errors[1] *= y_scale
    # 锁定参数必须**严格**等于调用方给的值。归一化是 ÷y_scale 再 ×y_scale，
    # 1e-7 会变成 1.0000000000000001e-07 —— 对锁定这个承诺来说不可接受。
    result[locked] = locked_values[locked]
    errors[locked] = np.nan
    return result, errors, info["nfev"], msg


def metrics(x, y, p):
    r = y - lorentzian(x, *p)
    sse = np.sum(r * r)
    sst = np.sum((y - y.mean()) ** 2)
    return r, sse, 1 - sse / sst if sst > 0 else np.nan


class App:
    def __init__(self, root):
        self.root = root
        root.title("Lorentzian fitting workbench")
        root.geometry("1380x850")
        root.minsize(1050, 650)
        self.df = None
        self.path = None
        self.x = self.y = self.mask = self.included = None
        self.p = None
        self.errors = None
        self.fit_bounds = None
        self.mode = "No dataset"
        self.sliders = []
        self.busy = False
        self.fitting = False
        self.fit_queue = Queue()
        self.saved_states = []
        self.header = tk.BooleanVar(value=True)
        self.xcol = tk.StringVar()
        self.ycol = tk.StringVar()
        self.lo = tk.StringVar()
        self.hi = tk.StringVar()
        self.params = [tk.StringVar() for _ in NAMES]
        self.min_params = [tk.StringVar() for _ in NAMES]
        self.max_params = [tk.StringVar() for _ in NAMES]
        self.locked = [tk.BooleanVar(value=False) for _ in NAMES]
        self.tol = tk.StringVar(value="1e-10")
        self.status = tk.StringVar(value="Open a CSV to begin.")
        self.file_label = tk.StringVar(value="No CSV loaded")
        self.select_mode = tk.BooleanVar(value=False)
        self.exclude_mode = tk.BooleanVar(value=False)
        self.summary = tk.StringVar(value="No model yet.")
        self._build()

    def _build(self):
        root = self.root
        root.columnconfigure(1, weight=1)
        root.rowconfigure(0, weight=1)
        left_outer = ttk.Frame(root)
        left_outer.grid(row=0, column=0, sticky="nsew")
        scroll = tk.Canvas(left_outer, width=470, highlightthickness=0)
        bar = ttk.Scrollbar(left_outer, orient="vertical", command=scroll.yview)
        scroll.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        scroll.pack(side="left", fill="both", expand=True)
        panel = ttk.Frame(scroll, padding=12)
        self.panel = panel
        win = scroll.create_window((0, 0), window=panel, anchor="nw")
        panel.bind(
            "<Configure>",
            lambda e: scroll.configure(scrollregion=scroll.bbox("all")),
        )
        scroll.bind(
            "<Configure>", lambda e: scroll.itemconfigure(win, width=e.width)
        )
        panel.columnconfigure(0, weight=1)
        ttk.Label(
            panel, text="Lorentzian fit",
            font=("TkDefaultFont", 16, "bold"),
        ).grid(sticky="w", pady=(0, 10))

        data = ttk.LabelFrame(panel, text="1  Dataset", padding=8)
        data.grid(sticky="ew", pady=4)
        data.columnconfigure(1, weight=1)
        ttk.Button(data, text="Open CSV…", command=self.open_csv).grid(
            row=0, column=0, sticky="ew"
        )
        ttk.Checkbutton(data, text="Header row", variable=self.header).grid(
            row=0, column=1, sticky="w", padx=8
        )
        ttk.Label(
            data, textvariable=self.file_label, wraplength=300
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=5)
        ttk.Label(data, text="X column").grid(row=2, column=0, sticky="w")
        self.xbox = ttk.Combobox(
            data, textvariable=self.xcol, state="readonly", width=18
        )
        self.xbox.grid(row=2, column=1, sticky="ew")
        ttk.Label(data, text="Y column").grid(row=3, column=0, sticky="w")
        self.ybox = ttk.Combobox(
            data, textvariable=self.ycol, state="readonly", width=18
        )
        self.ybox.grid(row=3, column=1, sticky="ew")
        ttk.Button(
            data, text="Use selected columns / reset data",
            command=lambda: self.safe(self.use_columns),
        ).grid(row=4, column=0, columnspan=2, sticky="ew", pady=(6, 0))

        reg = ttk.LabelFrame(panel, text="2  Select data", padding=8)
        reg.grid(sticky="ew", pady=4)
        reg.columnconfigure(1, weight=1)
        for i, (label, var) in enumerate(
            [("X minimum", self.lo), ("X maximum", self.hi)]
        ):
            ttk.Label(reg, text=label).grid(row=i, column=0, sticky="w")
            ttk.Entry(reg, textvariable=var, width=18).grid(
                row=i, column=1, sticky="ew"
            )
        ttk.Button(reg, text="Apply range", command=lambda: self.safe(
            self.apply_range)).grid(row=2, column=0, sticky="ew", pady=4)
        ttk.Button(reg, text="Full range", command=lambda: self.safe(
            self.full_range)).grid(row=2, column=1, sticky="ew", pady=4)
        ttk.Checkbutton(
            reg, text="Drag on plot to select range",
            variable=self.select_mode, command=self.toggle_select,
        ).grid(row=3, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(
            reg, text="Click data point to exclude / restore",
            variable=self.exclude_mode, command=self.toggle_exclude,
        ).grid(row=4, column=0, columnspan=2, sticky="w")
        ttk.Button(
            reg, text="Restore all excluded points",
            command=lambda: self.safe(self.restore_points),
        ).grid(row=5, column=0, columnspan=2, sticky="ew", pady=4)

        par = ttk.LabelFrame(
            panel, text="3  Model parameters and auto-fit bounds", padding=8
        )
        par.grid(sticky="ew", pady=4)
        for j in (1, 2, 3):
            par.columnconfigure(j, weight=1)
        for j, label in enumerate(
            ("Parameter", "Minimum", "Value", "Maximum", "Fit lock")
        ):
            ttk.Label(par, text=label).grid(
                row=0, column=j, sticky="w" if j == 0 else ""
            )
        for i, name in enumerate(NAMES):
            row = 1 + 2 * i
            ttk.Label(par, text=name).grid(row=row, column=0, sticky="w")
            for j, var in (
                (1, self.min_params[i]),
                (2, self.params[i]),
                (3, self.max_params[i]),
            ):
                entry = ttk.Entry(par, textvariable=var, width=10)
                entry.grid(row=row, column=j, sticky="ew", padx=2)
                if j == 2:
                    entry.bind(
                        "<Return>", lambda e: self.safe(self.manual)
                    )
            ttk.Checkbutton(
                par, variable=self.locked[i], command=self.lock_changed
            ).grid(row=row, column=4)
            slider = ttk.Scale(
                par, from_=0, to=1,
                command=lambda v, j=i: self.slider_changed(j, v),
            )
            slider.grid(
                row=row + 1, column=0, columnspan=5, sticky="ew",
                pady=(0, 4),
            )
            self.sliders.append(slider)
        ttk.Label(
            par,
            text=(
                "Blank = default (center within selected X range). Bounds and "
                "fit locks apply to auto-fit only; manual values remain "
                "editable. Free starts are clipped; locked starts outside "
                "bounds are rejected."
            ),
            wraplength=420,
        ).grid(row=9, column=0, columnspan=5, sticky="w", pady=4)
        ttk.Button(
            par, text="Reset bounds to defaults", command=self.reset_bounds
        ).grid(row=10, column=0, columnspan=5, sticky="ew", pady=2)
        ttk.Button(
            par, text="Set minimum FWHM to 2 × median X spacing",
            command=lambda: self.safe(self.sampling_bound),
        ).grid(row=11, column=0, columnspan=5, sticky="ew", pady=2)
        ttk.Button(
            par, text="Estimate initial guesses",
            command=lambda: self.safe(self.guess),
        ).grid(row=12, column=0, columnspan=5, sticky="ew", pady=2)
        ttk.Button(
            par, text="Apply manual values",
            command=lambda: self.safe(self.manual),
        ).grid(row=13, column=0, columnspan=5, sticky="ew", pady=2)

        opt = ttk.LabelFrame(panel, text="4  Automatic optimization", padding=8)
        opt.grid(sticky="ew", pady=4)
        opt.columnconfigure(1, weight=1)
        ttk.Label(opt, text="Tolerance").grid(row=0, column=0, sticky="w")
        ttk.Combobox(
            opt, textvariable=self.tol,
            values=["1e-4", "1e-6", "1e-8", "1e-10", "1e-12"],
            state="readonly", width=12,
        ).grid(row=0, column=1, sticky="ew")
        ttk.Button(
            opt, text="Optimize from current values",
            command=lambda: self.safe(self.optimize),
        ).grid(row=1, column=0, columnspan=2, sticky="ew", pady=5)
        ttk.Label(
            opt,
            text=(
                "Unweighted least squares; approximate 1σ errors scaled by "
                "residual variance."
            ),
            wraplength=420,
        ).grid(row=2, column=0, columnspan=2, sticky="w")
        ttk.Button(
            panel, text="Save plot (PNG)…",
            command=lambda: self.safe(self.save_plot),
        ).grid(sticky="ew", pady=3)
        ttk.Button(
            panel, text="Export results (CSV)…",
            command=lambda: self.safe(self.save_results),
        ).grid(sticky="ew", pady=3)

        right = ttk.Frame(root, padding=(4, 8, 12, 8))
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        ttk.Label(
            right, textvariable=self.status, wraplength=760
        ).grid(row=0, column=0, sticky="w", pady=(0, 4))
        self.fig = Figure(figsize=(8, 6), dpi=100, layout="constrained")
        self.ax, self.res = self.fig.subplots(
            2, 1, sharex=True, gridspec_kw={"height_ratios": [3, 1]}
        )
        self.canvas = FigureCanvasTkAgg(self.fig, master=right)
        self.canvas.get_tk_widget().grid(row=1, column=0, sticky="nsew")
        nav = ttk.Frame(right)
        nav.grid(row=2, column=0, sticky="ew")
        self.toolbar = NavigationToolbar2Tk(self.canvas, nav)
        ttk.Label(
            right, textvariable=self.summary, justify="left",
            font=("TkFixedFont", 10), wraplength=760,
        ).grid(row=3, column=0, sticky="ew", pady=5)
        self.span = None
        self.canvas.mpl_connect("button_press_event", self.on_click)
        self.draw()

    # ------------------------------------------------------------------
    def safe(self, fn):
        if self.fitting:
            return
        try:
            fn()
        except Exception as e:
            messagebox.showerror(
                "Lorentzian workbench", str(e), parent=self.root
            )

    def require_data(self):
        if self.x is None:
            raise ValueError("Load a CSV first.")

    def open_csv(self):
        path = filedialog.askopenfilename(
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")]
        )
        if path:
            self.safe(lambda: self.load_csv(path))

    def load_csv(self, path):
        """读取并**完整验证**之后才替换当前状态。

        以前是先设 df/path/file_label 再验证；文件 B 数值无效时虽然报错，
        文件名已经换成 B，旧数据和旧拟合却还在，导出还会用 B 的名字。
        """
        df = pd.read_csv(path, header=0 if self.header.get() else None)
        if df.shape[1] < 2:
            raise ValueError("CSV requires at least two columns.")
        df.columns = [str(c) for c in df.columns]
        columns = list(df.columns)
        # 只要**有一对**列可用就够了。timestamp,detuning,power 这种文件
        # 前两列不一定能配对，所以不在这里强制用前两列 —— 先让用户选。
        if not self._any_usable_pair(df, columns):
            raise ValueError(
                "No pair of columns has at least five distinct numeric x "
                "values with nonconstant y data.")
        # ---- 到这里为止没有改动任何界面状态 ----
        self.df = df
        self.path = Path(path)
        self.file_label.set(self.path.name)
        self.xbox["values"] = self.ybox["values"] = columns
        self.xcol.set(columns[0])
        self.ycol.set(columns[1])
        try:
            array = self._read_columns(df, columns[0], columns[1])
        except ValueError as exc:
            # 默认列不可用，但文件本身没问题：清掉模型、请用户选列。
            self._clear_dataset()
            self.status.set(
                f"Loaded {self.path.name}. The first two columns cannot be "
                f"used ({exc}) — choose X and Y, then press «Use selected "
                f"columns».")
            return
        self._commit_array(array, columns[0], columns[1])

    @staticmethod
    def _any_usable_pair(df, columns) -> bool:
        """是否存在任意一对可用的 X/Y 列。

        **两个方向都要试**：frequency（21 个不同值）在前、counts（只有
        三个等级）在后时，"前作 X" 可用；反过来 counts 作 X 就会被
        "至少五个不同 x" 拒绝。只试一个方向会漏掉前者。
        """
        for x_name in columns:
            for y_name in columns:
                if x_name == y_name:
                    continue
                try:
                    App._read_columns(df, x_name, y_name)
                except ValueError:
                    continue
                return True
        return False

    def _clear_dataset(self) -> None:
        """没有可用数据时的状态：模型清空，导出会被拒绝。"""
        self.x = self.y = self.mask = self.included = None
        self.p = self.errors = self.fit_bounds = None
        self.mode = "No dataset"
        self.summary.set("No model yet.")
        self.draw()

    @staticmethod
    def _read_columns(df, x_name, y_name):
        """从 DataFrame 取两列，清洗并排序；不合法就抛错。"""
        if x_name == y_name:
            raise ValueError("Choose distinct X and Y columns.")
        a = df[[x_name, y_name]].apply(
            pd.to_numeric, errors="coerce"
        ).to_numpy(float)
        a = a[np.isfinite(a).all(axis=1)]
        a = a[np.argsort(a[:, 0], kind="stable")]
        validate_data(a[:, 0], a[:, 1])
        return a

    def _commit_array(self, array, x_name, y_name):
        """校验通过后的一次性状态提交。"""
        self.x, self.y = array.T
        self.included = np.ones(len(array), bool)
        self.labels = (x_name, y_name)
        self.reset_bounds()
        for lock in self.locked:
            lock.set(False)
        self.p = self.errors = self.fit_bounds = None
        self.full_range()

    def use_columns(self):
        if self.df is None:
            raise ValueError("Open a CSV first.")
        # 同样先校验——选错列时不能把旧数据换成半成品
        array = self._read_columns(self.df, self.xcol.get(), self.ycol.get())
        self._commit_array(array, self.xcol.get(), self.ycol.get())

    def selected(self):
        self.require_data()
        return self.x[self.mask], self.y[self.mask]

    def full_range(self):
        self.require_data()
        self.lo.set(repr(float(self.x.min())))
        self.hi.set(repr(float(self.x.max())))
        self.apply_range()

    def apply_range(self):
        self.require_data()
        lo, hi = float(self.lo.get()), float(self.hi.get())
        if not np.isfinite([lo, hi]).all() or lo >= hi:
            raise ValueError("Range minimum must be below maximum.")
        mask = (self.x >= lo) & (self.x <= hi) & self.included
        validate_data(self.x[mask], self.y[mask])
        self.mask = mask
        if self.p is None:
            self.guess()
        else:
            self.set_model(self.p, "Current model (selection changed)")
        self.status.set(
            f"{mask.sum()} / {len(self.x)} valid points selected. Current "
            f"model retained; estimate guesses or optimize when ready."
        )

    def guess(self):
        x, y = self.selected()
        p = initial_guess(x, y)
        if self.p is not None:
            locked = np.array([v.get() for v in self.locked], bool)
            for i in np.flatnonzero(locked):
                text = self.params[i].get()
                value = self.p[i] if text == f"{self.p[i]:.12g}" else float(text)
                if not np.isfinite(value) or (i == 3 and value <= 0):
                    raise ValueError(
                        f"{NAMES[i]}: locked value must be finite "
                        f"(positive for HWHM)."
                    )
                p[i] = value
        self.set_model(p, "Initial guess")
        self.status.set(
            "Initial parameters estimated; fit-locked values retained. "
            "Optimize or adjust manually."
        )

    def set_model(self, p, mode, errors=None, fit_bounds=None):
        self.p = np.array(p, float)
        self.mode = mode
        self.errors = errors
        self.fit_bounds = fit_bounds
        self.sync_controls()
        self.draw()

    def reset_bounds(self):
        for v in self.min_params + self.max_params:
            v.set("")
        self.status.set(
            "Bounds reset. Blank fields use automatic defaults on next "
            "optimization."
        )

    def sampling_bound(self):
        x, _ = self.selected()
        dx = np.median(np.diff(np.unique(x)))
        self.min_params[3].set(repr(float(dx)))
        self.status.set(
            f"Minimum FWHM set to {2 * dx:.6g} (twice median X spacing). This "
            f"is a heuristic constraint, not a measured linewidth."
        )

    def read_bounds(self):
        x, _ = self.selected()
        lower, upper = default_bounds(x)
        for i in range(4):
            for arr, var in (
                (lower, self.min_params[i]), (upper, self.max_params[i])
            ):
                text = var.get().strip()
                if text:
                    try:
                        arr[i] = float(text)
                    except ValueError:
                        raise ValueError(
                            f"{NAMES[i]}: invalid bound {text!r}."
                        ) from None
        return validate_bounds(lower, upper)

    def read_params(self):
        p = np.array([float(v.get()) for v in self.params])
        if not np.all(np.isfinite(p)) or p[3] <= 0:
            raise ValueError("Use finite parameter values and positive HWHM.")
        return p

    def sync_controls(self):
        if self.p is None:
            return
        x, y = self.selected()
        span = np.ptp(x)
        spread = max(np.ptp(y), 1e-100)
        limits = [
            (min(y.min() - spread, self.p[0]), max(y.max() + spread, self.p[0])),
            (min(-2 * spread, self.p[1]), max(2 * spread, self.p[1])),
            (min(x.min(), self.p[2]), max(x.max(), self.p[2])),
            (
                np.log10(min(span * 1e-6, self.p[3])),
                np.log10(max(span, self.p[3])),
            ),
        ]
        self.busy = True
        try:
            for i, (v, s, (lo, hi)) in enumerate(
                zip(self.params, self.sliders, limits)
            ):
                v.set(f"{self.p[i]:.12g}")
                s.configure(from_=lo, to=hi)
                s.set(np.log10(self.p[i]) if i == 3 else self.p[i])
        finally:
            self.busy = False

    def slider_changed(self, i, value):
        if self.busy or self.fitting or self.p is None:
            return
        self.p[i] = 10 ** float(value) if i == 3 else float(value)
        self.params[i].set(f"{self.p[i]:.12g}")
        self.errors = None
        self.fit_bounds = None
        self.mode = "Manual model"
        self.draw()
        self.status.set(
            "Manual adjustment; uncertainty unavailable until optimized."
        )

    def manual(self):
        self.require_data()
        self.set_model(self.read_params(), "Manual model")
        self.status.set("Manual values applied (not optimized).")

    def lock_changed(self):
        if self.p is not None:
            self.errors = None
            self.fit_bounds = None
            self.mode = "Current model"
            self.draw()
            self.status.set(
                "Lock settings changed. Optimize to update uncertainties."
            )

    def optimize(self):
        if self.fitting:
            return
        x, y = self.selected()
        p = self.read_params()
        locked = [v.get() for v in self.locked]
        if all(v.get() == f"{a:.12g}" for v, a in zip(self.params, self.p)):
            p = self.p.copy()
        lower, upper = self.read_bounds()
        p, adjusted = prepare_start(p, locked, lower, upper)
        tol = float(self.tol.get())
        if all(locked):
            raise ValueError("Unlock at least one parameter to optimize.")
        _, before, _ = metrics(x, y, p)
        # Snapshot all inputs before starting the worker. No Tk/Matplotlib calls
        # from the worker thread; UI results are applied by the polling callback.
        self.fitting = True
        self.set_fit_controls(False)
        self.status.set(
            "Optimizing… Controls are temporarily disabled; the window "
            "remains responsive."
        )

        def worker():
            try:
                result, err, nfev, msg = fit_model(
                    x, y, p, locked, tol, bounds=(lower, upper)
                )
                _, after, _ = metrics(x, y, result)
                notes = fit_warnings(x, result, err, locked, lower, upper)
                if adjusted:
                    notes.insert(
                        0,
                        "Starting values clipped to bounds: "
                        + ", ".join(adjusted) + ".",
                    )
                improvement = 100 * (1 - after / before) if before > 0 else 0
                status = (
                    f"{msg}  Evaluations: {nfev}; SSE reduction from feasible "
                    f"start: {improvement:.4g}%"
                )
                if notes:
                    status += "\n" + " ".join(notes)
                self.fit_queue.put(
                    (True, (result, err, lower, upper, status))
                )
            except Exception as exc:  # noqa: BLE001
                self.fit_queue.put((False, str(exc)))

        Thread(target=worker, daemon=True).start()
        self.root.after(40, self.poll_fit)

    def set_fit_controls(self, enabled):
        if not enabled:
            self.saved_states = []

            def visit(widget):
                if isinstance(
                    widget,
                    (ttk.Button, ttk.Checkbutton, ttk.Entry, ttk.Combobox,
                     ttk.Scale),
                ):
                    self.saved_states.append(
                        (widget, widget.instate(("disabled",)))
                    )
                    widget.state(("disabled",))
                for child in widget.winfo_children():
                    visit(child)

            visit(self.panel)
        else:
            for widget, was_disabled in self.saved_states:
                if not was_disabled:
                    widget.state(("!disabled",))
            self.saved_states = []
        if self.span is not None:
            self.span.set_active(enabled and self.select_mode.get())

    def poll_fit(self):
        try:
            ok, payload = self.fit_queue.get_nowait()
        except Empty:
            self.root.after(40, self.poll_fit)
            return
        self.fitting = False
        self.set_fit_controls(True)
        if not ok:
            self.status.set("Optimization failed; previous model retained.")
            messagebox.showerror(
                "Lorentzian workbench", payload, parent=self.root
            )
            return
        result, err, lower, upper, status = payload
        self.set_model(result, "Optimized fit", err,
                       fit_bounds=(lower.copy(), upper.copy()))
        self.status.set(status)

    def toggle_select(self):
        if self.select_mode.get():
            self.exclude_mode.set(False)
            self.clear_navigation()
        if self.span:
            self.span.set_active(self.select_mode.get())

    def clear_navigation(self):
        if self.toolbar.mode == "pan/zoom":
            self.toolbar.pan()
        elif self.toolbar.mode == "zoom rect":
            self.toolbar.zoom()

    def toggle_exclude(self):
        if self.exclude_mode.get():
            self.select_mode.set(False)
            self.clear_navigation()
        if self.span:
            self.span.set_active(self.select_mode.get())

    def on_span(self, lo, hi):
        if (
            self.fitting
            or not self.select_mode.get()
            or lo == hi
            or self.toolbar.mode
        ):
            return
        # Defer clearing axes and replacing SpanSelector until its event ends.
        self.root.after_idle(self.apply_span, float(lo), float(hi))

    def apply_span(self, lo, hi):
        if self.fitting or not self.select_mode.get():
            return
        old = (self.lo.get(), self.hi.get())
        self.lo.set(repr(lo))
        self.hi.set(repr(hi))
        try:
            self.apply_range()
        except Exception as e:
            self.lo.set(old[0])
            self.hi.set(old[1])
            messagebox.showerror("Range", str(e), parent=self.root)

    def on_click(self, event):
        if (
            self.fitting
            or not self.exclude_mode.get()
            or self.x is None
            or event.inaxes is not self.ax
            or event.button != 1
            or self.toolbar.mode
        ):
            return
        coords = self.ax.transData.transform(
            np.column_stack((self.x, self.y))
        )
        dist = np.hypot(coords[:, 0] - event.x, coords[:, 1] - event.y)
        i = int(np.argmin(dist))
        if dist[i] > 12:
            return
        self.included[i] = not self.included[i]
        try:
            self.apply_range()
        except Exception as e:
            self.included[i] = not self.included[i]
            messagebox.showerror("Selection", str(e), parent=self.root)

    def restore_points(self):
        self.require_data()
        old = self.included.copy()
        self.included[:] = True
        try:
            self.apply_range()
        except Exception:
            self.included = old
            raise

    def draw(self):
        if self.span is not None:
            self.span.disconnect_events()
            self.span = None
        self.ax.clear()
        self.res.clear()
        if self.x is None:
            self.ax.set_title("Open a CSV file")
            self.res.set_ylabel("Residual")
            self.canvas.draw_idle()
            return
        x, y = self.selected()
        p = self.p
        if (~self.mask).any():
            self.ax.scatter(
                self.x[~self.mask], self.y[~self.mask], s=14, color="0.7",
                label="Not selected",
            )
        self.ax.scatter(x, y, s=16, label="Selected data", alpha=0.8)
        if (~self.included).any():
            self.ax.scatter(
                self.x[~self.included], self.y[~self.included], marker="x",
                color="tab:red", s=35, label="Excluded",
            )
        self.ax.axvspan(x.min(), x.max(), color="tab:blue", alpha=0.045)
        if p is not None:
            xx = np.linspace(x.min(), x.max(), 1500)
            local = p[2] + p[3] * np.linspace(-10, 10, 401)
            xx = np.unique(
                np.r_[xx, local[(local >= x.min()) & (local <= x.max())]]
            )
            self.ax.plot(
                xx, lorentzian(xx, *p), color="tab:orange", lw=2,
                label=self.mode,
            )
            r, sse, r2 = metrics(x, y, p)
            self.res.scatter(x, r, s=13)
            self.res.axhline(0, color="0.4", ls="--", lw=1)
            lines = []
            for i, (name, value) in enumerate(zip(NAMES, p)):
                if self.errors is None:
                    suffix = ""
                elif self.locked[i].get():
                    suffix = " (fixed)"
                else:
                    suffix = f" ± {self.errors[i]:.3g}"
                lines.append(f"{name}: {value:.9g}{suffix}")
            fwhmerr = (
                ""
                if self.errors is None or self.locked[3].get()
                else f" ± {2 * self.errors[3]:.3g}"
            )
            self.summary.set(
                f"{self.mode}  |  N = {len(x)}"
                + (
                    "  |  Approx. 1σ (unweighted)"
                    if self.errors is not None
                    else ""
                )
                + "\n"
                + "     ".join(lines[:2])
                + "\n"
                + "     ".join(lines[2:])
                + f"\nFWHM: {2 * p[3]:.9g}{fwhmerr}    R²: {r2:.7g}    "
                f"SSE: {sse:.7g}    RMSE: {np.sqrt(sse / len(x)):.5g}"
            )
        self.ax.set_title("Single Lorentzian — selected data and model")
        self.ax.set_ylabel(self.labels[1])
        self.res.set_xlabel(self.labels[0])
        self.res.set_ylabel("Residual")
        self.ax.legend(loc="best", fontsize=9)
        self.ax.grid(alpha=0.2)
        self.res.grid(alpha=0.2)
        self.span = SpanSelector(
            self.ax, self.on_span, "horizontal", useblit=True,
            props={"alpha": 0.18, "facecolor": "tab:blue"}, interactive=False,
        )
        self.span.set_active(self.select_mode.get())
        self.canvas.draw_idle()

    def save_plot(self):
        self.require_data()
        path = filedialog.asksaveasfilename(
            defaultextension=".png",
            initialfile=self.path.stem + "_fit.png",
            filetypes=[("PNG image", "*.png")],
        )
        if path:
            self.fig.savefig(path, dpi=300)
            self.status.set("Plot saved: " + path)

    def save_results(self):
        self.require_data()
        x, y = self.selected()
        path = filedialog.asksaveasfilename(
            defaultextension=".csv",
            initialfile=self.path.stem + "_fit_results.csv",
            filetypes=[("CSV", "*.csv")],
        )
        if not path:
            return
        path = Path(path)
        r, sse, r2 = metrics(x, y, self.p)
        pd.DataFrame({
            "x": self.x,
            "y": self.y,
            "selected": self.mask,
            "excluded": ~self.included,
            "model": np.where(
                self.mask, lorentzian(self.x, *self.p), np.nan
            ),
            "residual": np.where(
                self.mask, self.y - lorentzian(self.x, *self.p), np.nan
            ),
        }).to_csv(path, index=False)
        errors = (
            self.errors if self.errors is not None else np.full(4, np.nan)
        )
        pd.DataFrame({
            "parameter": list(NAMES) + ["FWHM", "R2", "SSE", "RMSE", "N"],
            "value": list(self.p)
            + [2 * self.p[3], r2, sse, np.sqrt(sse / len(x)), len(x)],
            "approx_1sigma": list(errors)
            + [2 * errors[3], np.nan, np.nan, np.nan, np.nan],
            "fixed_in_auto_fit": [
                v.get() if self.errors is not None else False
                for v in self.locked
            ] + [False] * 5,
            "model_status": self.mode,
            "fit_minimum": list(
                self.fit_bounds[0]
                if self.fit_bounds is not None
                else np.full(4, np.nan)
            ) + [np.nan] * 5,
            "fit_maximum": list(
                self.fit_bounds[1]
                if self.fit_bounds is not None
                else np.full(4, np.nan)
            ) + [np.nan] * 5,
        }).to_csv(path.with_name(path.stem + "_parameters.csv"), index=False)
        self.status.set("Saved data and parameter CSV files.")


def main() -> None:
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
