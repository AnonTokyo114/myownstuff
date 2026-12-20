"""Experiment routing, form snapshots and complete simulated GUI runs."""
from __future__ import annotations

from dataclasses import asdict
import csv
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtWidgets import QApplication, QFileDialog
from core.experiments import ExperimentFile
from core.experiments.laser_calibration import CALIBRATION_ID
from core.experiments.laser_power_trim import PowerTrimPlan
from core.nidaq import PlaceholderDaq
from core.pm100d import PlaceholderPowerMeter
from core.transport import LocalTransport
from ui.experiments.laser_power_trim_window import LaserPowerTrimWindow
from ui.experiments.laser_power_window import LaserPowerWindow
from ui.pages.experiment_hub_page import ExperimentHubPage


def config(parameters=None, directory=None, key="wetlab_laser_power_trim"):
    return ExperimentFile.from_dict(dict(
        schema_version=1, experiment_type=key, title="Test experiment",
        mode="placeholder", parameters=parameters or {},
        results={"directory": directory}))


def fast_parameters(**updates):
    values = dict(rest_period_s=0, rest_after_trim_s=0,
                  readings_per_pass=5, read_interval_s=0)
    values.update(updates)
    result = asdict(PowerTrimPlan(**values))
    result["targets_w"] = list(result["targets_w"])
    return result


class PowerTrimGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait(self, predicate, timeout=10):
        deadline = time.monotonic()+timeout
        while time.monotonic()<deadline:
            self.app.processEvents()
            if predicate(): return True
            time.sleep(.002)
        return predicate()

    def make(self, cfg):
        window = LaserPowerTrimWindow(cfg)
        self.addCleanup(self.dispose, window)
        return window

    def dispose(self, window):
        """Destroy a Qt window deterministically before later tests' GC."""
        try:
            window.cleanup()
        except Exception:                            # noqa: BLE001
            pass
        try:
            window.close()
        except Exception:                            # noqa: BLE001
            pass
        window.deleteLater()
        self.app.processEvents()

    def dispose_hub(self, hub):
        windows = list(hub._windows)
        try:
            hub.cleanup()
        except Exception:                            # noqa: BLE001
            pass
        for window in windows:
            window.deleteLater()
        hub.deleteLater()
        self.app.processEvents()

    def connect_simulated(self, window):
        daq = PlaceholderDaq(LocalTransport("Dev1")).connect()
        meter = PlaceholderPowerMeter(noise_w=0)
        window.daq_selector._device = daq
        window.meter_selector._device = meter
        return daq, meter

    def test_constructing_or_loading_form_does_not_connect_devices(self):
        window = self.make(config())
        self.assertIsNone(window.daq_selector.device)
        self.assertIsNone(window.meter_selector.device)
        self.assertIsNone(window._runner)
        self.assertEqual(window._collect_parameters()["rest_period_s"], 30.)

    def test_imported_decimal_settings_round_trip_without_spinbox_clamping(self):
        params = fast_parameters(gain=.123456789, rest_period_s=30.123456789)
        window = self.make(config(params))
        self.assertEqual(window._collect_parameters(), params)
        self.assertEqual(window._collect_parameters()["calibration_id"], CALIBRATION_ID)

    def test_save_config_preserves_calibration_identity_and_form_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self.make(config())
            window.targets_edit.setText("0.410, 1.2")
            window.wavelength_edit.setText("532")
            window.channel_edit.setText("Dev1/ao0")
            path = str(Path(tmp)/"trim.experiment.json")
            with patch.object(QFileDialog, "getSaveFileName", return_value=(path, "")):
                window.save_config()
            saved = ExperimentFile.load(path)
            self.assertEqual(saved.parameters["targets_w"], [.410, 1.2])
            self.assertEqual(saved.parameters["calibration_id"], CALIBRATION_ID)
            self.assertEqual(saved.instruments["daq"]["channel"], "Dev1/ao0")
            self.assertEqual(saved.instruments["power_meter"]["wavelength_nm"], 532)

    def test_mode_choice_is_explicit_and_mismatch_is_detected(self):
        window = self.make(config())
        daq, meter = self.connect_simulated(window)
        window.mode_combo.setCurrentText("hardware")
        self.assertEqual(window.config.mode, "hardware")
        self.assertEqual(window.mode_label.text(), "hardware")
        self.assertIsNotNone(window._mode_problem(daq, meter))

    def test_simulated_run_updates_table_plot_and_saves_iteration_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self.make(config(fast_parameters(), tmp))
            daq, meter = self.connect_simulated(window)
            with patch.object(window, "_confirm_laser_safety", return_value=True):
                window.start()
            self.assertIsNotNone(window._runner)
            paths = window._writer.paths
            self.assertFalse(window.targets_edit.isEnabled())
            self.assertTrue(self.wait(lambda: window._runner is None))
            self.assertEqual(daq.last_applied, 0)
            self.assertIn("Completed: 1", window.live_label.text())
            self.assertEqual(window.table.rowCount(), 1)
            self.assertEqual(window.table.item(0,9).text(), "ok")
            self.assertEqual(len(window.figure.axes), 1)
            with paths.summary.open() as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "ok")
            self.assertEqual(int(rows[0]["valid_n"]), 5)
            self.assertIn(CALIBRATION_ID, paths.config.read_text())

    def test_stop_during_rest_preserves_csv_and_reports_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self.make(config(fast_parameters(rest_period_s=30), tmp))
            daq, meter = self.connect_simulated(window)
            with patch.object(window, "_confirm_laser_safety", return_value=True):
                window.start()
            paths = window._writer.paths
            self.assertTrue(self.wait(lambda: daq.last_applied > 0))
            window.stop()
            self.assertTrue(self.wait(lambda: window._runner is None))
            self.assertEqual(daq.last_applied, 0)
            self.assertIn("Stopped:", window.live_label.text())
            with paths.summary.open() as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["status"], "cancelled")
            self.assertEqual(int(rows[0]["valid_n"]), 0)

    def test_close_waits_for_worker_zero_and_csv_flush(self):
        with tempfile.TemporaryDirectory() as tmp:
            window = self.make(config(fast_parameters(rest_period_s=30), tmp))
            daq, meter = self.connect_simulated(window)
            with patch.object(window, "_confirm_laser_safety", return_value=True):
                window.start()
            paths = window._writer.paths
            self.assertTrue(self.wait(lambda: daq.last_applied > 0))
            window.close()
            self.assertTrue(self.wait(lambda: window._runner is None))
            self.assertEqual(daq.last_applied, 0)
            self.assertIsNone(window._writer)
            with paths.summary.open() as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[-1]["status"], "cancelled")

    def test_hub_routes_new_type_to_new_window(self):
        hub = ExperimentHubPage()
        self.addCleanup(self.dispose_hub, hub)
        hub._open_window(config())
        self.assertIsInstance(hub._windows[-1], LaserPowerTrimWindow)
        self.assertIsNone(hub._windows[-1].daq_selector.device)

    def test_import_null_role_bindings_opens_new_window(self):
        cases = (
            {"daq": None},
            {"power_meter": None},
            {"power_meter": {"wavelength_nm": None}},
        )
        with tempfile.TemporaryDirectory() as tmp:
            for index, instruments in enumerate(cases):
                with self.subTest(instruments=instruments):
                    hub = ExperimentHubPage()
                    self.addCleanup(self.dispose_hub, hub)
                    cfg = ExperimentFile.from_dict(dict(
                        schema_version=1,
                        experiment_type="wetlab_laser_power_trim",
                        title="Null binding",
                        mode="placeholder",
                        instruments=instruments,
                        parameters=fast_parameters(),
                        results={"directory": None}))
                    path = Path(tmp) / f"null-{index}.experiment.json"
                    cfg.save(path)
                    with patch.object(
                            QFileDialog, "getOpenFileName",
                            return_value=(str(path), "")), patch(
                            "ui.pages.experiment_hub_page.QMessageBox.warning"
                    ) as warning:
                        hub.import_file()
                    self.assertFalse(warning.called)
                    self.assertTrue(hub.status.text().startswith("Imported"))
                    self.assertEqual(len(hub._windows), 1)
                    window = hub._windows[-1]
                    self.assertIsInstance(window, LaserPowerTrimWindow)
                    self.assertIsNone(window.daq_selector.device)
                    self.assertIsNone(window.meter_selector.device)
                    self.assertEqual(window._wavelength_nm, 532.0)
                    self.assertEqual(window.wavelength_edit.text(), "532.0")

    def test_import_non_object_binding_reports_import_failed(self):
        cases = ({"daq": "Dev1"}, {"power_meter": []})
        with tempfile.TemporaryDirectory() as tmp:
            for index, instruments in enumerate(cases):
                with self.subTest(instruments=instruments):
                    hub = ExperimentHubPage()
                    self.addCleanup(self.dispose_hub, hub)
                    cfg = ExperimentFile.from_dict(dict(
                        schema_version=1,
                        experiment_type="wetlab_laser_power_trim",
                        title="Bad binding",
                        mode="placeholder",
                        instruments=instruments,
                        parameters=fast_parameters(),
                        results={"directory": None}))
                    path = Path(tmp) / f"bad-{index}.experiment.json"
                    cfg.save(path)
                    with patch.object(
                            QFileDialog, "getOpenFileName",
                            return_value=(str(path), "")), patch(
                            "ui.pages.experiment_hub_page.QMessageBox.warning"
                    ) as warning:
                        hub.import_file()
                    self.assertTrue(warning.called)
                    args = warning.call_args.args
                    self.assertEqual(args[1], "Import failed")
                    self.assertIn("must be a JSON object", args[2])
                    self.assertEqual(hub._windows, [])
                    self.assertIn("Import failed", hub.status.text())

    def test_run_snapshot_records_actual_resources_not_stale_import(self):
        class MeterWithTransport(PlaceholderPowerMeter):
            def __init__(self):
                super().__init__(noise_w=0)
                self.transport = LocalTransport("ACTUAL_METER")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = config(fast_parameters(), tmp)
            cfg.instruments = {
                "daq": {"driver": "old_driver", "resource": "STALE_DAQ",
                        "channel": "Dev1/ao0"},
                "power_meter": {"model": "old_model",
                                "resource": "STALE_METER",
                                "wavelength_nm": 532.0},
            }
            window = self.make(cfg)
            daq = PlaceholderDaq(LocalTransport("Dev1")).connect()
            meter = MeterWithTransport()
            window.daq_selector._device = daq
            window.meter_selector._device = meter
            with patch.object(window, "_confirm_laser_safety", return_value=True):
                window.start()
            paths = window._writer.paths
            self.assertTrue(self.wait(lambda: window._runner is None))
            config_text = paths.config.read_text()
            data = json.loads(config_text)
        instruments = data["instruments"]
        self.assertEqual(instruments["daq"]["resource"], "Dev1")
        self.assertEqual(instruments["daq"]["channel"], "Dev1/ao0")
        self.assertEqual(instruments["daq"]["driver"], "PlaceholderDaq")
        self.assertEqual(instruments["power_meter"]["resource"], "ACTUAL_METER")
        self.assertEqual(instruments["power_meter"]["driver"],
                         "MeterWithTransport")
        self.assertEqual(instruments["power_meter"]["wavelength_nm"], 532.0)
        self.assertNotIn("STALE_DAQ", config_text)
        self.assertNotIn("STALE_METER", config_text)

    def test_old_voltage_sweep_gui_still_runs_and_keeps_original_csv_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            params = dict(sweep={"voltage_points_v":[1.]},
                          acquisition={"valid_readings_per_point":2,"read_interval_s":None},
                          settling={"minimum_wait_s":0,"window_readings":2,
                                    "consecutive_stable_windows":1,
                                    "relative_std_tolerance":1,"absolute_std_tolerance_w":.001,
                                    "relative_drift_tolerance":1,"absolute_drift_tolerance_w":.001,
                                    "timeout_s":2})
            window = LaserPowerWindow(config(params,tmp,key="wetlab_laser_power_vs_voltage"))
            self.addCleanup(self.dispose, window)
            daq, meter = self.connect_simulated(window)
            with patch.object(window, "_confirm_laser_safety", return_value=True):
                window.start()
            paths = window._writer.paths
            self.assertTrue(self.wait(lambda: window._runner is None))
            self.assertIn("Completed: 1", window.live_label.text())
            self.assertEqual(window.table.columnCount(),6)
            with paths.summary.open() as handle:
                reader = csv.DictReader(handle)
                self.assertNotIn("iteration", reader.fieldnames)
                self.assertEqual(list(reader)[0]["status"], "ok")
            self.assertEqual(daq.last_applied,0)


if __name__ == '__main__': unittest.main()
