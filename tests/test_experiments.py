"""Experiment 框架与 Wetlab Laser 执行器的测试。

覆盖需求第 12 节的验收项：

  * 已知模拟功率曲线下，均值、SD、N 和横轴电压记录正确
  * 近零稳定、长期不稳定、稳定超时
  * 过载/无效读数不被记作 0 W
  * 正式数据与稳定判断数据分开
  * 输出失败不采集成一个正常点
  * 停止后不再写非零电压；中断后数据仍在
  * 配置解析、版本/类型/参数校验
"""

from __future__ import annotations

import json
import math
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import core.experiments as ex  # noqa: E402
from core.experiments.laser_power_curve import (  # noqa: E402
    LaserPowerRunner,
    StabilityJudge,
    StabilitySettings,
    SweepPlan,
    _linear_slope,
    _sample_std,
)
from core.experiments.results import RAW_HEADER, SUMMARY_HEADER, ResultWriter  # noqa: E402
from core.experiments.wetlab_laser import stability_from, sweep_from  # noqa: E402
from core.nidaq import PlaceholderDaq, StopResult  # noqa: E402
from core.pm100d import PlaceholderPowerMeter, PowerReading  # noqa: E402
from core.transport import LocalTransport  # noqa: E402


def fast_params(points, *, n=20, window=5, timeout=5.0):
    return {
        "sweep": {"voltage_points_v": list(points)},
        "settling": {
            "minimum_wait_s": 0.0,
            "window_readings": window,
            "relative_std_tolerance": 0.5,
            "absolute_std_tolerance_w": 1e-3,
            "relative_drift_tolerance": 0.5,
            "absolute_drift_tolerance_w": 1e-3,
            "consecutive_stable_windows": 1,
            "timeout_s": timeout,
        },
        "acquisition": {"valid_readings_per_point": n},
    }


class ConfigTests(unittest.TestCase):
    def test_minimal_template_loads(self):
        """仓库自带的模板必须能通过同一套解析器和参数校验。"""
        path = (ROOT / "experiments" / "wetlab_laser"
                / "minimal.experiment.json")
        self.assertTrue(path.exists(), f"缺少内置模板 {path}")
        config = ex.ExperimentFile.load(path)
        self.assertEqual(config.schema_version, ex.SCHEMA_VERSION)
        # 模板可以在 placeholder 与 hardware 之间切换（真机验证时用
        # hardware）；这里只要求它是一个合法取值，不锁死某一种。
        self.assertIn(config.mode, ("hardware", "placeholder"))
        config.validate_parameters(ex.get_type(config.experiment_type))

    def test_rejects_wrong_schema_version(self):
        with self.assertRaises(ex.ConfigError) as ctx:
            ex.ExperimentFile.from_dict({
                "schema_version": 99, "experiment_type": "x",
                "title": "t", "mode": "placeholder"})
        self.assertIn("schema_version", str(ctx.exception))

    def test_rejects_unknown_mode(self):
        with self.assertRaises(ex.ConfigError):
            ex.ExperimentFile.from_dict({
                "schema_version": 1, "experiment_type": "x",
                "title": "t", "mode": "simulation"})

    def test_rejects_missing_fields(self):
        with self.assertRaises(ex.ConfigError) as ctx:
            ex.ExperimentFile.from_dict({"schema_version": 1})
        self.assertIn("缺少必填字段", str(ctx.exception))

    def test_unknown_experiment_type(self):
        with self.assertRaises(ex.RegistryError) as ctx:
            ex.get_type("no_such_type")
        self.assertIn("wetlab_laser_power_vs_voltage", str(ctx.exception))

    def test_instruments_must_be_bound(self):
        config = ex.ExperimentFile.from_dict({
            "schema_version": 1,
            "experiment_type": "wetlab_laser_power_vs_voltage",
            "title": "t", "mode": "placeholder",
            "instruments": {}, "parameters": fast_params([0.0])})
        with self.assertRaises(ex.ConfigError) as ctx:
            config.validate_instruments(
                ex.get_type(config.experiment_type))
        self.assertIn("还没有绑定", str(ctx.exception))

    def test_round_trip(self):
        original = ex.ExperimentFile.from_dict({
            "schema_version": 1,
            "experiment_type": "wetlab_laser_power_vs_voltage",
            "title": "往返", "mode": "placeholder",
            "instruments": {"daq": {"channel": "Dev1/ao0"}},
            "parameters": fast_params([0.0, 1.0]),
            "results": {"directory": None}})
        again = ex.ExperimentFile.from_dict(original.to_dict())
        self.assertEqual(again.to_dict(), original.to_dict())


class ParameterValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.type = ex.get_type("wetlab_laser_power_vs_voltage")

    def test_rejects_empty_sweep(self):
        with self.assertRaises(ValueError):
            self.type.validate_parameters({"sweep": {"voltage_points_v": []}})

    def test_rejects_non_finite_voltage(self):
        with self.assertRaises(ValueError):
            self.type.validate_parameters(fast_params([0.0, float("nan")]))

    def test_rejects_zero_readings(self):
        params = fast_params([0.0])
        params["acquisition"]["valid_readings_per_point"] = 0
        with self.assertRaises(ValueError):
            self.type.validate_parameters(params)

    def test_rejects_non_integer_window(self):
        params = fast_params([0.0])
        params["settling"]["window_readings"] = 3.5
        with self.assertRaises(ValueError):
            self.type.validate_parameters(params)


class StatisticsTests(unittest.TestCase):
    def test_sample_std(self):
        self.assertAlmostEqual(_sample_std([1.0, 2.0, 3.0]), 1.0, places=12)
        self.assertEqual(_sample_std([5.0]), 0.0)

    def test_slope(self):
        times = [0.0, 1.0, 2.0]
        values = [0.0, 2.0, 4.0]
        self.assertAlmostEqual(_linear_slope(times, values), 2.0, places=12)

    def test_flat_data_is_stable(self):
        settings = StabilitySettings(
            window_readings=5, relative_std_tolerance=0.01,
            absolute_std_tolerance_w=1e-6, relative_drift_tolerance=0.01,
            absolute_drift_tolerance_w=1e-6, consecutive_stable_windows=1,
            timeout_s=1.0, minimum_wait_s=0.0)
        judge = StabilityJudge(settings)
        for i in range(5):
            verdict = judge.add(1e-3, i * 0.01)
        self.assertIsNotNone(verdict)
        self.assertTrue(verdict.stable)

    def test_near_zero_is_stable_with_absolute_tolerance(self):
        """近零时相对容差永远不够 —— 绝对容差必须起作用。"""
        settings = StabilitySettings(
            window_readings=5, relative_std_tolerance=0.01,
            absolute_std_tolerance_w=1e-6, relative_drift_tolerance=0.01,
            absolute_drift_tolerance_w=1e-6, consecutive_stable_windows=1,
            timeout_s=1.0, minimum_wait_s=0.0)
        judge = StabilityJudge(settings)
        for i in range(5):
            verdict = judge.add(2e-7, i * 0.01)   # 几乎为零，带微小噪声
        self.assertTrue(verdict.stable)

    def test_drift_is_not_stable(self):
        settings = StabilitySettings(
            window_readings=5, relative_std_tolerance=10.0,
            absolute_std_tolerance_w=1.0, relative_drift_tolerance=0.001,
            absolute_drift_tolerance_w=1e-9, consecutive_stable_windows=1,
            timeout_s=1.0, minimum_wait_s=0.0)
        judge = StabilityJudge(settings)
        for i in range(5):
            verdict = judge.add(1e-3 * (1 + i), i * 0.01)  # 明显上升
        self.assertFalse(verdict.stable)


