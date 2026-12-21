# Personal Research GUI and Calculators

[English](README.en.md) | [中文](README.md)

A PySide6 desktop toolbox for laboratory research: calculations, plotting,
optical models, individual instrument control, and coordinated experiments.
The interface is in English; many source comments and older detailed guides
are in Chinese. This English entry point describes the current implementation.

The intended reader has basic Python and laboratory experience. Start with
simulated devices, then configure the drivers and connections for your hardware.

## Contents

- [Install and launch](#install-and-launch)
- [First experiment without hardware](#first-experiment-without-hardware)
- [Tools and instrument controls](#tools-and-instrument-controls)
- [Configuration and results](#configuration-and-results)
- [Architecture and code map](#architecture-and-code-map)
- [Make changes](#make-changes)
- [Run tests](#run-tests)
- [Troubleshooting](#troubleshooting)
- [Maintain and hand over the project](#maintain-and-hand-over-the-project)

## Install and launch

### Choose an environment

Use a separate virtual environment for this repository. Python 3.12 is a
reasonable starting point for the software-only workflow: the automated
regression suite has been exercised with Python 3.12 on Linux. The supplied
Windows setup script asks for Python 3.10 or later. Compatibility with a
particular instrument also depends on its vendor runtime and Python bindings;
check that combination before choosing the lab computer's interpreter.

The `.bat` launchers are for Windows. The manual commands below also describe
how to create an environment on a desktop Linux installation. There is no
complete certification matrix for every operating system and Python version.

Install [Python](https://www.python.org/downloads/) and
[Git](https://git-scm.com/downloads) if needed. On Windows, make Python available
on PATH during installation. Clone the repository:

```text
git clone https://github.com/AnonTokyo114/myownstuff.git
cd myownstuff
```

### Windows

With Python available on PATH, run `setup.bat`, then `run.bat`. Setup creates
`.venv`, installs [requirements.txt](requirements.txt), and checks imports.

Alternatively, use PowerShell from the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

`run.bat` uses the project's `.venv` when present and falls back to system
Python otherwise. For diagnosis, run `main.py` with `python.exe` in a terminal
so that import errors and tracebacks remain visible.

In VS Code, select `.venv\Scripts\python.exe` with **Python: Select Interpreter**.
Check which interpreter the terminal or debugger is actually using:

```text
python -c "import sys; print(sys.executable); print(sys.version)"
```

### Linux desktop

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python main.py
```

A normal interactive GUI needs a working graphical session and Qt's platform
libraries. `QT_QPA_PLATFORM=offscreen` is useful for automated GUI tests on a
headless machine; it does not provide an interactive desktop.

### Python packages and vendor drivers are separate

| Use | Additional system requirement |
| --- | --- |
| Calculators, plots, optical models, simulated devices | Packages in `requirements.txt`; no instrument required |
| Serial instruments | Suitable USB/serial driver and permission to access the port |
| PM100D or AFG3102 through VISA | A working VISA backend/runtime compatible with the resource and operating system |
| NI analog output | NI-DAQmx system driver as well as the Python `nidaqmx` package |

The Qt dependency is **PySide6-Essentials**. Use this project's launchers, which
select PySide6 before importing Matplotlib's Qt backend; mixing Qt bindings in
the same process can cause failures.

For an offline Windows lab computer, `download_wheels.bat` downloads packages
to `wheels/`; `setup.bat` uses that directory when it exists. Prepare the
downloads with a matching operating system, Python version and architecture.
Vendor runtimes need their own installers. Do not copy `.venv` between machines
or locations: rebuild it. Keep the project environment outside cloud-synced
folders where practical.

For a minimal Stage installation, see
[requirements-stage.txt](requirements-stage.txt) and `setup_stage.bat`. That
smaller environment is not sufficient for the full application or all devices.

## First experiment without hardware

1. Launch the main application and open **Experiment**.
2. Click **Import experiment file…** and choose
   [examples/quickstart_placeholder.experiment.json](examples/quickstart_placeholder.experiment.json).
3. Check that the mode label reads **placeholder**. In **both** device selectors,
   explicitly choose **Placeholder device** and click **Connect**.
4. Check the preview: three simulated points, 0, 0.5 and 1 V, with ten formal
   readings per point. Click **Start**. This example reaches 1 V, so the existing
   **LASER SAFETY** confirmation can appear even for the simulated DAQ. For this
   software-only walkthrough, verify both selectors are Placeholder devices and
   accept the confirmation to continue.
5. Expect three successful result rows and a power-versus-voltage plot. Open
   the run directory shown in the log and inspect `config.json`, `raw.csv`,
   `summary.csv` and `events.log`.

These are simulated voltages and synthetic power readings. This example uses
loose stability tolerances for a quick software demonstration; determine
appropriate acquisition settings separately for a real experiment.

Importing JSON fills a form; it does not connect devices or start execution.
The mode label and the connected devices must agree. A placeholder label alone
does not turn an actual device into a simulator. The application rejects a run
whose declared mode conflicts with its device bindings.

Editing an experiment file on disk does not replace a configuration already
loaded into a window. Re-import it, or change the form and use **Save config as…**.

## Tools and instrument controls

The main navigation is **Home**, **Calculus**, **Formula Renderer**, **Optics**,
**Experiment**, **Matrix Calculator**, **Plotter**, **Other Calculators**, and
**Device Interface**.

| Tool | Current scope |
| --- | --- |
| Calculus | Numerical and symbolic integration, derivatives, partial derivatives and Taylor expansion |
| Formula Renderer | LaTeX preview and image export |
| Optics | Ideal paraxial/thin-lens and spherical-surface ray tracing, in separate windows; Fourier Optics is a placeholder |
| Matrix Calculator | Matrix operations, eigenvalues, a 1D finite-difference eigenproblem and parameter scans |
| Plotter | CSV/TSV plotting, X selection without zoom, selected-X fitting and single-peak Lorentzian/Gaussian models |
| Other Calculators | Standalone Error Propagation (formula uncertainty, correlations, weighted mean) and Lorentzian Fit tools |
| Experiment | Registered experiments: Wetlab Laser voltage sweep and target-power feedback trim |
| Device Interface | Launches individual device applications in separate processes |

The implemented device windows are ASI LX-4000 stage control, NI analog output,
Thorlabs FW102C filter wheel, Thorlabs PM100D, Tektronix AFG3102 and Heliotis C4.
The filter wheel, PM100D and AFG3102 are under **Other instruments**. Laser and
Oscilloscope remain placeholders. For Heliotis JSON settings and paired TIFF /
NPZ single-burst export, see [the camera file guide](docs/HELIOTIS_FILES.en.md).

Device windows can also be launched directly with the project interpreter:

```text
python -m devicegui.stage_app
python -m devicegui.daq_app
python -m devicegui.filterwheel_app
python -m devicegui.pm100d_app
python -m devicegui.afg3102_app
python -m devicegui.camera_app
```

Here and in the developer commands below, `python` must refer to the project
environment. Activate it, or substitute `.venv\Scripts\python.exe` on Windows
or `.venv/bin/python` on Linux.

Closing the main launcher does not necessarily close its separate device
processes. Close the device window itself to invoke its cleanup. The launcher's
process indicator reports whether a program is running, not the instrument's
physical output state.

### Plotter selection and fitting

After drawing a plot, **Select X** is the default interaction. Selection and
navigation are independent:

1. **Select X**: left-drag horizontally on a data axes to record and highlight a
   raw-data X interval. **Neither X nor Y limits change.** A click, a too-short
   X drag, release outside the axes or cross-axes drag leaves the selection
   unchanged. A horizontal gesture is sufficient; rectangle height is irrelevant.
2. **Zoom / Pan**: explicitly click the toolbar Zoom tool before dragging a
   rectangle to zoom. Pan moves the view. Neither action creates or replaces a
   fit selection. Click **Select X** in the selection panel to return to selection.
3. **Fit selected X range**: fits only the current **Fit series**, using finite
   raw points with `xmin <= x <= xmax`; Y is not a filter. The button is disabled
   without a selection or when the series is on another axes.
4. **Clear selection**: removes the selection while keeping the view. An old
   selected-range fit is marked stale.
5. **Home**: restores the plot's initial view and keeps the selection and committed
   fit result.

The selection panel shows `Series:`, `Selected X range:`, `Valid points:` and
`Distinct X:`. **Fit full data** and **Fit selected X range** are separate from
zoom/pan and never run automatically on selection. Invalid X/Y values are
excluded before counting; insufficient distinct X values report an error instead
of expanding the range or falling back to full data (linear/exponential need 2,
quadratic 3, Lorentzian/Gaussian 5). Selected-range fit notes record the series,
model, X range and actual N, and the fit curve is drawn only inside that range.
Changing selection, Fit series, model, data or file marks or discards old
selected-range results; background tasks freeze their data/model/selection and
stale tasks cannot overwrite newer state. Saved images include the annotations.

### Other Calculators

**Other Calculators** launches standalone calculator processes:

- **Error Propagation**: enter a formula, measured values and standard
  uncertainties (1σ); get the result ± total uncertainty, relative uncertainty
  and each input's contribution. Inputs are independent by default; pairwise
  correlations can be added under **Advanced settings** to include covariance
  terms. A **Weighted mean** mode uses \(1/u_i^2\) weights (or generalized
  least squares with correlations) and reports \(\chi^2\). Built-in examples
  include Gaussian beam power density, resistance, density, Lorentzian/Gaussian
  peak area, Q factor, lifetime, transmission/magnification and a weighted
  mean. See the [Error Propagation guide](docs/ERROR_PROPAGATION.en.md).
- **Lorentzian Fit Calculator**: standalone single-peak Lorentzian fitting
  workbench.

### Connections and output states

Use the device window's **Connection** dialog, then **Connect**. Enter your own
port/resource; saved or factory defaults can refer to another lab's hardware.
The historical transport name `gpib` also covers VISA USB and LAN resources;
the PM100D and AFG3102 use VISA even when physically connected by USB.

Connection settings are stored in a local `settings.ini`, normally beside
`main.py`, and excluded from Git. For example, a serial port is stored under
the device kind and transport. Prefer the Connection dialog to hand-editing
this file. Back it up before resetting it. The generated standalone Stage app
has its own current-directory behavior; see [ui/settings.py](ui/settings.py).

Device selectors use [core/device_lease.py](core/device_lease.py) to prevent
cooperating application windows from controlling the same resource concurrently.
Disconnect it in the window that owns it before connecting elsewhere. External
vendor applications and scripts do not participate in this mechanism.

Treat **UNKNOWN** as an unconfirmed state. A successful software write or SCPI
readback is not an independent electrical or optical measurement. Use the
appropriate laboratory measurement when validating an output.

### AFG3102 arbitrary waveforms

For a hardware-free preview, open the AFG window, choose **Custom / Piecewise**,
and load [examples/afg_sine_segment.afg3102.json](examples/afg_sine_segment.afg3102.json).
Click **Build preview**. The example is a repeating list containing a sine
segment, not a hardware-triggered burst: it has a 1 ms total period, 1000 points,
1 kHz list repetition rate, a 10 kHz local sine segment, and a 0–1 V range.

For instrument use:

1. **Upload** writes the shape into a shared USER slot and verifies edit-memory
   readback. It does not enable output. Uploading over a slot in use first
   attempts to switch its occupying channels off and confirms that result.
2. **Use on CH** selects the target channel/slot. Custom/Piecewise additionally
   applies the list's frequency, Vpp, offset and selected load setting and
   checks parameter readback. Template/CSV/NPY shapes use the channel's existing
   frequency and voltage settings; they do not carry an absolute-voltage recipe.
3. **Turn output ON after a successful apply** is optional and initially
   unchecked. When checked, the successful Use operation also enables the
   selected output and confirms it. When unchecked, Custom/Piecewise leaves
   the output off; the template/import selection path preserves its existing
   output state. Read the resulting state indication.

USER1–USER4 belong to the whole instrument, not to individual channels. An older
AFG3102 may return `USER` for slot 1; the driver normalizes that reply to `USER1`.
The AFG's load setting must match the receiving load/termination for the intended
voltage scaling. Keep output state, waveform identity, amplitude and repetition
rate in the bench validation record.

For Custom/Piecewise, `T = sum(segment durations)`, `f = 1/T`, and the logical
sample interval is `T/Points`. Points counts samples in the complete repeating
list. Cycles counts local periods inside a periodic segment. Segment boundaries
are quantized onto the common grid, so requested and represented durations may
differ slightly. Low/High define a periodic segment's voltage range; its displayed
Start/End are derived boundary values. JSON v2 supports Hold, Ramp, Square,
Triangle and Sine; older v1 Hold/Ramp files remain readable.

The longer [waveform guide](docs/AFG3102_WAVEFORM_EDITOR.md) is currently in
Chinese and covers the same current behavior, including periodic segments and
the optional output-on-after-successful-apply checkbox.

### Scientific interpretation

- The thin-lens model uses distances/focal lengths in millimetres, angles in
  degrees at the public interface and radians internally, in air. It models
  ideal paraxial rays and apertures, without aberrations or diffraction. An
  object at the front focal plane produces collimated rays within each point's
  bundle; off-axis bundles can be tilted. Effective focal length is not a real
  objective's mechanical working distance. High-NA or immersion-objective beam
  sizing requires a model that represents those conditions.
- The surface tracer models 2D meridional spherical refraction and geometric
  image quality. It does not implement Fourier propagation or diffraction.
- Matrix eigenfunctions solve the displayed `-u'' + V(x)u = lambda*u` problem
  with Dirichlet boundaries. Supply the physical scaling yourself before
  interpreting the values as experimental energies.
- Lorentzian and Gaussian fits use a single peak plus constant background.
  Width means gamma (Lorentzian HWHM) or sigma (Gaussian standard deviation).
  FWHM is `2*gamma` or `2*sqrt(2*ln(2))*sigma`. Parameter errors are approximate
  local 1-sigma standard errors under the fitting assumptions. They are not
  instrument accuracy or a guarantee that the peak model is appropriate.
  Inspect residuals and sampling. See the [detailed fitting guide](docs/PLOTTER_PEAK_FITS.md)
  (Chinese) and [core/fitting.py](core/fitting.py).

## Configuration and results

An experiment file is JSON data selecting a registered implementation. It is
not an executable Python script or an arbitrary sequence of SCPI commands.

| Field | Meaning |
| --- | --- |
| `schema_version` | Experiment-file format version; currently 1 |
| `experiment_type` | Registry key: `wetlab_laser_power_vs_voltage` or `wetlab_laser_power_trim` |
| `title` | Run/window label |
| `mode` | `placeholder` or `hardware`, consistent with selected instruments |
| `instruments` | Logical roles and requested settings; bind/connect devices in the window |
| `parameters` | Type-specific sweep, settling and acquisition settings |
| `results.directory` | Output parent directory, or null for the default location |

For Wetlab Laser, **Read interval** controls pacing between reads, **Stability
window** counts rolling-window readings, and the relative and absolute
tolerances set the permitted fluctuation/drift. The standard-deviation limit is
`max(absolute_std_tolerance_w, relative_std_tolerance * abs(window_mean))`.
After stabilization, a fresh batch of **Readings per point** is collected.
Timeout limits waiting for stability; it does not make slow measurements
independent. Tolerances need to reflect the detector update rate and measured
noise, especially near zero power or laser threshold.

The default result parent is `~/Documents/experiments/`. Each run claims its own
timestamped subdirectory; collisions get a suffix. The run log shows its path.

| Output | Interpretation |
| --- | --- |
| `config.json` | Configuration used for the run, including form overrides and the actual connected instruments' resources/driver/model/identity (imported bindings remain requests) |
| `raw.csv` | Individual readings, including stability/acquisition phases and attempts |
| `summary.csv` | Per-point mean, sample SD, valid count, status and duration |
| `events.log` | Settings, operations, errors and cleanup outcomes |

Stop preserves already written records and attempts output zeroing. Pause in
this experiment also zeros AO; Resume reapplies the point and restarts its
settling/acquisition attempt. These are this experiment's policies, not universal
rules for future camera or stage experiments.

For an accepted point, select its `summary.csv` row with `status=ok` and
`valid_n > 0`, then match `(point_index, attempt)` to `raw.csv` rows with
`phase=acquisition`. Check that the count equals `valid_n`. Stability readings
and abandoned attempts are not formal samples. A summary row for a failed or
cancelled point does not establish a completed measurement. The voltage axis is
the command successfully dispatched to the DAQ, not an independent AI readback.

## Architecture and code map

```text
main.py -> ui/main_window.py -> lazily constructed tool/hub pages
  Device Interface -> devicegui.*_app in separate processes
    page -> DeviceSelector -> registry factory -> driver -> Transport -> instrument
  Experiment -> experiment window in the main GUI process
    configuration -> parameter validation -> background runner -> drivers -> CSV
```

| Location | Responsibility / when to look here |
| --- | --- |
| [main.py](main.py), [ui/main_window.py](ui/main_window.py) | Qt setup, navigation, lazy page construction |
| [devicegui/base.py](devicegui/base.py) | Device-app registry, categories, standalone window construction |
| [ui/pages/device_hub_page.py](ui/pages/device_hub_page.py) | Device subprocess launch/status |
| [core/devices.py](core/devices.py) | Model registry, factories and supported transports |
| [core/transport.py](core/transport.py) | Serial, raw TCP, VISA and local-resource transport |
| [ui/widgets/device_selector.py](ui/widgets/device_selector.py) | Connection settings, asynchronous connection lifecycle and leases |
| [ui/workers.py](ui/workers.py) | Background tasks and DeviceTaskSession generation/device guards |
| [core/device_lease.py](core/device_lease.py) | Resource ownership across cooperating processes |
| [core/experiments](core/experiments) | Configuration, type registration, validation, runner and result writing |
| [ui/experiments/laser_power_window.py](ui/experiments/laser_power_window.py) | Current experiment's form, controls, worker callbacks and plot |
| [core/afg_waveform.py](core/afg_waveform.py), [core/afg3102.py](core/afg3102.py) | Recipe math versus device SCPI protocol |
| [core/optics](core/optics), [core/fitting.py](core/fitting.py) | Scientific calculations independent of GUI widgets |
| [tests](tests), [tools](tools) | Regression evidence, scaffolding, generation and diagnostics |

Preserve these boundaries when modifying code:

- Core calculations and experiment runners do not manipulate Qt widgets.
- Instrument I/O and long calculations run in workers. Main-thread callbacks
  update controls; do not add a VISA query to a failure callback.
- A connected device and a captured task generation identify an operation.
  `DeviceTaskSession` checks before work and callbacks; it cannot interrupt
  already running hardware I/O. Cancellation, subsequent writes and rollback
  need explicit driver/page coordination. A stale task must not enable an output
  or undo a newer operation.
- Report confirmed ON/OFF or UNKNOWN. Do not infer OFF from an exception or use
  the requested action as a substitute for actual readback.
- Reuse the registry, selectors, logging and ownership mechanisms when adding
  hardware. A Placeholder must implement the same public interface as its driver
  without opening real resources.

## Make changes

### Add a calculation or a page

Put the calculation in `core/`, define units/domains/assumptions, and test it
against an analytical result or independent reference. Add the presentation in
`ui/pages/`. A top-level page is registered in `PAGES` in
`ui/main_window.py` as `(key, title, icon, "module:class_or_factory")`.
Keep expensive work off the GUI thread and ensure closed/replaced pages reject
late results. Existing optics tools use the separate-window pattern in
`ui/pages/optics_hub_page.py` and `ui/pages/ray_window.py`.

A small calculation you can run in the project environment:

```python
import numpy as np
from core.fitting import fit

x = np.linspace(-2.0, 2.0, 201)
y = 0.1 + 2.0 / (1.0 + (x / 0.3) ** 2)
result = fit(x, y, "lorentzian")
print(result.coefficients)  # background, height, center, gamma
print(result.fwhm)          # approximately 0.6 in the x unit
```

### Add a device: complete the five-file route

Start with a simulated example. Inspect the scaffold before writing files:

```text
python tools/new_device.py examplemeter --name "Example Meter" --class-name ExampleMeter --transports local --method value --dry-run
```

Run the same command without `--dry-run` to generate
`core/examplemeter.py`, `ui/pages/examplemeter_page.py`, and
`devicegui/examplemeter_app.py`. The real driver contains protocol TODOs; the
generated Placeholder is the first target for exercising the UI.

In `core/devices.py`, add factories and a model list after the existing registry
definition. This example uses lazy imports:

```python
def _make_examplemeter(transport, **options):
    from core.examplemeter import ExampleMeter
    return ExampleMeter(transport, **options)


def _make_placeholder_examplemeter(transport, **options):
    from core.examplemeter import PlaceholderExampleMeter
    return PlaceholderExampleMeter(transport, **options)


DEVICES["examplemeter"] = [
    DeviceSpec(key="examplemeter_default", name="Example Meter",
               transports=("local",), description="Example instrument.",
               factory=_make_examplemeter),
    DeviceSpec(key="placeholder", name="Placeholder device",
               transports=("local",), description="No hardware.",
               factory=_make_placeholder_examplemeter),
]
```

In `devicegui/base.py`, add this entry after `DEVICE_APPS` is defined:

```python
DEVICE_APPS["examplemeter"] = DeviceApp(
    key="examplemeter", title="Example Meter", icon="M",
    summary="Example instrument.", module="devicegui.examplemeter_app",
)
```

Inside `create_device_window()`, before its fallback, add:

```python
if kind == "examplemeter":
    from ui.pages.examplemeter_page import ExampleMeterPage
    return ExampleMeterPage()
```

Launch `python -m devicegui.examplemeter_app`, select Placeholder, connect,
read, disconnect/reconnect, and close. Check the same launch from the main GUI.
To place it in the Other instruments dropdown, also add `examplemeter` to the
`others` app's `members` tuple; otherwise it gets its own top-level card.

Then implement the real driver's documented handshake, commands, units,
timeouts and cleanup, with transaction locks where commands/replies must remain
paired. Test both successful and failed replies, cancellation/reconnection and
resource release. Use a fake transport before connecting the instrument. The
longer [device guide](docs/ADDING_A_DEVICE.en.md) walks through the same route
with the driver, page, entry point, registrations, tests and a checklist. A
Chinese version is at [docs/ADDING_A_DEVICE.md](docs/ADDING_A_DEVICE.md).

### Configure an experiment versus implement a new type

For a new voltage sweep with the same DAQ/power-meter workflow, edit the form
and save JSON. That does not require a new Python experiment type.

For a different sequence or set of instruments, the current extension route is:

1. Add type metadata, roles, defaults and a validator in a module under
   `core/experiments/`, using `ExperimentType`, `InstrumentRole` and `register`.
2. Import it in `core/experiments/__init__.py` so registration happens. The hub
   lists registered types and the configuration parser can resolve the key.
3. Implement a Qt-free runner. Use callbacks for progress, specify cancellation,
   pause and cleanup behavior, and define the result format.
4. Add the experiment's form/window under `ui/experiments/`, including device
   binding, mode checks, background execution and result display.
5. Update `ExperimentHubPage._open_window()` in
   `ui/pages/experiment_hub_page.py` to construct that type's window. The hub
   explicitly routes voltage sweeps and target-power trim to their respective
   windows; registration alone does not provide a generic execution window.
   Preserve its window-reference/lifecycle code.
6. Add an example configuration, a type-specific README and simulated runner
   and GUI tests. Check raw/summary correspondence, stop and cleanup failures.

The [target-power trim guide](experiments/wetlab_power_trim/README.en.md) describes
calibration-based initial output, rest/measurement/correction iterations, bounded
voltage steps, independent stability/target tolerances, and per-iteration CSV.
Completion attempts 0 V; it does not hold output after convergence.

The existing complete implementation spans
`core/experiments/wetlab_laser.py`, `core/experiments/laser_power_curve.py`,
`ui/experiments/laser_power_window.py`, and `tests/test_experiments.py`.
The [experiment guide](docs/ADDING_AN_EXPERIMENT.md) (English) covers the file
format, parameter validation, the results layout and how to add a new
experiment type. [experiments/README.md](experiments/README.md) is the Chinese
operational guide.

## Run tests

From the repository root, using its environment:

```text
python -X faulthandler -m unittest discover -s tests -v
```

On headless Linux:

```bash
QT_QPA_PLATFORM=offscreen QT_API=pyside6 python -X faulthandler -m unittest discover -s tests -v
```

Successful completion ends with `OK`. Investigate failures and unexpected skips;
the count changes as the project grows. The suite uses `unittest` and the project
dependencies, without an additional pytest dependency.

Choose focused regressions for the code being changed:

| Area | Example command |
| --- | --- |
| AFG readback compatibility and automatic output | `python -m unittest tests.test_afg_legacy_user_reply tests.test_afg_auto_output -v` |
| AFG waveform construction and editor state | `python -m unittest tests.test_afg_waveform tests.test_afg_editor_state -v` |
| Experiment configuration, acquisition and export | `python -m unittest tests.test_experiments -v` |
| Device occupancy and connection lifecycle | `python -m unittest tests.test_device_lease tests.test_connect_lifecycle -v` |
| Optical models | `python -m unittest tests.test_optics_analytic tests.test_optics_thin -v` |
| Peak fitting and Plotter selection | `python -m unittest tests.test_peak_fitting tests.test_plotter_selection -v` |
| Error Propagation calculator | `python -m unittest tests.test_error_propagation tests.test_calculators -v` |

Offline tests exercise logic, fake protocol replies, concurrency and GUI state.
They do not establish physical voltage, optical power, mechanical motion or
compatibility with every firmware version. Record a separate bench check for
changed hardware behavior: device/firmware, interpreter and packages, VISA or
vendor runtime, connection, load/wiring, intended values, measured values and
stop/disconnect outcomes.

`stage_standalone.py` is generated. If a change affects its bundled source,
regenerate it using `python tools/build_stage_standalone.py`; inspect the diff
and verify the standalone app. Do not maintain the generated file by hand.

## Troubleshooting

| Symptom | First checks |
| --- | --- |
| Launcher closes or no window appears | Run the explicit project interpreter with `main.py` from a terminal; retain the traceback. Check imports and interpreter selection. |
| Works in IDLE, fails in VS Code | Compare `sys.executable`, Python versions and package installation paths. Use the same environment before comparing results. |
| VISA resource lists but `*IDN?` times out | Confirm the selected resource, VISA backend, termination and timeout; close other programs using the device. Listing alone does not prove queries work. |
| NI board unavailable despite installing `nidaqmx` | Check the NI-DAQmx system driver and actual resource/channel names in NI tools. |
| Device is in use | Disconnect/close the owning application window. Lease files use OS locks; deleting a file is not the normal release procedure. |
| AFG reports unsupported `USER` | Verify the loaded driver includes the slot-1 reply normalization in `AFG3102.read_waveform()`, then fully restart the GUI. |
| Output is UNKNOWN | Preserve the error log and verify the actual device state before treating it as stopped. Determine whether the command, its confirmation or the connection failed. |
| Imported experiment still shows old values or mode | Re-import the file or reopen its window; a loaded form is not a live view of disk edits. Reconnect explicit matching device selections. |
| Sweep times out before collecting formal samples | Compare interval, window size, consecutive windows, timeout and absolute/relative tolerances with detector behavior. Use raw stability readings to diagnose noise/drift. |
| Qt platform or mixed-binding error | Use the provided entry point and PySide6 environment. On Linux, check graphical-session/platform libraries; use offscreen only for headless tests. |

When asking another maintainer to investigate, include the Git revision, command
used to launch, `sys.executable`, package versions, full traceback/log, sanitized
configuration, and the smallest repeatable sequence. For a data issue, retain
the original CSVs and explain which rows/attempts should contribute to the result.

## Maintain and hand over the project

Work on a branch. Before updating the lab installation, preserve local changes,
`settings.ini`, experiment configurations and results, and identify a known
working revision. Keep experimental results outside the source checkout where
practical; the repository's `.gitignore` does not exclude every possible data
export. Review the files before committing or packaging them.

Requirements use lower bounds rather than a complete locked environment.
Record the environment used for a successful run, for example with
`python -m pip freeze > environment-record.txt`. Treat that file as an
environment record, not a cross-platform vendor-driver installer. Rebuild and
verify an environment before relying on an upgraded dependency stack.

When a change alters a button, configuration field, output format, model or
extension point, update the corresponding instructions/examples in the same
change. Distinguish implemented features, placeholders, offline coverage and
actual bench evidence. Every validation script or example needed by a new
maintainer should be included in the repository.

A handover is ready when a reader unfamiliar with the project can, using the
repository alone:

1. Install it in a clean environment and launch it.
2. Complete the simulated example and interpret its result files.
3. Add a simulated device through the five-file route.
4. Identify all the integration points for a new experiment type.
5. Reproduce a fault, locate the responsible layer, make a change and run the
   relevant regressions, without needing undocumented project history.

The remaining longer Chinese guides are useful references, but portions need
updating. Their language and the specific known mismatches are marked above.
This English README is an entry point for handover, not a claim that every
module already has a complete English reference manual.

## License, AI assistance and third-party sources

This repository does not yet include a `LICENSE` file, and the copyright holder,
author details and final license have not been confirmed. MIT was suggested for
broad reuse but has not been adopted; until the actual rights holder and any
lab/upstream permissions are established, no additional license is granted, and
AI tools are not named as copyright holders. See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for identifiable sources and
remaining limits.

This project was developed with substantial assistance from AI coding tools.
The maintainer directed the requirements, architectural choices, integration,
and experimental validation. Lab-derived and third-party components retain
their applicable copyright and license terms.
