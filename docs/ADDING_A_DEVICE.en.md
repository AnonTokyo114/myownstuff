# Adding a device GUI

This walks through adding one instrument end to end, using a fictional
"power meter" as the example. Six files, five of which you have to touch.

The same pattern is used by every device in this repository: a driver in
`core/`, a registration entry, a PySide6 page, a standalone entry point, and a
card in the device hub. The standalones are **separate processes**
(`QProcess.startDetached`), so a device window never blocks the main window and
never dies with it.

> If you only need to fill in an existing category (for example another laser
> type that uses the same page), skip to
> [Filling an existing category](#filling-an-existing-category).

## Quick start: generate the skeleton

```bat
python tools\new_device.py powermeter "Power Meter"
```

It writes `core/powermeter.py`, `ui/pages/powermeter_page.py` and
`devicegui/powermeter_app.py` with the wiring already in place, and prints the
three registration snippets you still have to paste. Read the generated files
before committing; they are a starting point, not a finished driver.

## 1. Write the driver: `core/powermeter.py`

The driver is **pure logic plus transport** — no Qt, no widgets, no dialogs.
That is what lets the tests exercise it without a GUI or an instrument.

A driver needs three things:

```python
from __future__ import annotations

from core.transport import Transport, TransportError


class PowerMeterError(RuntimeError):
    """Anything the user needs to know about."""


class PowerMeter:
    """Thin wrapper over the instrument's command set."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def connect(self) -> "PowerMeter":
        self._transport.open()
        ident = self._transport.query("*IDN?")
        if "EXPECTED" not in ident.upper():
            self._transport.close()
            raise PowerMeterError(f"Unexpected instrument: {ident}")
        return self

    def close(self) -> None:
        # Put the instrument in a safe state first, then close.
        try:
            self.set_output(False)
        finally:
            self._transport.close()

    def read_power(self) -> float:
        text = self._transport.query("READ?")
        try:
            return float(text)
        except ValueError:
            raise PowerMeterError(f"Unparseable reply: {text!r}") from None
```

**Checklist for the driver**

- `connect()` validates the identity and closes on failure — never leave a
  transport open because the instrument turned out to be the wrong model.
- `close()` restores a safe state **before** closing the link. For anything
  with an output, that means turning it off first.
- Every parse failure becomes a `PowerMeterError` with the raw reply in the
  message. A bare `float()` `ValueError` reaching the UI tells the user
  nothing.
- Units: convert to SI (V, A, W, s) at the driver boundary. The page and the
  results files should never have to guess.
- No `import numpy` at module level unless you need it. `core/devices.py` is
  imported on startup and must stay light.

**Also provide a placeholder** when the instrument may not be present:

```python
class PlaceholderPowerMeter(PowerMeter):
    """Same surface, deterministic fake readings, no transport."""

    def __init__(self) -> None:
        super().__init__(None)      # or a fake transport

    def read_power(self) -> float:
        return 1.234e-3
```

The placeholder is what the experiment runner uses in `placeholder` mode, and
what the GUI falls back to when the vendor runtime is missing.

## 2. Register the model: `core/devices.py`

```python
DEVICES["powermeter"] = [
    DeviceSpec(
        model="EXP-PM100",
        label="Power Meter (EXP-PM100)",
        factory="core.powermeter:PowerMeter",
        placeholder="core.powermeter:PlaceholderPowerMeter",
        transport="serial",          # or "visa" / "ni-daq"
        defaults={"baud": 9600},
    ),
]
```

`factory` and `placeholder` are `"module:Class"` strings, imported **lazily**
inside the factory function. Do not add a top-level import of your driver here:
`core/devices.py` is loaded before the GUI starts, and a missing vendor package
must not take the whole application down.

## 3. Write the page: `ui/pages/powermeter_page.py`

A device page is a `QWidget` that owns a `DeviceSelector` and shows the
instrument's state. The important rules:

- **Background work only.** Every instrument call goes through
  `self._tasks.submit(...)` with `on_done` / `on_failed` callbacks. Blocking the
  event loop freezes the window, including the OFF buttons.
- **Confirm, do not assume.** After sending a command, read the state back. If
  the instrument reports something else, say so — do not display the value you
  asked for.
- **Cancel must not undo a newer action.** Keep a session counter; increment it
  on cancel, reload and disconnect, and have callbacks check it before touching
  the UI.
- **Queued OFF wins.** If the user asks for OFF while an operation is running,
  remember it and run it once the operation finishes.

```python
class PowerMeterPage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.selector = DeviceSelector(self, "powermeter")
        self.read_btn = QPushButton("Read power")
        self.read_btn.clicked.connect(self.read_once)

    def read_once(self) -> None:
        device = self.selector.device
        if device is None:
            return
        self._tasks.submit(
            device.read_power,
            on_done=lambda w: self.value_label.setText(f"{w:.6g} W"),
            on_failed=lambda m: self.status.setText(f"Read failed: {m}"),
        )
```

## 4. Standalone entry point: `devicegui/powermeter_app.py`

```python
from __future__ import annotations

from PySide6.QtWidgets import QApplication

from devicegui.base import run_standalone
from ui.pages.powermeter_page import PowerMeterPage


def main() -> int:
    return run_standalone("Power Meter", PowerMeterPage)


if __name__ == "__main__":
    raise SystemExit(main())
```

`run_standalone` applies the shared theme, sets the window title and runs the
event loop. Do not build your own `QApplication` here.

## 5. Two registrations

**`devicegui/base.py`** — so the hub lists it:

```python
DEVICE_APPS["powermeter"] = DeviceApp(
    key="powermeter",
    title="Power Meter",
    icon="◐",
    summary="Optical power readings over serial.",
    module="devicegui.powermeter_app",
)
```

**`devicegui/others_app.py`** (or the matching category app) — so it is
reachable from the "Other instruments" window as well.

## 6. Tests

At minimum:

- The driver against a fake transport: parse failures, identity mismatch,
  `close()` turning the output off, and a timeout surfacing as
  `PowerMeterError`.
- The placeholder returning deterministic values.
- The page's callback contracts: failure leaves the previous reading visible and
  reports why; cancel does not resurrect an old result.

Look at `tests/test_afg3102.py` and `tests/test_afg_editor_state.py` for the
fake-transport and state-machine patterns.

## Checklist

- [ ] Driver has no Qt import and no module-level numpy
- [ ] `connect()` validates identity and closes on failure
- [ ] `close()` restores a safe state first
- [ ] Parse errors carry the raw reply
- [ ] Placeholder exists and is deterministic
- [ ] Registered in `core/devices.py` with lazy factory strings
- [ ] Page does all I/O through the task runner
- [ ] Page reads state back instead of assuming success
- [ ] Session counter guards stale callbacks
- [ ] Queued OFF handled at the end of every operation
- [ ] Standalone uses `run_standalone`
- [ ] Registered in `devicegui/base.py` and the category app
- [ ] Tests cover driver, placeholder and the callback contracts
- [ ] `python -m unittest discover -s tests` passes

## Filling an existing category

If the page and the driver already exist and you are adding a variant that
speaks the same commands, you only need a new `DeviceSpec` in
`core/devices.py`:

```python
DEVICES["laser"].append(
    DeviceSpec(
        model="EXP-LD-2",
        label="Laser Diode (EXP-LD-2)",
        factory="core.laser:PowerTechnologyLaser",
        placeholder="core.laser:PlaceholderLaser",
        transport="serial",
        defaults={"baud": 19200},
    )
)
```

No page, entry point or hub change is needed — the existing card lists every
spec in that category.

## Common problems

**The device does not appear in the hub.** The `DeviceApp` key must match the
`kind` used by the page's `DeviceSelector`, and the module string must point at
a real `main`.

**"No module named ..." when connecting.** The factory import is lazy, so this
surfaces on connect rather than at startup. That is intended: make the message
name the missing package.

**The window freezes.** An instrument call is running on the UI thread. Every
call must go through `self._tasks.submit(...)`.

**OFF did not happen.** Check that the OFF request is queued during the
operation (`_queue_off`) and drained in the single `_finish_operation()` exit
path, not duplicated in each handler.
