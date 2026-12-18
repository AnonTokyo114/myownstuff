"""Shared image view for the Heliotis C4 intensity page.

Exactly one ``FigureCanvasQTAgg`` lives here. The page moves this widget
between its main window and a lightweight popout host instead of rendering a
second figure; that keeps one active display, one set of ROI mouse callbacks
and no duplicate plotting work.

The pure display helpers (colour range, ROI bounds/stats) live here too so both
the view and the page use the same definitions. The page re-exports them, so
``from ui.pages.heliotis_page import display_range`` still works.
"""

from __future__ import annotations

import numpy as np

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QVBoxLayout, QWidget

#: (label, matplotlib colour map name). The legacy widget had a fixed set;
#: these are the matplotlib equivalents that look reasonable for signed data.
COLORMAPS = (
    ("Viridis", "viridis"),
    ("Gray", "gray"),
    ("Magma", "magma"),
    ("Inferno", "inferno"),
    ("Plasma", "plasma"),
    ("Turbo", "turbo"),
    ("Hot", "hot"),
    ("Coolwarm", "coolwarm"),
)


def display_range(image, *, manual_min=None, manual_max=None,
                  contrast: float = 1.0) -> tuple[float, float]:
    """Colour-scale limits for an image.

    ``manual_min``/``manual_max`` given → locked range; otherwise the frame's
    own min/max. ``contrast`` narrows the span around its centre (>1 = more
    contrast). Pure function: the image is not modified and the caller passes
    the result straight to ``imshow(vmin=..., vmax=...)``.
    """
    if manual_min is not None and manual_max is not None:
        lo, hi = float(manual_min), float(manual_max)
    else:
        array = np.asarray(image)
        finite = array[np.isfinite(array)]
        if finite.size:
            lo, hi = float(finite.min()), float(finite.max())
        else:
            lo, hi = 0.0, 1.0
    if not (np.isfinite(lo) and np.isfinite(hi)) or hi <= lo:
        hi = lo + 1.0
    contrast_value = float(contrast)
    if not np.isfinite(contrast_value) or contrast_value <= 0:
        contrast_value = 1.0
    centre = (lo + hi) / 2.0
    half = (hi - lo) / 2.0 / contrast_value
    return centre - half, centre + half


def roi_bounds(payload_shape, x0: float, y0: float, x1: float, y1: float):
    """Clamp a drag rectangle to pixel indices ``(r0, r1, c0, c1)`` inclusive.

    The returned tuple is ordered and clipped to the image; ``None`` when the
    selection is a click rather than a drag. Coordinates are matplotlib data
    coordinates: x = column, y = row.
    """
    rows, cols = payload_shape
    if rows <= 0 or cols <= 0:
        return None
    c0 = int(round(min(x0, x1)))
    c1 = int(round(max(x0, x1)))
    r0 = int(round(min(y0, y1)))
    r1 = int(round(max(y0, y1)))
    r0 = max(0, min(rows - 1, r0))
    r1 = max(0, min(rows - 1, r1))
    c0 = max(0, min(cols - 1, c0))
    c1 = max(0, min(cols - 1, c1))
    if r1 <= r0 or c1 <= c0:
        return None
    return r0, r1, c0, c1


def roi_stats(image, roi) -> dict | None:
    """Mean/std/min/max of the ROI, computed from the packet data."""
    if roi is None:
        return None
    r0, r1, c0, c1 = roi
    block = np.asarray(image, dtype=np.float64)[r0:r1 + 1, c0:c1 + 1]
    if block.size == 0:
        return None
    finite = block[np.isfinite(block)]
    if finite.size == 0:
        return {
            "rows": (r0, r1),
            "cols": (c0, c1),
            "mean": float("nan"),
            "std": float("nan"),
            "min": float("nan"),
            "max": float("nan"),
            "pixels": 0,
            "masked_pixels": int(block.size),
        }
    return {
        "rows": (r0, r1),
        "cols": (c0, c1),
        "mean": float(finite.mean()),
        "std": float(finite.std()),
        "min": float(finite.min()),
        "max": float(finite.max()),
        "pixels": int(finite.size),
        "masked_pixels": int(block.size - finite.size),
    }


