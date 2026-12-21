"""Standalone calculators.

Each entry here is a **separate process** with its own GUI toolkit. The main
PySide6 window only lists them and starts them, exactly like ``devicegui/``.

They are deliberately not embedded: the Lorentzian fit workbench and Error
Propagation calculator are Tkinter applications, and running a second event
loop inside a Qt application is not supported.
"""

from __future__ import annotations

from calculators.registry import (
    CALCULATORS,
    CalculatorApp,
    all_calculators,
)

__all__ = ["CALCULATORS", "CalculatorApp", "all_calculators"]
