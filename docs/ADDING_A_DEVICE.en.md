# Adding a device GUI

This is the complete route for one instrument, end to end. Five files, and only
one of them is the driver you actually have to think about.

Every device in this repository follows the same shape:

```
core/<name>.py            driver: pure logic + transport, no Qt
core/devices.py           one DeviceSpec entry per model
ui/pages/<name>_page.py   the PySide6 page
devicegui/<name>_app.py   standalone entry point
devicegui/base.py         DeviceApp entry + create_device_window() branch
```

The standalone windows run as **separate processes** (`QProcess.startDetached`),
so a device window never blocks the main window and never dies with it.

> Adding another model that speaks the same commands? Skip to
> [Filling an existing category](#filling-an-existing-category).

## Quick start: generate the skeleton

```bat
python tools\new_device.py examplemeter --name "Example Meter" --class-name ExampleMeter --transports local --method value --dry-run
```

`--dry-run` prints the three files without writing them. Drop it to write
`core/examplemeter.py`, `ui/pages/examplemeter_page.py` and
`devicegui/examplemeter_app.py`. The scaffold also prints the registration
snippets you still have to paste.

**Pass `--class-name` explicitly.** Without it the class name is the kind
with its first letter capitalised — `Examplemeter`, not `ExampleMeter` —
and every example below would import a name that does not exist.

Arguments:

| Argument | Meaning |
| --- | --- |
| `kind` (positional) | Device category; also the module name. Lower case, no spaces. |
| `--name` | Display name. Defaults to the capitalised kind. |
| `--class-name` | Driver class name. Defaults to the capitalised kind. |
| `--transports` | Comma-separated: `serial`, `visa`, `local`, ... |
| `--method` | Name of the main read method. Defaults to `value`, giving `read_value()`. |
| `--force` | Overwrite existing files. |

Read the generated driver before committing: the real class contains protocol
`TODO`s, and the generated `Placeholder` is what you exercise the UI with first.

## 1. Write the driver: `core/examplemeter.py`

The driver is **logic plus transport only** — no Qt, no widgets, no dialogs. That
is what lets tests exercise it with a fake transport and no instrument.

```python
from __future__ import annotations

from core.transport import Transport


class ExampleMeterError(RuntimeError):
    """Anything the user needs to be told about."""


class ExampleMeter:
    """Thin wrapper over the instrument's command set."""

    def __init__(self, transport: Transport, **options) -> None:
        self._transport = transport
        self._options = options

    def connect(self) -> "ExampleMeter":
        self._transport.open()
        ident = self._transport.query_text("*IDN?")
        if "EXPECTED" not in ident.upper():
            self._transport.close()
            raise ExampleMeterError(f"Unexpected instrument: {ident}")
        return self

    def close(self) -> None:
        # Restore a safe state FIRST, then release the link.
        try:
            self.set_output(False)
        finally:
            self._transport.close()

    def read_value(self) -> float:
        text = self._transport.query_text("READ?")
        try:
            return float(text)
        except ValueError:
            raise ExampleMeterError(f"Unparseable reply: {text!r}") from None

    def set_output(self, enabled: bool) -> None:
        self._transport.write_text(f"OUTP {'ON' if enabled else 'OFF'}")


class PlaceholderExampleMeter(ExampleMeter):
    """Same surface, deterministic values, no transport."""

    def __init__(self, transport=None, **options) -> None:
        super().__init__(transport, **options)

    def connect(self) -> "PlaceholderExampleMeter":
        return self

    def close(self) -> None:
        return None

    def read_value(self) -> float:
        return 1.234e-3

    def set_output(self, enabled: bool) -> None:
        return None
```

**Driver checklist**

- `connect()` validates identity and **closes on failure** — never leave a
  transport open because the instrument turned out to be the wrong model.
- `close()` restores a safe state **before** closing the link. For anything with
  an output, that means turning it off first.
- Every parse failure becomes a driver exception carrying the raw reply. A bare
  `float()` `ValueError` reaching the UI tells the user nothing.
- Units are SI at the driver boundary (V, A, W, s). The page and the results
  files should never have to guess.
- No `import numpy` at module level unless you need it: `core/devices.py` is
  imported during startup and must stay light.

The placeholder is what the experiment runner uses in `placeholder` mode, and
what the GUI should fall back to when the vendor runtime is absent.

## 2. Register the model: `core/devices.py`

`DeviceSpec` has exactly five fields:

```python
@dataclass(frozen=True)
class DeviceSpec:
    key: str
    name: str
    transports: tuple[str, ...]
    description: str
    factory: Callable[..., object]      # (transport, **options) -> device
```

Add lazy factory functions and a list:

```python
def _make_examplemeter(transport, **options):
    from core.examplemeter import ExampleMeter
    return ExampleMeter(transport, **options)


def _make_placeholder_examplemeter(transport, **options):
    from core.examplemeter import PlaceholderExampleMeter
    return PlaceholderExampleMeter(transport, **options)


DEVICES["examplemeter"] = [
    DeviceSpec(
        key="examplemeter_default",
        name="Example Meter",
        transports=("local",),
        description="Example instrument.",
        factory=_make_examplemeter,
    ),
    DeviceSpec(
        key="placeholder",
        name="Placeholder device",
        transports=("local",),
        description="No hardware.",
        factory=_make_placeholder_examplemeter,
    ),
]
```

**The imports are lazy on purpose.** `core/devices.py` is loaded before the GUI
starts, and a missing vendor package must not take the whole application down.
The failure then surfaces on connect, where you can say which package is missing.

## 3. Write the page: `ui/pages/examplemeter_page.py`

A device page is a `QWidget` owning a `DeviceSelector`. The rules that matter:

- **Background work only.** Every instrument call goes through
  `self._tasks.submit(...)` with `on_done` / `on_failed` callbacks. Blocking the
  event loop freezes the window, including the OFF button.
- **Confirm, do not assume.** After sending a command, read the state back. If
  the instrument reports something else, say so — do not display the value you
  asked for.
- **Cancel must not undo a newer action.** Keep a session counter, bump it on
  cancel/reload/disconnect, and have callbacks check it before touching the UI.
- **A queued OFF wins.** If the user asks for OFF while an operation is running,
  remember it and run it once that operation finishes.

`DeviceSelector` takes the device kind as a keyword and nothing positional:

```python
DeviceSelector(*, kind, device_options=None, hint="", parent=None)
```

- `kind` — the key of the `DEVICES` list to offer.
- `device_options` — a callable returning extra keyword arguments passed to the
  spec's factory when connecting. Use it for per-page options; return `{}` when
  you have none.
- `hint` — one line shown under the device list.

The selector connects and disconnects itself; `selector.device` is the live
object or `None`.

The task guard is `DeviceTaskSession(owner)`. It reads two attributes off the
owning widget: `owner._session` (an integer generation you bump on
connect/disconnect/close) and `owner.device` (the live object, possibly `None`).
A task whose generation or device no longer matches is dropped instead of
touching the UI.

```python
from ui.workers import DeviceTaskSession


class ExampleMeterPage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        # Generation counter and task guard — required before any submit().
        self._session = 0
        self._busy = False
        self._tasks = DeviceTaskSession(self)

        self.selector = DeviceSelector(
            kind="examplemeter",
            device_options=self._device_options,
            hint="Choose 'Placeholder device' to try it without hardware.",
        )
        self.read_btn = QPushButton("Read")
        self.read_btn.clicked.connect(self.read_once)
        self.value_label = QLabel("—")
        self.status = QLabel("")

    # DeviceTaskSession reads these two from the owner.
    @property
    def device(self):
        return self.selector.device

    def _device_options(self) -> dict:
        return {}

    def read_once(self) -> None:
        device = self.device
        if device is None:
            self.status.setText("Connect first.")
            return
        self._tasks.submit(
            device.read_value,
            on_done=lambda v: self.value_label.setText(f"{v:.6g}"),
            on_failed=lambda m: self.status.setText(f"Read failed: {m}"),
        )
```

Bump `self._session` whenever the connection changes (`+= 1`), otherwise a
reply that arrives after a disconnect will still update the labels.

`ui/pages/stage_page.py` is the shortest complete page using this pattern; copy
its connect/disconnect handlers rather than re-deriving them.

`ConnectionDialog(transports, *, kind, configs, device_name, parent)` is a
different widget — it edits connection settings without connecting. Do not
confuse the two.

## 4. Standalone entry point: `devicegui/examplemeter_app.py`

```python
from __future__ import annotations

from devicegui.base import run_device_app


def main() -> int:
    return run_device_app("examplemeter")


if __name__ == "__main__":
    raise SystemExit(main())
```

`run_device_app(kind)` locks `QT_API` before any Qt import, configures the
matplotlib backend only for devices that draw (see `DRAWS_PLOTS`), applies the
shared theme and runs the event loop. Do not build your own `QApplication`.

It dispatches through `create_device_window(kind)`.

## 5. Two registrations

**`devicegui/base.py` — add a `DeviceApp`:**

```python
DEVICE_APPS["examplemeter"] = DeviceApp(
    key="examplemeter",
    title="Example Meter",
    icon="M",
    summary="Example instrument.",
    module="devicegui.examplemeter_app",
)
```

Fields: `key`, `title`, `icon`, `summary`, `module`, plus optional
`implemented=False` (placeholder card) and `members=(...)` (fold other kinds
under this entry's dropdown).

**`create_device_window()` — add the branch**, before the fallback:

```python
if kind == "examplemeter":
    from ui.pages.examplemeter_page import ExampleMeterPage
    return ExampleMeterPage()
```

Without this branch the window falls back to `create_device_subpage(kind)`,
which renders a placeholder explanation instead of your page.

**To place it under "Other instruments"**, add `examplemeter` to that app's
`members` tuple; it then appears in the dropdown instead of getting its own card.

## 6. Try it

```bat
python -m devicegui.examplemeter_app
```

Select Placeholder, connect, read, disconnect/reconnect, close. Then check the
same launch from the main GUI (Device Interface → Example Meter → Launch).

## 7. Tests

At minimum:

- The driver against a fake transport: parse failures, identity mismatch,
  `close()` turning the output off, a timeout surfacing as
  `ExampleMeterError`.
- The placeholder returning deterministic values.
- The page's callback contracts: failure leaves the previous reading visible and
  reports why; cancel does not resurrect an old result.

See `tests/test_afg3102.py` for the fake-transport pattern and
`tests/test_afg_editor_state.py` for the state-machine patterns.

## Checklist

- [ ] Driver imports no Qt and no module-level numpy
- [ ] `connect()` validates identity and closes on failure
- [ ] `close()` restores a safe state first
- [ ] Parse errors carry the raw reply
- [ ] Placeholder exists and is deterministic
- [ ] `DeviceSpec` added with lazy factory functions
- [ ] `DeviceApp` added to `DEVICE_APPS`
- [ ] Branch added to `create_device_window()`
- [ ] Page does all I/O through the task runner
- [ ] Page reads state back instead of assuming success
- [ ] Session counter guards stale callbacks
- [ ] Queued OFF handled at the single `_finish_operation()` exit
- [ ] Standalone uses `run_device_app`
- [ ] Tests cover driver, placeholder and callback contracts
- [ ] `python -m unittest discover -s tests` passes

## Filling an existing category

If the page and driver exist and you are adding a variant that speaks the same
commands, only a new `DeviceSpec` is needed:

```python
DEVICES["examplemeter"].append(
    DeviceSpec(
        key="examplemeter_v2",
        name="Example Meter v2",
        transports=("serial",),
        description="Same protocol, newer firmware.",
        factory=_make_examplemeter,
    )
)
```

No page, entry point or hub change — the existing card lists every spec in that
category.

## Common problems

**The device does not appear in the hub.** The `DeviceApp.key` must match the
`kind` your page passes to `DeviceSelector`, and `module` must point at a real
`main`.

**"No module named ..." when connecting.** That is the lazy factory working as
intended. Make the message name the package to install.

**The window freezes.** An instrument call is running on the UI thread. Every
call must go through `self._tasks.submit(...)`.

**The window shows a placeholder page.** You added the `DeviceApp` but not the
`create_device_window()` branch, so the fallback ran.

**OFF did not happen.** Check that the OFF request is queued (`_queue_off`) and
drained in the single `_finish_operation()` exit path, not duplicated per
handler.