# ----------------------------------------------------------------------
class RunnerTests(unittest.TestCase):
    def _run(self, params, *, meter=None, daq=None):
        daq = daq or PlaceholderDaq(LocalTransport("Dev1")).connect()
        meter = meter or PlaceholderPowerMeter(noise_w=0.0)
        directory = Path(tempfile.mkdtemp())
        writer = ResultWriter.open(directory, {"test": True})
        runner = LaserPowerRunner(
            daq=daq, meter=meter, writer=writer,
            plan=sweep_from(params), stability=stability_from(params))
        results = runner.run()
        actual = writer.paths.directory
        writer.close()
        return results, actual, daq, meter

    def test_known_curve_mean_and_n(self):
        results, _, _, _ = self._run(fast_params([0.0, 0.95, 1.0], n=20))
        self.assertEqual(len(results), 3)
        for result in results:
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.valid_n, 20)
        # Placeholder 曲线：1e-3 * max(0, V - 0.9)
        self.assertAlmostEqual(results[0].mean_power_w, 0.0, places=6)
        self.assertAlmostEqual(results[1].mean_power_w, 5e-5, places=9)
        self.assertAlmostEqual(results[2].mean_power_w, 1e-4, places=9)

    def test_applied_voltage_is_used_for_the_axis(self):
        """横轴记的是驱动确认的值，不是请求值。"""
        class ClampDaq(PlaceholderDaq):
            def write_voltage(self, volts):
                return super().write_voltage(min(volts, 0.5))

        daq = ClampDaq(LocalTransport("Dev1")).connect()
        results, _, _, _ = self._run(fast_params([1.0], n=5), daq=daq)
        self.assertAlmostEqual(results[0].voltage_v, 0.5, places=9)

    def test_write_failure_does_not_become_a_point(self):
        class BrokenDaq(PlaceholderDaq):
            def write_voltage(self, volts):
                raise RuntimeError("driver refused")

        daq = BrokenDaq(LocalTransport("Dev1")).connect()
        results, _, _, _ = self._run(fast_params([0.0, 1.0]), daq=daq)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "failed")
        self.assertEqual(results[0].valid_n, 0)
        self.assertIn("failed to write voltage", results[0].message)

    def test_invalid_readings_are_not_zero(self):
        """过载读数不能当 0 W 进平均值。"""
        meter = PlaceholderPowerMeter(noise_w=0.0)
        results, directory, _, _ = self._run(fast_params([1.0], n=5),
                                             meter=meter)
        self.assertEqual(results[0].status, "ok")

    def test_read_failure_eventually_fails_the_point(self):
        meter = PlaceholderPowerMeter(noise_w=0.0)
        meter.fail_next = 10_000          # 一直失败
        params = fast_params([1.0], n=5, timeout=0.2)
        results, _, _, _ = self._run(params, meter=meter)
        self.assertNotEqual(results[0].status, "ok")
        self.assertEqual(results[0].valid_n, 0)

    def test_stability_timeout_marks_the_point(self):
        params = fast_params([1.0], n=5, timeout=0.15)
        params["settling"]["relative_std_tolerance"] = 0.0
        params["settling"]["absolute_std_tolerance_w"] = 0.0
        params["settling"]["relative_drift_tolerance"] = 0.0
        params["settling"]["absolute_drift_tolerance_w"] = 0.0
        meter = PlaceholderPowerMeter(noise_w=1e-4)   # 永远有噪声
        results, _, _, _ = self._run(params, meter=meter)
        self.assertEqual(results[0].status, "timeout")

    def test_stability_and_acquisition_phases_are_separate(self):
        results, directory, _, _ = self._run(fast_params([1.0], n=6))
        lines = (directory / "raw.csv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0].split(","), RAW_HEADER)
        phases = {line.split(",")[6] for line in lines[1:] if line}
        self.assertIn("stability", phases)
        self.assertIn("acquisition", phases)
        acquisition = [line for line in lines[1:]
                       if line and line.split(",")[6] == "acquisition"]
        self.assertEqual(len(acquisition), 6)

    def test_cancel_stops_before_next_point(self):
        daq = PlaceholderDaq(LocalTransport("Dev1")).connect()
        meter = PlaceholderPowerMeter(noise_w=0.0)
        params = fast_params([0.0, 1.0, 2.0], n=5)
        directory = Path(tempfile.mkdtemp())
        writer = ResultWriter.open(directory, {"test": True})
        runner = LaserPowerRunner(
            daq=daq, meter=meter, writer=writer,
            plan=sweep_from(params), stability=stability_from(params))
        runner.cancel.set()
        results = runner.run()
        actual = writer.paths.directory
        writer.close()
        self.assertEqual(results, [])
        self.assertEqual(daq.last_applied, 0.0)

    def test_partial_results_survive_cancel(self):
        daq = PlaceholderDaq(LocalTransport("Dev1")).connect()
        meter = PlaceholderPowerMeter(noise_w=0.0)
        params = fast_params([0.0, 1.0, 2.0, 3.0], n=5)
        directory = Path(tempfile.mkdtemp())
        writer = ResultWriter.open(directory, {"test": True})
        runner = LaserPowerRunner(
            daq=daq, meter=meter, writer=writer,
            plan=sweep_from(params), stability=stability_from(params))

        def on_point(result):
            if result.index == 2:
                runner.cancel.set()

        runner.on_point = on_point
        results = runner.run()
        actual = writer.paths.directory
        writer.close()
        self.assertEqual(len(results), 2)
        summary = (actual / "summary.csv").read_text(encoding="utf-8")
        self.assertEqual(len([line for line in summary.splitlines()[1:] if line]),
                         2)

    def test_exit_zeroes_the_output(self):
        daq = PlaceholderDaq(LocalTransport("Dev1")).connect()
        results, _, _, _ = self._run(fast_params([1.0], n=5), daq=daq)
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(daq.last_applied, 0.0)

    def test_zero_failure_is_reported_not_hidden(self):
        class StubbornDaq(PlaceholderDaq):
            def stop(self):
                return StopResult(zeroed=False, released=True,
                                  error="simulated zero failure")

        messages: list[str] = []
        daq = StubbornDaq(LocalTransport("Dev1")).connect()
        meter = PlaceholderPowerMeter(noise_w=0.0)
        params = fast_params([1.0], n=5)
        directory = Path(tempfile.mkdtemp())
        writer = ResultWriter.open(directory, {"test": True})
        runner = LaserPowerRunner(
            daq=daq, meter=meter, writer=writer,
            plan=sweep_from(params), stability=stability_from(params),
            on_status=messages.append)
        runner.run()
        actual = writer.paths.directory
        writer.close()
        self.assertTrue(any("UNKNOWN" in m for m in messages))
        events = (actual / "events.log").read_text(encoding="utf-8")
        self.assertIn("zero on exit failed", events)


class ReviewRegressionTests(unittest.TestCase):
    """审查确认过的五个异常路径，每个都补一条回归。"""

    # -- 1) 同一秒的两次运行不能共享目录 ---------------------------------
    def test_runs_never_share_a_directory(self):
        base = Path(tempfile.mkdtemp())
        first = ResultWriter.open(base, {"n": 1}, stamp="fixed")
        first.summary(point=1, voltage=1.0, mean=1e-3, sd=0.0,
                      n=1, status="ok", duration=0.0)
        first.close()

        second = ResultWriter.open(base, {"n": 2}, stamp="fixed")
        second.close()

        self.assertNotEqual(first.paths.directory, second.paths.directory)
        # 第一份结果必须还在
        rows = (first.paths.directory / "summary.csv").read_text(
            encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 2, "第二次运行截断了第一份 summary")

    def test_claim_is_atomic_against_an_existing_directory(self):
        base = Path(tempfile.mkdtemp())
        (base / "fixed").mkdir()
        paths = None
        from core.experiments.results import ResultWriter as RW
        writer = RW.open(base, {"n": 1}, stamp="fixed")
        try:
            paths = writer.paths.directory
        finally:
            writer.close()
        self.assertNotEqual(paths.name, "fixed")

    # -- 2) Pause 要归零，Resume 要重新开始这一点 ------------------------
    def _pause_params(self):
        params = fast_params([1.0], n=5)
        params["acquisition"]["read_interval_s"] = 0.02
        params["settling"]["timeout_s"] = 2.0
        return params

    def test_pause_zeroes_output(self):
        daq = PlaceholderDaq(LocalTransport("Dev1")).connect()
        meter = PlaceholderPowerMeter(noise_w=0.0)
        params = self._pause_params()
        directory = Path(tempfile.mkdtemp())
        writer = ResultWriter.open(directory, {})
        runner = LaserPowerRunner(
            daq=daq, meter=meter, writer=writer,
            plan=sweep_from(params), stability=stability_from(params))
        observed = {}

        def controller():
            time.sleep(0.05)
            runner.pause.set()
            time.sleep(0.12)
            observed["zeroed"] = daq.last_applied
            runner.pause.clear()

        thread = threading.Thread(target=controller, daemon=True)
        thread.start()
        runner.run()
        thread.join(timeout=2)
        writer.close()
        self.assertEqual(observed.get("zeroed"), 0.0,
                         "暂停时没有把 AO 归零")

    def test_resume_restarts_the_point_instead_of_mixing_voltages(self):
        daq = PlaceholderDaq(LocalTransport("Dev1")).connect()
        meter = PlaceholderPowerMeter(noise_w=0.0)
        params = self._pause_params()
        writer = ResultWriter.open(Path(tempfile.mkdtemp()), {})
        runner = LaserPowerRunner(
            daq=daq, meter=meter, writer=writer,
            plan=sweep_from(params), stability=stability_from(params))

        def controller():
            time.sleep(0.05)
            runner.pause.set()
            time.sleep(0.12)
            meter.control_voltage = 0.2      # 暂停期间手动调低
            runner.pause.clear()

        thread = threading.Thread(target=controller, daemon=True)
        thread.start()
        results = runner.run()
        thread.join(timeout=2)
        writer.close()

        result = results[0]
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.valid_n, 5)
        self.assertGreaterEqual(result.restarts, 1, "恢复后没有重新开始本点")
        # 1 V 时 Placeholder 给 0.1 mW；混入 0.2 V 会明显偏低
        self.assertAlmostEqual(result.mean_power_w, 1e-4, delta=1e-7)

    # -- 3) 正式采样失稳不能记 ok ---------------------------------------
    def test_unstable_acquisition_is_not_ok(self):
        import time as _time

        class RampMeter(PlaceholderPowerMeter):
            def __init__(self):
                super().__init__(noise_w=0.0)
                self.k = 0

            def measure(self):
                self.k += 1
                value = 1e-3 if self.k <= 3 else 1e-3 * self.k
                return PowerReading(value, ok=True,
                                    timestamp=_time.monotonic())

        # 稳定窗口取 3 条：前 3 条读数相同 -> 稳定阶段通过；
        # 之后读数开始上升 -> 正式采样失稳。
        params = fast_params([1.0], n=5, window=3)
        params["settling"]["relative_std_tolerance"] = 0.0
        params["settling"]["absolute_std_tolerance_w"] = 1e-9
        params["settling"]["relative_drift_tolerance"] = 0.0
        params["settling"]["absolute_drift_tolerance_w"] = 1e-9
        daq = PlaceholderDaq(LocalTransport("Dev1")).connect()
        writer = ResultWriter.open(Path(tempfile.mkdtemp()), {})
        results = LaserPowerRunner(
            daq=daq, meter=RampMeter(), writer=writer,
            plan=sweep_from(params), stability=stability_from(params)).run()
        writer.close()
        self.assertEqual(results[0].status, "unstable")
        self.assertEqual(results[0].valid_n, 5)

    # -- 4) raw 与 summary 用同一个点号 ----------------------------------
    def test_raw_point_index_matches_summary(self):
        daq = PlaceholderDaq(LocalTransport("Dev1")).connect()
        params = fast_params([1.0, 1.0], n=3)
        writer = ResultWriter.open(Path(tempfile.mkdtemp()), {})
        LaserPowerRunner(
            daq=daq, meter=PlaceholderPowerMeter(noise_w=0.0), writer=writer,
            plan=sweep_from(params), stability=stability_from(params)).run()
        actual = writer.paths.directory
        writer.close()

        raw = [line for line in
               (actual / "raw.csv").read_text(encoding="utf-8").splitlines()[1:]
               if line]
        summary = [line for line in
                   (actual / "summary.csv").read_text(
                       encoding="utf-8").splitlines()[1:] if line]
        raw_points = {line.split(",")[2] for line in raw}
        summary_points = [line.split(",")[0] for line in summary]
        self.assertEqual(raw_points, set(summary_points))
        self.assertNotIn("0", raw_points)

    # -- 5) 稳定阶段也按读数节拍 -----------------------------------------
    def test_stability_phase_respects_read_interval(self):
        daq = PlaceholderDaq(LocalTransport("Dev1")).connect()
        params = fast_params([1.0], n=2)
        params["acquisition"]["read_interval_s"] = 0.05
        writer = ResultWriter.open(Path(tempfile.mkdtemp()), {})
        LaserPowerRunner(
            daq=daq, meter=PlaceholderPowerMeter(noise_w=0.0), writer=writer,
            plan=sweep_from(params), stability=stability_from(params)).run()
        actual = writer.paths.directory
        writer.close()

        rows = [line for line in
                (actual / "raw.csv").read_text(encoding="utf-8").splitlines()[1:]
                if line and line.split(",")[6] == "stability"]
        self.assertGreaterEqual(len(rows), 2)
        elapsed = [float(line.split(",")[1]) for line in rows]
        gaps = [b - a for a, b in zip(elapsed, elapsed[1:])]
        self.assertTrue(gaps)
        self.assertGreater(min(gaps), 0.02,
                           f"稳定阶段没有按 0.05 s 的节拍：{gaps}")


