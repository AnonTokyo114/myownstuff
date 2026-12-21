"""CSV 绘图后端：读表、列信息、series 构造、绘制。

从 csv_plotter.py（tkinter 版）提取与界面无关的部分。
绘制函数直接接收 matplotlib 的 Figure/Axes，所以完全可以在没有 GUI 的
环境里测试（Agg 后端即可）。

原版把「用户选了什么」和「怎么画」揉在 plot_data 里；这里拆成
  PlotSpec  —— 所有绘图参数的纯数据容器
  render()  —— 按 spec 把 series 画到 Figure 上
界面只负责把控件值填进 PlotSpec。
"""

from __future__ import annotations
import csv

from dataclasses import dataclass, field

import pandas as pd
from matplotlib.ticker import MultipleLocator

#: 支持的绘图类型
PLOT_TYPES = ["line", "scatter", "bar", "step", "stem"]

#: 标记与线型（与原版一致）
MARKERS = ["", ".", "o", "s", "^", "v", "D", "x", "+", "*"]
LINESTYLES = ["-", "--", "-.", ":", "None"]

#: 图例位置
LEGEND_LOCS = [
    "best", "upper right", "upper left", "lower right", "lower left",
    "upper center", "lower center", "center left", "center right", "center",
]


# ======================================================================
# 读表
# ======================================================================
#: 嗅探分隔符时读的字节数
SNIFF_BYTES = 8192
#: 候选分隔符（按常见程度排）
CANDIDATE_SEPS = (",", ";", "\t", "|")


def _count_unquoted(line: str, sep: str) -> int:
    """数一行里**引号外**的 sep 个数。

    直接 ``line.count(sep)`` 会数到引号里面的字符：
    ``"time,stamp";value`` 用逗号去数也会得到 1，于是把分号文件误判成
    逗号文件、读成 1 列而**不报错**（C 引擎照样"成功"）。所以这里按
    引号状态跳过字段内容，并把 ``""`` 当作转义引号。
    """
    count = 0
    in_quotes = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == '"':
            if in_quotes and i + 1 < len(line) and line[i + 1] == '"':
                i += 2                    # 转义的双引号，留在字段里
                continue
            in_quotes = not in_quotes
        elif ch == sep and not in_quotes:
            count += 1
        i += 1
    return count


def _consistent_widths(sample: str, sep: str) -> bool:
    """按 sep 用 csv.reader 解析，**完整记录**的列数是否一致且大于 1。

    样本是从文件开头截的一段，最后一行很可能正好被切断（比如停在
    ``a,b,c``），那一行只有 1 列，拿来校验会把正确答案否掉。所以先
    砍掉最后一个换行之后的内容。
    """
    cut = sample.rfind("\n")
    if cut <= 0:
        return False                      # 连一行完整的都没有
    sample = sample[:cut]

    try:
        rows = list(csv.reader(sample.splitlines(), delimiter=sep))
    except csv.Error:
        return False
    rows = [r for r in rows if any(field.strip() for field in r)]
    if len(rows) < 2:
        return False
    widths = {len(r) for r in rows}
    return len(widths) == 1 and widths.pop() > 1


