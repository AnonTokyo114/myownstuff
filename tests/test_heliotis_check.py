"""The stage-0 environment check.

The script exists to be run on the lab computer, so the tests here cover the
logic that decides what counts as a blocker, plus a real end-to-end run on
whatever machine the suite is on. The second is deliberately tolerant: on a
development machine it must finish and report problems rather than crash.
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _load():
    path = ROOT / "tools" / "heliotis_check.py"
    spec = importlib.util.spec_from_file_location("heliotis_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CHECK = _load()


def _report(**overrides):
    base = {
        "python": {"bitness": 64},
        "packages": {"harvesters": {"version": "1.3"}},
        "producer": {"exists": True, "loadable": True},
        "discovery": {"error": None, "devices": [{"index": 0}],
                      "matching_index": 0},
    }
    base.update(overrides)
    return base


class WarningTests(unittest.TestCase):
    def test_a_healthy_machine_has_no_blockers(self):
        self.assertEqual(CHECK.warnings_summary(_report()), [])

    def test_a_32_bit_interpreter_is_a_blocker(self):
        problems = CHECK.warnings_summary(
            _report(python={"bitness": 32}))
        self.assertTrue(any("64-bit" in p for p in problems))

    def test_missing_harvesters_is_a_blocker(self):
        problems = CHECK.warnings_summary(
            _report(packages={"harvesters": None}))
        self.assertTrue(any("harvesters" in p for p in problems))

    def test_missing_producer_is_a_blocker(self):
        problems = CHECK.warnings_summary(
            _report(producer={"exists": False, "loadable": None}))
        self.assertTrue(any(CHECK.CTI_ENV_VAR in p for p in problems))

    def test_unloadable_producer_is_a_blocker(self):
        problems = CHECK.warnings_summary(
            _report(producer={"exists": True, "loadable": False}))
        self.assertTrue(any("failed to load" in p for p in problems))

    def test_no_devices_is_a_blocker(self):
        problems = CHECK.warnings_summary(
            _report(discovery={"error": None, "devices": [],
                               "matching_index": None}))
        self.assertTrue(any("no devices" in p for p in problems))

    def test_address_mismatch_is_a_blocker(self):
        problems = CHECK.warnings_summary(
            _report(discovery={"error": None,
                               "devices": [{"index": 0}],
                               "matching_index": None}))
        self.assertTrue(any("matches" in p for p in problems))

    def test_a_failed_acquisition_only_counts_when_attempted(self):
        healthy = _report()
        self.assertEqual(CHECK.warnings_summary(healthy), [])
        attempted = _report(acquisition={"ok": False})
        self.assertTrue(any("acquisition" in p
                            for p in CHECK.warnings_summary(attempted)))


class EndToEndTests(unittest.TestCase):
    def test_runs_and_reports_without_crashing(self):
        """在没有 SDK 的机器上也要跑完并给出结论。"""
        import io
        import contextlib
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = CHECK.main(["--json", str(Path(
                __import__("tempfile").gettempdir()) / "heliotis-check.json")])
        output = buffer.getvalue()
        self.assertIn("stage-0 check", output)
        self.assertIn("=== Interpreter", output)
        self.assertIn("=== Summary", output)
        # 0 表示一切就绪，1 表示有阻塞项 —— 两种都合法
        self.assertIn(code, (0, 1))

    def test_python_section_is_populated(self):
        info = CHECK.python_environment()
        self.assertTrue(info["version"])
        self.assertIn(info["bitness"], (32, 64))
        self.assertTrue(info["platform"])

    def test_packages_section_records_missing_ones(self):
        recorded = CHECK.installed_packages()
        for name in CHECK.PACKAGES:
            self.assertIn(name, recorded,
                          f"{name} 应该出现在报告里（缺失也要记）")

    def test_producer_section_without_the_variable(self):
        import os
        previous = os.environ.pop(CHECK.CTI_ENV_VAR, None)
        try:
            info = CHECK.producer_path()
            self.assertFalse(info["exists"])
            self.assertIsNone(info["raw"])
        finally:
            if previous is not None:
                os.environ[CHECK.CTI_ENV_VAR] = previous

    def test_producer_section_with_a_missing_file(self):
        import os
        previous = os.environ.get(CHECK.CTI_ENV_VAR)
        os.environ[CHECK.CTI_ENV_VAR] = str(ROOT / "does-not-exist.cti")
        try:
            info = CHECK.producer_path()
            self.assertFalse(info["exists"])
        finally:
            if previous is None:
                os.environ.pop(CHECK.CTI_ENV_VAR, None)
            else:
                os.environ[CHECK.CTI_ENV_VAR] = previous


if __name__ == "__main__":
    unittest.main()