class IntensityView(QWidget):
    """The single intensity image view: image, colour bar, ROI rectangle.

    The widget is not tied to a window; it can be reparented into the page's
    main layout or into a popout host without losing its figure, limits or
    callbacks.
    """

    #: Emitted on a completed drag, with ``(r0, r1, c0, c1)`` inclusive.
    roi_selected = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure

        self.figure = Figure(figsize=(6.0, 4.0), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.canvas.setMinimumHeight(300)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.canvas)

        self._ax = None
        self._frame_shape = None
        self._drag_start = None
        self.canvas.mpl_connect("button_press_event", self._on_press)
        self.canvas.mpl_connect("button_release_event", self._on_release)
        self.render_empty("Not connected")

    # ------------------------------------------------------------------
    def render(self, image, *, title: str, cmap: str, vmin: float, vmax: float,
               roi=None) -> None:
        """Draw one 2-D display frame, its colour bar and an optional ROI."""
        from matplotlib.patches import Rectangle

        image_array = np.asarray(image)
        if image_array.ndim != 2:
            raise ValueError(
                f"display image must be 2-D, got {image_array.shape}.")
        self._frame_shape = tuple(image_array.shape)
        self.figure.clear()
        ax = self.figure.add_subplot(111)
        self._ax = ax
        # aspect="equal": a pixel is square. With "auto" a 502x542 image was
        # stretched to fill the canvas, turning circles into ellipses.
        artist = ax.imshow(image_array, cmap=cmap, vmin=vmin, vmax=vmax,
                           aspect="equal", origin="upper",
                           interpolation="nearest")
        bar = self.figure.colorbar(artist, ax=ax)
        bar.set_label("counts (a.u.)")
        ax.set_title(title)
        ax.set_xlabel("column")
        ax.set_ylabel("row")
        if roi is not None:
            r0, r1, c0, c1 = roi
            ax.add_patch(Rectangle(
                (c0 - 0.5, r0 - 0.5), c1 - c0 + 1, r1 - r0 + 1,
                fill=False, edgecolor="white", linewidth=1.4))
        self.canvas.draw_idle()

    def render_empty(self, message: str) -> None:
        """Show a message instead of an image (no packet displayed)."""
        self.figure.clear()
        ax = self.figure.add_subplot(111)
        ax.text(0.5, 0.5, message, ha="center", va="center",
                transform=ax.transAxes, color="#5b6470")
        ax.set_xticks([])
        ax.set_yticks([])
        self._ax = None
        self._frame_shape = None
        self.canvas.draw_idle()

    def save_png(self, path, *, dpi: int = 150) -> None:
        """Save the active figure — its current colour bar, range and ROI."""
        self.figure.savefig(path, dpi=dpi)

    # ------------------------------------------------------------------
    # ROI mouse handling. Bound once here, not per host, so the selection
    # works in whichever window holds the view.
    # ------------------------------------------------------------------
    def _on_press(self, event) -> None:
        if self._ax is None:
            return
        if getattr(event, "inaxes", None) is not self._ax:
            return
        if event.button != 1 or event.xdata is None:
            return
        self._drag_start = (float(event.xdata), float(event.ydata))

    def _on_release(self, event) -> None:
        start, self._drag_start = self._drag_start, None
        if start is None or self._frame_shape is None:
            return
        if getattr(event, "inaxes", None) is not self._ax:
            return
        if getattr(event, "xdata", None) is None:
            return
        roi = roi_bounds(self._frame_shape, start[0], start[1],
                         float(event.xdata), float(event.ydata))
        if roi is not None:
            self.roi_selected.emit(roi)
