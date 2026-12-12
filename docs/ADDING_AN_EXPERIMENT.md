# Adding an experiment

An experiment is a **JSON file plus a runner**. The file describes what to
measure; the runner knows how to talk to the instruments and how to save the
result. The menu and the parser both read a registry, so adding a new kind of
experiment does not touch the windows.

There are two different jobs here, and they are usually confused:

1. **Writing a new experiment file** for a kind that already exists — you only
   edit JSON.
2. **Adding a new kind of experiment** — you write a runner and register it.

## 1. The file format

```json
{
  "schema_version": 1,
  "experiment_type": "wetlab_laser_power_vs_voltage",
  "title": "Laser power vs drive voltage",
  "mode": "placeholder",
  "instruments": {
    "source": {"model": "EXP-LD-2", "address": "COM5"},
    "meter": {"model": "EXP-PM100", "address": "COM6"}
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

### Outer fields (every experiment)

| Field | Meaning |
| --- | --- |
| `schema_version` | Currently `1`. The loader rejects anything it does not know. |
| `experiment_type` | Registry key. Decides which runner and which parameter schema. |
| `title` | Shown in the window and used as the results folder name. |
| `mode` | `"placeholder"` uses simulated devices; `"real"` uses the instruments. |
| `instruments` | Role name → `{model, address}`. Every role the runner needs must be present. |
| `parameters` | Free-form, validated by the runner. |
| `results` | `{"directory": null}` means "ask me at save time". |

### Parameter validation

Unknown keys are **rejected**, not ignored. A typo like `minimum_wait` instead of
`minimum_wait_s` should fail loudly when the file is loaded, not silently fall
back to a default and measure something you did not ask for.

## 2. Where results go

```
results/<title>-<timestamp>/
    config.json      the exact file that was run
    raw.csv          every reading, including the ones that failed stability
    summary.csv      one row per sweep point
    run.log          timing and diagnostics
```

`raw.csv` keeps the rejected readings so the stability criterion can be
re-examined later. Do not discard them.

## 3. Adding a new kind of experiment

### 3.1 Write the runner: `core/experiments/<name>.py`

A runner is a class with three responsibilities: validate parameters, run the
sweep, and write results. It must not import Qt.

```python
from __future__ import annotations

from core.experiments.registry import ExperimentType, register


class VoltageSweep:
    """Drive a source, read a meter, save a curve."""

    def __init__(self, config) -> None:
        self.config = config

    def validate(self) -> None:
        sweep = self.config.parameters["sweep"]
        if sweep["step_v"] <= 0:
            raise ValueError("step_v must be positive.")

    def run(self, devices, progress=None) -> "Result":
        progress = progress or (lambda _f, _m: None)
        voltages = self._voltages()
        rows = []
        for index, volts in enumerate(voltages):
            devices["source"].set_voltage(volts)
            reading = devices["meter"].read_power()
            rows.append((volts, reading))
            progress(index / len(voltages), f"{volts:.3f} V")
        return self._build(rows)

    def _voltages(self):
        sweep = self.config.parameters["sweep"]
        start, stop = sweep["start_v"], sweep["stop_v"]
        step = sweep["step_v"]
        values = []
        volts = start
        while volts <= stop + 1e-12:
            values.append(round(volts, 12))
            volts += step
        return values
```

**Rules for the runner**

- `validate()` raises `ValueError` with a message the user can act on.
- `run()` takes a `progress` callback and never touches the UI directly.
- **The final state must be safe.** If the file specifies a final voltage, apply
  it in a `finally:` block so an exception mid-sweep still leaves the source
  where the user asked.
- Units are SI at the boundary.
- Anything that can take longer than a second must report progress.

### 3.2 Register it

```python
register(ExperimentType(
    key="voltage_sweep",
    title="Voltage sweep",
    summary="Sweep a source voltage and record a meter reading at each point.",
    runner="core.experiments.voltage_sweep:VoltageSweep",
    roles=("source", "meter"),
    window="ui.experiments.voltage_sweep_window:VoltageSweepWindow",
))
```

`key` is what goes in `experiment_type`. `roles` is the set of instrument role
names the runner expects. The window is what the Experiment page opens; if you
omit it, the generic file editor is used.

Registration happens at import time, so add the module to
`core/experiments/__init__.py`:

```python
from core.experiments import voltage_sweep  # noqa: F401  (registers)
```

### 3.3 The window (optional)

If the parameters are more than a handful of numbers, write a small form under
`ui/experiments/` that builds and saves the JSON above. It should:

- Validate on save, using the runner's own `validate()`.
- Never connect to instruments — that is the run button's job.
- Show the resolved output directory before starting.

## 4. Running

```bash
# from the GUI: Experiment -> Open file -> Run
python main.py
```

`placeholder` mode is the intended first run: it exercises the whole pipeline
(device selection, sweep loop, stability check, CSV writing) without hardware.

## 5. Tests

- `validate()` rejects each field you said it would.
- The sweep produces the expected number of points, including the endpoint
  behaviour you chose.
- A failure mid-run still applies the final-state command.
- The placeholder devices make the run deterministic enough to assert on.

Put them in `tests/test_experiments_<name>.py` and use
`tests/fixtures/` for sample configs.