def _sniff_sep(path: str) -> str | None:
    """从文件开头猜分隔符；猜不出来返回 None。

    **先让标准库的 ``csv.Sniffer`` 判断**：它理解引号和字段边界，而这
    正是纯字符计数做不到的 —— 分号文件里的字段可以合法包含不加引号的
    逗号（``name,unit;"value"``），两种分隔符在每行出现次数一样多，按
    频次根本无法区分。

    Sniffer 失败时退回「引号外计数」，再不行交给调用方的自动识别。
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            sample = fh.read(SNIFF_BYTES)
    except OSError:
        return None
    if not sample.strip():
        return None

    # 跨行引号字段：上半段取到的样本不完整，先交给回退
    if sample.count('"') % 2:
        return None

    # 1) 标准库方言嗅探
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters="".join(CANDIDATE_SEPS))
        sep = dialect.delimiter
        if _consistent_widths(sample, sep):
            return sep
        # Sniffer 给了答案，但列宽对不上 —— 多半是样本被截断，
        # 也可能是它真的判错了。两种情况下都**不要**拿字符频次去覆盖
        # 一个更懂引号的判断：直接交给调用方的自动识别（sep=None）。
        return None
    except csv.Error:
        pass

    # 2) Sniffer 完全放弃时，才退回引号外计数
    lines = [ln for ln in sample.splitlines() if ln.strip()][:5]
    if not lines:
        return None

    best: str | None = None
    best_score = 0
    for sep in CANDIDATE_SEPS:
        counts = [_count_unquoted(ln, sep) for ln in lines]
        if counts[0] == 0 or len(set(counts)) != 1:
            continue
        score = counts[0] * 10 + len(lines)
        if score > best_score:
            best, best_score = sep, score
    return best


def read_table(path: str) -> pd.DataFrame:
    """读 CSV/TSV。

    先用一小段样本嗅探分隔符，再用 **C 引擎**读主体。``sep=None`` 只能
    配 python 引擎，在 200k×4 的文件上大约慢一个数量级（~500 ms 对
    ~67 ms）。

    嗅探失败、或者 C 引擎读不动（引号里有分隔符之类），一律退回原来的
    ``sep=None + python`` 自动识别 —— 兼容性和以前一样，只是常见情况快了。
    """
    if path.lower().endswith(".tsv"):
        try:
            return pd.read_csv(path, sep="\t", engine="c")
        except Exception:                            # noqa: BLE001
            pass                                     # 退回通用路径

    sep = _sniff_sep(path)
    if sep is not None:
        try:
            return pd.read_csv(path, sep=sep, engine="c")
        except Exception:                            # noqa: BLE001
            pass                                     # 嗅探错了，退回自动识别

    try:
        return pd.read_csv(path, sep=None, engine="python")
    except Exception as exc:
        raise ValueError(f"Could not read the file:\n\n{exc}") from exc


def column_names(df: pd.DataFrame) -> list[str]:
    return [str(c) for c in df.columns]


def numeric_columns(df: pd.DataFrame) -> list[str]:
    return [str(c) for c in df.columns if pd.api.types.is_numeric_dtype(df[c])]


def default_y_candidates(df: pd.DataFrame) -> list[str]:
    """默认勾选的 Y 列：数值列里去掉第一列（通常当 X）。"""
    cols = column_names(df)
    numeric = numeric_columns(df)
    first = cols[0] if cols else None
    candidates = [c for c in numeric if c != first]
    return candidates or numeric or cols[1:2]


def summary(df: pd.DataFrame) -> str:
    return (f"{len(df):,} rows  ×  {len(df.columns)} columns")


# ======================================================================
# 参数
# ======================================================================
@dataclass
class PlotSpec:
    """一次绘图需要的全部参数（界面 -> 画布的纯数据）。"""

    title: str = ""
    xlabel: str = ""
    ylabel: str = ""
    xmin: float | None = None
    xmax: float | None = None
    ymin: float | None = None
    ymax: float | None = None
    xtick: float | None = None
    ytick: float | None = None
    logx: bool = False
    logy: bool = False
    grid: bool = True
    legend: bool = True
    legend_loc: str = "best"
    plot_type: str = "line"
    marker: str | None = None
    linestyle: str | None = "-"
    markersize: float = 6.0
    figsize: tuple[float, float] = (9.0, 6.0)
    separate: bool = False
    sharex: bool = True
    #: 拟合模型："none" / "linear" / "quadratic" / "exponential"
    fit: str = "none"
    fit_initial: dict[str, float] | None = None
    fit_residuals: bool = False
    #: Selected-range fit: target series index / closed raw-X interval.
    #: ``None`` keeps the original all-series/full-data fit behavior.
    fit_series_index: int | None = None
    fit_x_range: tuple[float, float] | None = None


#: 一条曲线：(x 数据, y 数据, 图例文字, x 列名, y 列名)
Series = tuple


def build_series(df: pd.DataFrame, *,
                 mode: str = "one_x",
                 x_col: str | None = None,
                 y_cols: list[str] | None = None,
                 pairs: list[tuple[str, str, str]] | None = None) -> list[Series]:
    """把用户的选择变成可绘制的 series 列表。

    mode="one_x" ：一个 X，多列 Y
    mode="pairs" ：若干独立的 (X, Y, 图例) 对
    """
    out: list[Series] = []
    if mode == "one_x":
        if not x_col:
            raise ValueError("Please choose an X column.")
        y_cols = [c for c in (y_cols or []) if c]
        if not y_cols:
            raise ValueError("Please select at least one Y column.")
        for y_col in y_cols:
            out.append((df[x_col], df[y_col], f"{y_col} vs {x_col}",
                        x_col, y_col))
    else:
        for x_col, y_col, label in (pairs or []):
            if not x_col or not y_col:
                continue
            text = (label or "").strip() or f"{y_col} vs {x_col}"
            out.append((df[x_col], df[y_col], text, x_col, y_col))
        if not out:
            raise ValueError("Please add at least one valid X/Y pair.")
    return out


def parse_float(text: str) -> float | None:
    """空文本 -> None；非法 -> ValueError（消息可直接显示）。"""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError as exc:
        raise ValueError(f'"{text}" is not a valid number.') from exc


# ======================================================================
# 绘制
# ======================================================================
def draw_series(ax, x, y, label: str, plot_type: str,
                marker, linestyle, markersize: float) -> None:
    """按绘图类型分派到对应的 matplotlib 调用。"""
    if plot_type == "scatter":
        ax.scatter(x, y, marker=marker or "o",
                   s=markersize ** 2, alpha=0.85, label=label)
    elif plot_type == "bar":
        ax.bar(x, y, width=0.8, alpha=0.85, label=label)
    elif plot_type == "step":
        ax.step(x, y, where="mid",
                marker=marker or None,
                linestyle=linestyle or "-",
                markersize=markersize, label=label)
    elif plot_type == "stem":
        ax.stem(x, y, label=label)
    else:  # "line"
        ax.plot(x, y, marker=marker or None, linestyle=linestyle,
                markersize=markersize, label=label)


def _draw_fit(ax, x, y, kind: str, label: str,
              collected: list[str], *, initial=None, residual_ax=None,
              prepared=None, fit_range=None, fit_meta=None) -> None:
    """画一条拟合曲线并把 "label: 方程, R²" 记进 collected。

    数据点画在图上之后调用；拟合失败不影响其它系列，只记一条说明。
    """
    if kind in ("", "none"):
        return
    from core import fitting as fit_mod
    try:
        if isinstance(prepared, fit_mod.FitError):
            raise prepared
        result = prepared if prepared is not None else fit_mod.fit(x, y, kind, initial=initial)
    except fit_mod.FitError as exc:
        collected.append(f"{fit_meta}\n{exc}" if fit_meta
                         else f"{label}: {exc}")
        return
    import numpy as np
    xs = np.asarray(x, dtype=float)
    if xs.size:
        if fit_range is not None:
            lo, hi = float(fit_range[0]), float(fit_range[1])
        else:
            lo, hi = float(xs.min()), float(xs.max())
        grid = np.linspace(lo, hi, 200)
        if kind in fit_mod.PEAK_KINDS:
            center = result.coefficients[2]
            # 窄峰可能完全落在均匀预览网格的两个点之间。
            near = np.linspace(max(lo, center-4*result.fwhm),
                               min(hi, center+4*result.fwhm), 301)
            grid = np.unique(np.r_[grid, near, center])
        line, = ax.plot(grid, result.predict(grid), linewidth=1.4,
                        linestyle="--", color="#b3261e", alpha=0.85,
                        label=f"{label} ({kind} fit)")
        line.set_gid("plotter-fit-line")
    if residual_ax is not None and xs.size:
        residual_line, = residual_ax.plot(
            xs, np.asarray(y)-result.predict(xs),
            linestyle="None", marker=".", markersize=3, label=label)
        residual_line.set_gid("plotter-fit-residual")
    # 单系列时不重复系列名，避免文本框比图还宽
    if fit_meta:
        collected.append(f"{fit_meta}\n{result.summary()}")
    else:
        collected.append(f"{label}: {result.summary()}" if len(label) < 40
                         else result.summary())


def _selection_fit_inputs(x, y, label: str, kind: str, fit_range):
    """Filter raw series data for a selected-X fit and build its annotation."""
    from core import fitting as fit_mod
    if fit_range is None:
        return x, y, None, None
    try:
        lo, hi = float(fit_range[0]), float(fit_range[1])
    except (TypeError, ValueError, IndexError) as exc:
        meta = f"Series: {label} | Model: {kind} | X range: invalid | N=0"
        return None, None, meta, fit_mod.FitError(str(exc))
    try:
        x_fit, y_fit, count, distinct = fit_mod.select_x_range(
            x, y, lo, hi)
    except fit_mod.FitError as exc:
        meta = (f"Series: {label} | Model: {kind} | X range: "
                f"[{lo:.9g}, {hi:.9g}] | N=0 | distinct X=0")
        return None, None, meta, exc
    meta = (f"Series: {label} | Model: {kind} | X range: "
            f"[{lo:.9g}, {hi:.9g}] | N={count} | distinct X={distinct}")
    return x_fit, y_fit, meta, None


def render(fig, series: list[Series], spec: PlotSpec, *, fit_results=None):
    """把 series 画到 fig 上（会先 clear）。

    单个系列出错时整体回滚并抛出 —— 半张图比报错更难排查。
    """
    fig.clear()
    fig.set_size_inches(*spec.figsize)

    separate = spec.separate
    sharex = spec.sharex and separate

    n = len(series) if separate else 1
    axes = []
    residual_axes = []
    show_residuals = spec.fit_residuals and spec.fit not in ("", "none")
    grid = fig.add_gridspec(max(1, n)*2, 1, height_ratios=[3, 1]*max(1, n)) if show_residuals else None
    first = None
    for i in range(max(1, n)):
        ax = (fig.add_subplot(grid[2*i], sharex=first if sharex else None) if show_residuals
              else fig.add_subplot(n, 1, i + 1, sharex=first if sharex else None))
        if first is None:
            first = ax
        axes.append(ax)
        if show_residuals:
            residual = fig.add_subplot(grid[2*i+1], sharex=ax)
            residual.axhline(0., color="#808080", linewidth=.7)
            residual.set_ylabel("Residual")
            if spec.grid:
                residual.grid(True, alpha=.3)
            residual_axes.append(residual)

    marker = spec.marker or None
    linestyle = None if spec.linestyle == "None" else spec.linestyle

    # 每个子图**各自**一份说明：分开布局时把两条曲线的文字都塞进
    # 第一幅，等于第一幅重复、第二幅什么都没有。
    fit_notes: dict[int, list[str]] = {i: [] for i in range(len(axes))}

    try:
        target_fit = spec.fit_series_index
        fit_range = spec.fit_x_range

        def fit_target(index: int) -> bool:
            return (spec.fit not in ("", "none")
                    and (target_fit is None or target_fit == index))

        if separate:
            for index, (ax, (x, y, label, xcol, ycol)) in enumerate(
                    zip(axes, series)):
                draw_series(ax, x, y, label, spec.plot_type,
                            marker, linestyle, spec.markersize)
                if fit_target(index):
                    x_fit, y_fit, meta, filter_error = _selection_fit_inputs(
                        x, y, label, spec.fit, fit_range)
                    if filter_error is not None:
                        fit_notes[index].append(f"{meta}\n{filter_error}")
                    else:
                        _draw_fit(
                            ax, x_fit, y_fit, spec.fit, label,
                            fit_notes[index],
                            initial=spec.fit_initial,
                            residual_ax=(residual_axes[index]
                                         if show_residuals else None),
                            prepared=(fit_results[index]
                                      if fit_results is not None else None),
                            fit_range=fit_range, fit_meta=meta)
                ax.set_title(label, fontsize=10)
                ax.set_xlabel(spec.xlabel or xcol)
                ax.set_ylabel(spec.ylabel or ycol)
        else:
            ax = axes[0]
            for index, (x, y, label, _xcol, _ycol) in enumerate(series):
                draw_series(ax, x, y, label, spec.plot_type,
                            marker, linestyle, spec.markersize)
                if fit_target(index):
                    x_fit, y_fit, meta, filter_error = _selection_fit_inputs(
                        x, y, label, spec.fit, fit_range)
                    if filter_error is not None:
                        fit_notes[0].append(f"{meta}\n{filter_error}")
                    else:
                        _draw_fit(
                            ax, x_fit, y_fit, spec.fit, label, fit_notes[0],
                            initial=spec.fit_initial,
                            residual_ax=(residual_axes[0]
                                         if show_residuals else None),
                            prepared=(fit_results[index]
                                      if fit_results is not None else None),
                            fit_range=fit_range, fit_meta=meta)
            default_ylabel = series[0][4] if len(series) == 1 else ""
            ax.set_xlabel(spec.xlabel or series[0][3])
            ax.set_ylabel(spec.ylabel or default_ylabel)
            if spec.title:
                ax.set_title(spec.title)

        for ax in axes:
            if spec.grid:
                ax.grid(True, alpha=0.3)
            notes = fit_notes.get(axes.index(ax), [])
            if notes and (spec.legend
                          or spec.fit in ("lorentzian", "gaussian")
                          or spec.fit_series_index is not None):
                # 拟合结果放在**对应**子图的左下：方程 + R²，跟着图
                # 一起保存。左对齐而不是右对齐 —— 右对齐时文本框的
                # 左边缘会随内容变长向左长，窄画布上容易被裁掉开头。
                note_artist = ax.text(
                    0.01, 0.02, "\n".join(notes),
                    transform=ax.transAxes, ha="left", va="bottom",
                    fontsize=8, family="monospace",
                    bbox=dict(boxstyle="round,pad=0.3",
                              facecolor="white", alpha=0.75,
                              edgecolor="#c8ccd4"))
                note_artist.set_gid("plotter-fit-note")
            if spec.logx:
                ax.set_xscale("log")
            if spec.logy:
                ax.set_yscale("log")

            kw = {}
            if spec.xmin is not None:
                kw["left"] = spec.xmin
            if spec.xmax is not None:
                kw["right"] = spec.xmax
            if kw:
                ax.set_xlim(**kw)

            kw = {}
            if spec.ymin is not None:
                kw["bottom"] = spec.ymin
            if spec.ymax is not None:
                kw["top"] = spec.ymax
            if kw:
                ax.set_ylim(**kw)

            # 自定义刻度间隔（对数轴上跳过，否则 MultipleLocator 会冲突）
            if spec.xtick is not None and not spec.logx:
                ax.xaxis.set_major_locator(MultipleLocator(spec.xtick))
            if spec.ytick is not None and not spec.logy:
                ax.yaxis.set_major_locator(MultipleLocator(spec.ytick))

            if spec.legend:
                ax.legend(loc=spec.legend_loc, fontsize=8)

        for ax, residual in zip(axes, residual_axes):
            residual.set_xlabel(ax.get_xlabel())
            ax.set_xlabel("")

    except Exception:
        fig.clear()
        raise

    try:
        if separate and spec.title:
            fig.suptitle(spec.title, fontsize=13)
            fig.tight_layout(rect=(0, 0, 1, 0.96))
        else:
            fig.tight_layout()
    except Exception:
        pass

    return axes
