"""Registry of standalone calculators.

Same shape as ``devicegui.base.DEVICE_APPS``: the hub page reads this table and
starts the module as its own process. Nothing here imports a GUI toolkit, so the
list can be imported by tests and by the PySide6 window alike.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CalculatorApp:
    """One standalone calculator window."""

    key: str
    title: str
    icon: str
    summary: str
    module: str
    #: False when the module is a stub that cannot open yet
    implemented: bool = True


CALCULATORS: dict[str, CalculatorApp] = {
    "lorentzian_fit": CalculatorApp(
        key="lorentzian_fit",
        title="Lorentzian Fit Calculator",
        icon="∿",
        summary=(
            "Fit a single Lorentzian line to a CSV: drag to select a range, "
            "click to exclude points, lock or bound parameters, watch the "
            "residuals, and export the fitted curve with approximate 1σ errors."
        ),
        module="calculators.lorentzian_fit_app",
    ),
}


def all_calculators() -> list[CalculatorApp]:
    """Every registered calculator, in a stable order."""
    return [CALCULATORS[key] for key in sorted(CALCULATORS)]
