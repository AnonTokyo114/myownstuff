"""Offline calibration/feedback contracts; no NI or VISA imports or hardware."""
from __future__ import annotations

import csv
import math
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import core.experiments as ex
from core.experiments.laser_calibration import (
    BRANCHES, MIN_TARGET_W, predicted_power, setting_for_power, slope_at,
)
from core.experiments.laser_power_trim import (
    LaserPowerTrimRunner, PowerTrimPlan, PowerTrimWriter, plan_from,
)
from core.nidaq import PlaceholderDaq, StopResult
from core.pm100d import PlaceholderPowerMeter, PowerReading
from core.transport import LocalTransport


def fast_plan(**changes):
    values = dict(rest_period_s=0, rest_after_trim_s=0, readings_per_pass=5,
                  read_interval_s=0, gain=1, max_iterations=10,
                  max_voltage_step_v=.03, relative_power_tolerance=1e-6,
                  absolute_power_tolerance_w=1e-7)
    values.update(changes)
    return PowerTrimPlan(**values)


class TrackedDaq(PlaceholderDaq):
    def __init__(self):
        super().__init__(LocalTransport("Dev1"))
        self.writes = []
        self.written = threading.Event()
        self.connect()

    def write_voltage(self, v):
        result = super().write_voltage(v)
        self.writes.append(result)
        self.written.set()
        return result


class CalibrationTests(unittest.TestCase):
    def test_inverse_finds_lower_solution_missed_by_old_grid(self):
        fit = setting_for_power(.410)
        self.assertAlmostEqual(fit.voltage_v, 1.499952640372399, places=12)
        self.assertAlmostEqual(predicted_power(fit.voltage_v), .410, places=12)
        self.assertLess(fit.branch_high_v, 1.5)

    def test_positive_branches_round_trip_without_cross_jump_interpolation(self):
        for low, high in BRANCHES:
            for index in range(1, 100):
                v = low + (high-low)*index/100
                power = predicted_power(v)
                if power < MIN_TARGET_W:
                    continue
                fit = setting_for_power(power)
                self.assertLessEqual(fit.voltage_v, v + 1e-11)
                self.assertAlmostEqual(predicted_power(fit.voltage_v), power, places=10)
                self.assertGreater(slope_at(fit.voltage_v), 0)
                self.assertLess(fit.branch_high_v, high + 1e-12)

    def test_discontinuous_gap_and_plateau_rejected(self):
        for target in (7.555, 7.556, 7.557, 10):
            with self.subTest(target=target), self.assertRaises(ValueError):
                setting_for_power(target)

    def test_nonfinite_boolean_and_below_floor_rejected(self):
        for target in (math.nan, math.inf, -1, True, .002):
            with self.subTest(target=target), self.assertRaises(ValueError):
                setting_for_power(target)

    def test_continuous_positive_segments_share_a_branch(self):
        for target in (1., 1.1, 1.5):
            fit = setting_for_power(target)
            self.assertEqual(fit.branch_low_v, 1.5)
            self.assertAlmostEqual(fit.branch_high_v, 2.3)