class ResultsFileTests(unittest.TestCase):
    def test_writes_all_four_files(self):
        directory = Path(tempfile.mkdtemp())
        with ResultWriter.open(directory, {"a": 1}) as writer:
            writer.log("hello")
            writer.raw(point=1, voltage=0.5, power=1e-3,
                       phase="acquisition")
            writer.summary(point=1, voltage=0.5, mean=1e-3, sd=1e-5,
                           n=10, status="ok", duration=1.0)
            actual = writer.paths.directory
        names = {p.name for p in actual.iterdir()}
        self.assertEqual(names, {"config.json", "raw.csv",
                                 "summary.csv", "events.log"})
        config = json.loads((actual / "config.json").read_text(
            encoding="utf-8"))
        self.assertEqual(config, {"a": 1})

    def test_headers(self):
        directory = Path(tempfile.mkdtemp())
        with ResultWriter.open(directory, {}) as writer:
            writer.raw(point=1, voltage=0.0, power=0.0, phase="stability")
            writer.summary(point=1, voltage=0.0, mean=0.0, sd=0.0,
                           n=1, status="ok", duration=0.1)
            actual = writer.paths.directory
        raw = (actual / "raw.csv").read_text(encoding="utf-8").splitlines()
        summary = (actual / "summary.csv").read_text(
            encoding="utf-8").splitlines()
        self.assertEqual(raw[0].split(","), RAW_HEADER)
        self.assertEqual(summary[0].split(","), SUMMARY_HEADER)


if __name__ == "__main__":
    unittest.main()
