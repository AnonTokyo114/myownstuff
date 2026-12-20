# Adding an experiment

An experiment is **a JSON configuration file plus a runner**. The file says what
to measure; the runner knows how to drive the instruments and how to save the
result.

Two different jobs live here, and they get confused:

1. **Writing a new configuration** for a kind that already exists — JSON only.
2. **Adding a new kind** — metadata, a validator, a runner, and a window.

## 1. The configuration file

```json
{
  "schema_version": 1,
  "experiment_type": "wetlab_laser_power_vs_voltage",
  "title": "Laser power vs drive voltage",
  "mode": "placeholder",
  "instruments": {
    "daq": {"model": "daq_default", "address": "local"},
    "power_meter": {"model": "pm100d_default", "address": "USB0::0x1313::0x8078"}
  },
  "parameters": {
    "sweep": {"start_v": 0.0, "stop_v": 1.0, "step_v": 0.1,
              "final_voltage_v": 0.0},
    "settling": {"minimum_wait_s": 0.5, "window_readings": 5,
                 "consecutive_stable_windows": 2, "timeout_s": 30.0},
    "acquisition": {"valid_readings_per_point": 10, "read_interval_s": 0.1}
  },
  "results": {"directory": null}
}
```

### Outer fields

| Field | Meaning |
| --- | --- |
| `schema_version` | Currently `1`. Unknown versions are rejected. |
| `experiment_type` | Registry key — decides the parameter schema and the runner. |
| `title` | Shown in the window and used for the results folder name. |
| `mode` | `"hardware"` drives the instruments; `"placeholder"` uses simulated devices. |
| `instruments` | Role key → `{model, address}`. Every **required** role must be present. |
| `parameters` | Free-form, checked by the type's validator. |
| `results` | `{"directory": null}` means "ask me at save time". |

The `instruments` keys must match the `InstrumentRole.key` values of the
registered type. For the built-in experiment those are `daq` and `power_meter`.

### Parameter validation is strict

Unknown keys are **rejected**, not ignored. A typo like `minimum_wait` instead of
`minimum_wait_s` should fail when the file is loaded, not silently fall back to a
default and measure something you did not ask for.

## 2. Where results go

```
results/<title>-<timestamp>/
    config.json      the exact file that was run
    raw.csv          every reading, including ones that failed stability
    summary.csv      one row per sweep point
    run.log          timing and diagnostics
```

`raw.csv` deliberately keeps the rejected readings so the stability criterion can
be re-examined later. Do not discard them.

## 3. Adding a new kind

### 3.1 The registry types

```python
@dataclass(frozen=True)
class InstrumentRole:
    key: str
    label: str
    required: bool = True
    hint: str = ""


@dataclass
class ExperimentType:
    key: str
    title: str
    description: str
    instruments: tuple[InstrumentRole, ...]
    default_parameters: dict[str, Any] = field(default_factory=dict)
    supports: tuple[str, ...] = ()          # "pause_resume", "manual_adjust", ...
    help_path: str | None = None            # repo-relative README
    validator: Callable[[dict[str, Any]], None] | None = None
```

Note what is **not** in `ExperimentType`: there is no `runner` field and no
`window` field. Registration supplies metadata and validation only. The runner is
imported by your own code, and the window is wired in step 3.3.

### 3.2 Write the module: `core/experiments/<name>.py`