class PlanTests(unittest.TestCase):
    def test_new_experiment_registered_and_defaults_valid(self):
        experiment = ex.get_type("wetlab_laser_power_trim")
        experiment.validate_parameters(experiment.default_parameters)
        self.assertTrue(experiment.supports_capability("pause_resume"))

    def test_validation_before_any_device_io(self):
        for change in ({"targets_w": []}, {"targets_w": [7.556]},
                       {"readings_per_pass": True}, {"max_iterations": 0},
                       {"readings_per_pass": 2.5}, {"read_interval_s": -1},
                       {"gain": 0}, {"gain": 2}, {"timeout_s": math.inf},
                       {"relative_power_tolerance": math.nan},
                       {"max_voltage_v": 6}, {"max_voltage_trim_v": 0},
                       {"min_voltage_v": 2.1}, {"unknown": 1},
                       {"calibration_id": "different-fit"}, {"targets_w": [10**400]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                plan_from(change)


class RunnerTests(unittest.TestCase):
    def make(self, *, bias=0., plan=None, daq=None, meter=None, **callbacks):
        daq = daq or TrackedDaq()
        meter = meter or PlaceholderPowerMeter(
            curve=lambda v: predicted_power(v)+bias, noise_w=0)
        statuses = []
        runner = LaserPowerTrimRunner(daq=daq, meter=meter, writer=None,
                                      plan=plan or fast_plan(),
                                      on_status=statuses.append, **callbacks)
        return runner, daq, meter, statuses

    def test_low_power_raises_voltage_then_converges(self):
        runner, daq, meter, _ = self.make(bias=-.02)
        result = runner.run()[0]
        self.assertEqual(result.status, "ok")
        self.assertGreater(result.iteration, 1)
        self.assertGreater(daq.writes[-1], daq.writes[0])
        self.assertAlmostEqual(result.mean_power_w, 1., places=6)
        self.assertTrue(runner.exit_zero_ok)
        self.assertEqual(daq.last_applied, 0.)
        self.assertLessEqual(max(daq.writes)-min(daq.writes), .05+1e-12)
        self.assertTrue(all(abs(b-a) <= .03+1e-12 for a,b in zip(daq.writes,daq.writes[1:])))

    def test_high_power_lowers_voltage_then_converges(self):
        runner, daq, _, _ = self.make(bias=.02)
        result = runner.run()[0]
        self.assertEqual(result.status, "ok")
        self.assertLess(daq.writes[-1], daq.writes[0])
        self.assertAlmostEqual(result.mean_power_w, 1., places=6)

    def test_noisy_readings_cannot_relax_target_tolerance(self):
        class Noisy(PlaceholderPowerMeter):
            def __init__(self):
                super().__init__()
                self.n = 0
            def measure(self):
                self.n += 1
                return PowerReading(.5 if self.n % 2 else 1.1)
        runner, daq, _, _ = self.make(meter=Noisy(), plan=fast_plan(readings_per_pass=20))
        result = runner.run()[0]
        self.assertEqual(result.status, "unstable")
        self.assertEqual(len(daq.writes), 1)
        self.assertAlmostEqual(result.mean_power_w, .8)

    def test_drift_can_reject_a_batch_independently_of_sd(self):
        class Drifting(PlaceholderPowerMeter):
            def __init__(self):
                super().__init__(); self.n = 0
            def measure(self):
                self.n += 1
                return PowerReading(.9 + self.n * .02)
        # Keep observable spacing between readings: on a coarse monotonic
        # clock, zero-interval synthetics have duration 0, so drift is 0.
        runner, _, _, _ = self.make(meter=Drifting(),
            plan=fast_plan(relative_std_tolerance=1, relative_drift_tolerance=.001,
                           read_interval_s=.01))
        result = runner.run()[0]
        self.assertEqual(result.status, "unstable")
        self.assertIn("drift", result.message)

    def test_branch_limit_never_enters_a_falling_segment(self):
        runner, daq, _, _ = self.make(bias=-.2, plan=fast_plan(targets_w=[1.64]))
        result = runner.run()[0]
        self.assertEqual(result.status, "limit")
        self.assertTrue(all(1.5 <= v < 2.3 for v in daq.writes))

    def test_window_limit_and_max_iterations_report_failure(self):
        for plan, expected in ((fast_plan(max_voltage_trim_v=.001), "limit"),
                               (fast_plan(max_iterations=1), "max_iterations")):
            runner, daq, _, _ = self.make(bias=-.1, plan=plan)
            self.assertEqual(runner.run()[0].status, expected)
            self.assertEqual(daq.last_applied, 0)

    def test_invalid_readings_never_become_zero_power_samples(self):
        meter = PlaceholderPowerMeter()
        meter.overload = True
        runner, daq, _, _ = self.make(meter=meter)
        result = runner.run()[0]
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.valid_n, 0)
        self.assertTrue(math.isnan(result.mean_power_w))
        self.assertEqual(len(daq.writes), 1)

    def test_stop_before_start_has_no_nonzero_write(self):
        runner, daq, _, _ = self.make()
        runner.cancel.set()
        self.assertEqual(runner.run(), [])
        self.assertEqual(daq.writes, [])
        self.assertTrue(runner.exit_zero_ok)

    def test_rest_is_interruptible_and_stop_prevents_more_writes(self):
        runner, daq, _, _ = self.make(plan=fast_plan(rest_period_s=30))
        thread = threading.Thread(target=runner.run)
        thread.start()
        self.assertTrue(daq.written.wait(2))
        runner.cancel.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(runner.results[0].status, "cancelled")
        self.assertEqual(len(daq.writes), 1)
        self.assertEqual(daq.last_applied, 0)

    def test_stop_during_query_does_not_accept_its_returned_sample(self):
        entered, release = threading.Event(), threading.Event()
        class Blocking(PlaceholderPowerMeter):
            def measure(self):
                entered.set()
                if not release.wait(2): raise RuntimeError("test query not released")
                return PowerReading(1.)
        runner, daq, _, _ = self.make(meter=Blocking())
        thread = threading.Thread(target=runner.run)
        thread.start()
        self.assertTrue(entered.wait(2))
        runner.cancel.set(); release.set(); thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(runner.results[0].status, "cancelled")
        self.assertEqual(runner.results[0].valid_n, 0)
        self.assertEqual(len(daq.writes), 1)

    def test_timeout_includes_the_rest_period(self):
        runner, daq, _, _ = self.make(plan=fast_plan(rest_period_s=30, timeout_s=.02))
        self.assertEqual(runner.run()[0].status, "timeout")
        self.assertEqual(daq.last_applied, 0)

    def test_zero_failure_reports_unknown_not_zeroed(self):
        class FailsToStop(TrackedDaq):
            def stop(self):
                return StopResult(zeroed=False, released=False, error="simulated failure")
        runner, daq, _, statuses = self.make(daq=FailsToStop())
        runner.run()
        self.assertFalse(runner.exit_zero_ok)
        self.assertTrue(any("UNKNOWN" in s for s in statuses))
        self.assertNotIn("Output zeroed", statuses)

    def test_pause_zeros_and_resume_restarts_target_from_fit(self):
        paused = threading.Event()
        runner, daq, meter, _ = self.make()
        count = [0]
        def on_reading(*args):
            count[0] += 1
            if count[0] == 2: runner.pause.set()
        runner.on_reading = on_reading
        runner.on_status = lambda s: paused.set() if s.startswith("Paused:") else None
        thread = threading.Thread(target=runner.run)
        thread.start()
        self.assertTrue(paused.wait(2))
        self.assertEqual(daq.last_applied, 0)
        runner.pause.clear(); thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(runner.results[0].status, "ok")
        self.assertEqual(runner.results[0].restarts, 1)
        self.assertEqual(daq.writes[0], daq.writes[1])

    def test_unconfirmed_zero_on_pause_cancels_instead_of_resuming(self):
        class FailsToStop(TrackedDaq):
            def stop(self):
                return StopResult(zeroed=False, released=False, error="zero failed")
        runner, daq, _, statuses = self.make(daq=FailsToStop())
        runner.on_reading = lambda *args: runner.pause.set()
        result = runner.run()[0]
        self.assertEqual(result.status, "skipped")
        self.assertTrue(runner.cancel.is_set())
        self.assertEqual(len(daq.writes), 1)
        self.assertFalse(runner.exit_zero_ok)
        self.assertTrue(math.isnan(result.voltage_v))

    def test_cancelled_partial_batch_is_saved_but_not_a_completed_mean(self):
        with tempfile.TemporaryDirectory() as tmp:
            writer = PowerTrimWriter.open(tmp, {})
            runner, daq, _, _ = self.make()
            runner.writer = writer
            runner.on_reading = lambda *args: runner.cancel.set()
            result = runner.run()[0]
            paths = writer.paths
            writer.close()
            with paths.raw.open() as handle:
                raw = list(csv.DictReader(handle))
            with paths.summary.open() as handle:
                summary = list(csv.DictReader(handle))
            self.assertEqual(len(raw), 1)
            self.assertEqual(summary[0]["status"], "cancelled")
            self.assertEqual(int(summary[0]["valid_n"]), 0)
            self.assertTrue(math.isnan(float(summary[0]["mean_power_w"])))
            self.assertTrue(runner.exit_zero_ok)

    def test_write_failure_does_not_start_meter_acquisition(self):
        class Fails(TrackedDaq):
            def write_voltage(self, v): raise RuntimeError("write failed")
        reads = []
        meter = PlaceholderPowerMeter(curve=lambda v: reads.append(v) or 1, noise_w=0)
        runner, daq, _, _ = self.make(daq=Fails(), meter=meter)
        self.assertEqual(runner.run()[0].status, "failed")
        self.assertFalse(reads)
        self.assertTrue(runner.exit_zero_ok)

    def test_csv_retains_every_iteration_and_matches_raw_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            writer = PowerTrimWriter.open(tmp, {"mode":"placeholder"})
            runner, daq, _, _ = self.make(bias=-.02)
            runner.writer = writer
            result = runner.run()[0]
            paths = writer.paths
            writer.close()
            with paths.raw.open() as handle:
                raw = list(csv.DictReader(handle))
            with paths.summary.open() as handle:
                summary = list(csv.DictReader(handle))
            self.assertGreater(len(summary), 1)
            self.assertEqual(len(summary), result.iteration)
            self.assertEqual(summary[-1]["status"], "ok")
            for row in summary:
                batch = [r for r in raw if all(r[k] == row[k] for k in ("point_index","attempt","iteration"))]
                self.assertEqual(len(batch), int(row["valid_n"]))
                self.assertAlmostEqual(sum(float(r['power_w']) for r in batch)/len(batch), float(row['mean_power_w']), places=10)
                self.assertEqual(float(row["target_power_w"]), 1.)

    def test_multiple_targets_have_distinct_result_rows(self):
        runner, daq, _, _ = self.make(plan=fast_plan(targets_w=[1., 2.]))
        results = runner.run()
        self.assertEqual([r.target_power_w for r in results], [1.,2.])
        self.assertEqual([r.status for r in results], ["ok","ok"])
        self.assertEqual(daq.last_applied, 0)


if __name__ == '__main__': unittest.main()
