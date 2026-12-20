# Wetlab Laser — Target Power Trim

This experiment sets an initial DAQ voltage from the supplied P(V) calibration,
rests, measures PM100D power, and makes bounded voltage corrections. It performs
up to a fixed number of iterations; it is not a continuous power lock.
**Completion, Stop and Pause attempt 0 V. The optimized voltage is recorded,
not held on after completion.**

[中文说明](README.md)

## Run it

Open **Experiment → Wetlab Laser — Target Power Trim**, or import a configuration
from this folder. Loading a file does not connect instruments or output voltage.

Start with [quickstart_placeholder.experiment.json](quickstart_placeholder.experiment.json):
leave Mode as placeholder, connect both Placeholder selectors and press Start.
This simulation uses the supplied fit as the meter model; it does not validate
laser behavior. For hardware, explicitly select hardware Mode, connect the real
DAQ and PM100D, and set the AO channel and actual meter wavelength.

Enter one or more target powers in **W**, separated by commas. The common form
contains initial/correction rest times, readings per iteration, read interval and
target tolerances. Open Advanced settings for stability thresholds, gain, voltage
bounds, correction limits and timeout. Save config as exports a reusable file.

The [standard template](minimal.experiment.json) rests 30 s initially and 15 s
after corrections, takes 20 fresh readings per iteration with a 1 s wait between
queries, allows 5 iterations and times out after 300 s per target attempt.
Instrument query time is additional to the configured read interval. These
starting defaults do not establish that a particular laser/sensor has settled.
Relative tolerances are fractions: **0.01 means 1%**, not 0.01%.

## Feedback rule

Each batch must pass two independent stability tests:

```
SD <= max(absolute_std_tolerance_w, relative_std_tolerance * abs(mean))
abs(fitted_linear_slope) * batch_duration
   <= max(absolute_drift_tolerance_w, relative_drift_tolerance * abs(mean))
```

SD is the sample standard deviation. Only a stable batch can meet the target:

```
abs(mean - target) <= max(absolute_power_tolerance_w,
                         relative_power_tolerance * target)
```

The default target tolerance is max(1 mW, 1% of target). Choose the absolute
floor deliberately for low-power work. Noise never enlarges the target-error
allowance. Unstable batches stop the run rather than trigger a correction.

For a stable batch outside the target tolerance:

```
delta_v = gain * (target - mean) / positive_calibration_slope
```

Limit delta to ±max_voltage_step_v, then restrict the next voltage to the
intersection of the selected increasing branch, user voltage bounds and
`V_fit ± max_voltage_trim_v`. Defaults are gain=0.5, at most 0.01 V per correction
and at most 0.05 V from the initial fit. Reaching a limit is reported as a limit,
not success. No negative-slope bridge is crossed.

## Calibration and scope

`core/experiments/laser_calibration.py` stores the user's coefficients unchanged.
The inverse solves each increasing segment analytically and chooses the lowest
valid voltage. It does not interpolate across discontinuities. The conservative
settable floor is approximately 0.00328675 W. Targets without an adjustable
increasing-branch solution, including the 7.556 W model gap and 7.557 W plateau,
are rejected before output. The plateau has no positive slope for trimming.

The configuration pins `calibration_id=wetlab-user-piecewise-v1`; the run snapshot
also records all coefficients and units. Unknown calibration IDs are rejected.
When coefficients change, update the ID so old files do not silently run with a
different calibration.

AO voltage means a successfully written command, not an independently measured
terminal voltage. PM100D power is measured at the sensor, not automatically at
the laser aperture. Wavelength, attenuation and beam sampling must match the
calibration's interpretation. Sensor-specific S415C limits from the legacy
script are not assumed for every PM100D sensor. Software voltage bounds are not
an independent hardware power limit.

## Cancellation, pause and results

Stop interrupts rests and waits between readings. An in-flight device query must
return or time out before the worker can zero AO. Pause attempts zero; Resume
restarts the current target from its fit, with a new rest and fresh readings.
Unconfirmed zero on Pause cancels the run. Timeout includes rest, sampling and
queries, and resets on a restarted target attempt. A failed target stops later
targets. Shutdown failures report UNKNOWN rather than claiming OFF.

Each run creates config.json, raw.csv, summary.csv and events.log. Unlike the
voltage-sweep experiment, **summary.csv has one row per iteration/interruption**.
It includes target, attempt, iteration, fit voltage, confirmed command voltage,
mean, SD, signed error `mean-target`, valid N, status, duration and reason.

Match raw and summary using `(point_index, attempt, iteration)`. `adjusting`
means a completed batch required another correction; `ok` means stable and within
target tolerance. `unstable`, `limit` and `max_iterations` preserve completed
batch statistics but do not imply success. Cancelled/paused/timed-out/failed
partial batches remain in raw.csv; interruption rows have valid_n=0 and NaN
statistics and must not be used as completed averages.

The full parameter list and defaults are in the standard template. The key is
`wetlab_laser_power_trim`; its parameters are a flat object. Unknown fields,
nonfinite values, invalid counts and invalid limits are rejected. Missing fields
use defaults. Mode/device mismatch is checked before starting.

## Maintain and verify

The Qt-free plan, registration, writer and runner are in
`core/experiments/laser_power_trim.py`. The window is
`ui/experiments/laser_power_trim_window.py`; it reuses device preparation,
background execution, saving and shutdown from the existing experiment window.
The hub explicitly dispatches each supported experiment type to its window.

Run `python -m unittest discover -s tests -p "test_laser_power_trim*.py" -v`.
Tests cover calibration inversion, both correction directions, noise/drift,
limits, pause/stop, shutdown failure, CSV correspondence, GUI routing and the
original voltage-sweep window. Actual hardware response still requires lab
verification.