```python
from __future__ import annotations

from typing import Any

from core.experiments.registry import (
    ExperimentType, InstrumentRole, register,
)

TYPE_KEY = "voltage_sweep"

DEFAULT_PARAMETERS = {
    "sweep": {"start_v": 0.0, "stop_v": 1.0, "step_v": 0.1},
    "acquisition": {"readings_per_point": 10},
}


def validate_parameters(parameters: dict[str, Any]) -> None:
    """Raise ValueError with a message the user can act on."""
    sweep = parameters.get("sweep")
    if not isinstance(sweep, dict):
        raise ValueError("parameters.sweep must be an object.")
    for key in ("start_v", "stop_v", "step_v"):
        if key not in sweep:
            raise ValueError(f"parameters.sweep.{key} is required.")
    if sweep["step_v"] <= 0:
        raise ValueError("parameters.sweep.step_v must be positive.")
    acquisitions = parameters.get("acquisition", {})
    if int(acquisitions.get("readings_per_point", 1)) < 1:
        raise ValueError(
            "parameters.acquisition.readings_per_point must be at least 1.")


class VoltageSweepRunner:
    """Runs a sweep. No Qt, no widgets."""

    def __init__(self, config) -> None:
        self.config = config

    def run(self, devices, progress=None) -> None:
        progress = progress or (lambda _fraction, _message: None)
        sweep = self.config.parameters["sweep"]
        count = max(1, int(round(
            (sweep["stop_v"] - sweep["start_v"]) / sweep["step_v"])) + 1)
        try:
            for index in range(count):
                volts = sweep["start_v"] + index * sweep["step_v"]
                devices["source"].set_voltage(volts)
                devices["meter"].read_power()
                progress((index + 1) / count, f"{volts:.3f} V")
        finally:
            # A final state in a finally block means an exception mid-sweep
            # still leaves the source where the user asked.
            devices["source"].set_voltage(0.0)


register(ExperimentType(
    key=TYPE_KEY,
    title="Voltage sweep",
    description="Sweep a source voltage and record a meter reading at each point.",
    instruments=(
        InstrumentRole(key="source", label="Voltage source",
                       hint="Supplies the control voltage"),
        InstrumentRole(key="meter",  label="Power meter",
                       hint="Reads the response"),
    ),
    default_parameters=DEFAULT_PARAMETERS,
    supports=(),
    help_path="experiments/voltage_sweep/README.md",
    validator=validate_parameters,
))
```

**Rules for the runner**

- `validate_parameters` raises `ValueError` with an actionable message.
- `run()` takes a `progress` callback and never touches the UI.
- **The final state must be safe**, in a `finally:` block.
- Units are SI at the boundary.
- Anything that can take longer than a second reports progress.

### 3.3 Register the module and wire the window

Import it in `core/experiments/__init__.py` so registration actually happens:

```python
from core.experiments import voltage_sweep  # noqa: F401  (registers on import)
```

Then add the window branch. `ExperimentHubPage._open_window()` currently
explicitly dispatches voltage sweeps and target-power trim to their respective
windows. Registration alone does **not** give you a generic execution window:

`_open_window(self, config)` receives the **loaded configuration object**, not
a key. Branch on `config.experiment_type` and pass `config` through:

```python
# ui/pages/experiment_hub_page.py
def _open_window(self, config) -> None:
    if config.experiment_type == "voltage_sweep":
        from ui.experiments.voltage_sweep_window import VoltageSweepWindow
        window = VoltageSweepWindow(config)
    elif config.experiment_type == "wetlab_laser_power_vs_voltage":
        from ui.experiments.laser_power_window import LaserPowerWindow
        window = LaserPowerWindow(config)
    elif config.experiment_type == "wetlab_laser_power_trim":
        from ui.experiments.laser_power_trim_window import LaserPowerTrimWindow
        window = LaserPowerTrimWindow(config)
    else:
        raise ValueError(f"No window for {config.experiment_type!r}")
    window.show()
    self._windows.append(window)
    window.destroyed.connect(
        lambda *_: self._windows.remove(window)
        if window in self._windows else None)
```

Preserve that method's existing window-reference and lifecycle handling.

### 3.4 The window

If the parameters are more than a handful of numbers, write a small form under
`ui/experiments/` that builds and saves the JSON above. It should:

- Validate on save using the **same** `validate_parameters` the registry holds.
- Never connect to instruments — that is the Run button's job.
- Show the resolved output directory before starting.
- Run the sweep on a worker (the runner is synchronous and will block otherwise).

## 4. Running

```text
python main.py            -> Experiment -> Open file -> Run
```

`placeholder` mode is the intended first run: it exercises the whole pipeline —
device binding, sweep loop, stability check, CSV writing — without hardware.

The two valid modes are exactly `"hardware"` and `"placeholder"`
(`core.experiments.config.MODES`). There is no `"real"` — the loader rejects
anything else.

## 5. Tests

- `validate_parameters` rejects each field you claimed it would.
- The sweep produces the expected number of points, including the endpoint
  behaviour you chose.
- A failure mid-run still applies the final-state command.
- The placeholder devices make the run deterministic enough to assert on.

Put them in `tests/test_experiments_<name>.py`. The existing implementation is
`core/experiments/wetlab_laser.py` + `core/experiments/laser_power_curve.py`
with `tests/test_experiments.py`, and is worth reading before writing a new one.
