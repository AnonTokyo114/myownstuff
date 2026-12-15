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


class DiscoveryOrderTests(unittest.TestCase):
    """reset() 会清空 device_info_list —— 必须在它之前复制。"""

    def _fake_module(self, fail_update: bool = False):
        import types

        class DeviceInfo:
            def __init__(self, identity):
                self.id_ = identity
                self.vendor = "Diaphus"
                self.model = "C4"
                self.serial_number = "SN1"
                self.version = "1.0"
                self.tl_type = "GEV"

        class Harvester:
            timeout_for_update = None

            def __init__(self):
                self.added = None
                self.update_calls = []
                self.reset_calls = 0
                self.device_info_list = []

            def add_file(self, path):
                self.added = path

            def update(self):
                self.update_calls.append(True)
                if fail_update:
                    raise RuntimeError("producer stuck")
                self.device_info_list = [
                    DeviceInfo("DiaphusTL_DEV_192.168.2.78")]

            def reset(self):
                # 真实 SDK 的 reset **清空列表**
                self.reset_calls += 1
                self.device_info_list = []

        module = types.ModuleType("harvesters.core")
        module.Harvester = Harvester
        parent = types.ModuleType("harvesters")
        parent.core = module
        return parent, module

    def test_discovery_reports_devices_even_after_reset(self):
        """回归：先 reset 再读 -> 报告"没有设备"。"""
        import os
        import sys
        import types as _types
        parent, module = self._fake_module()
        previous_mods = {k: sys.modules.get(k)
                         for k in ("harvesters", "harvesters.core")}
        previous_env = os.environ.get(CHECK.CTI_ENV_VAR)
        sys.modules["harvesters"] = parent
        sys.modules["harvesters.core"] = module
        os.environ[CHECK.CTI_ENV_VAR] = "<test>"
        try:
            info = CHECK.discovery("192.168.2.78")
        finally:
            for key, value in previous_mods.items():
                if value is None:
                    sys.modules.pop(key, None)
                else:
                    sys.modules[key] = value
            if previous_env is None:
                os.environ.pop(CHECK.CTI_ENV_VAR, None)
            else:
                os.environ[CHECK.CTI_ENV_VAR] = previous_env
        self.assertEqual(len(info["devices"]), 1,
                         "reset 之后设备列表被清空了")
        self.assertEqual(info["devices"][0]["id"],
                         "DiaphusTL_DEV_192.168.2.78")
        self.assertEqual(info["matching_index"], 0)

    def test_update_timeout_is_an_attribute_not_a_keyword(self):
        """回归：1.4.2 没有 update(timeout=...)，回退会丢掉 5000 ms。"""
        from core.heliotis.session import (
            ENUMERATION_TIMEOUT_MS,
            update_with_timeout,
        )

        class AttributeStyle:
            timeout_for_update = None

            def __init__(self):
                self.updates = []

            def update(self):
                self.updates.append(self.timeout_for_update)

        harvester = AttributeStyle()
        update_with_timeout(harvester)
        self.assertEqual(harvester.timeout_for_update,
                         ENUMERATION_TIMEOUT_MS,
                         "必须通过属性设置超时，否则用的是默认 1000 ms")
        self.assertEqual(harvester.updates, [ENUMERATION_TIMEOUT_MS])

    def test_keyword_style_is_still_supported(self):
        """老版本接受 update(timeout=...) 时也要能用。"""
        from core.heliotis.session import ENUMERATION_TIMEOUT_MS, \
            update_with_timeout

        class KeywordStyle:
            def __init__(self):
                self.calls = []

            def update(self, timeout=None):
                self.calls.append(timeout)

        harvester = KeywordStyle()
        update_with_timeout(harvester)
        self.assertEqual(harvester.calls, [ENUMERATION_TIMEOUT_MS])


class ScriptEntryPointTests(unittest.TestCase):
    """`python tools/heliotis_check.py` 必须能直接启动。

    回归：顶层 `from core...` 在 sys.path 处理之前，以文件方式运行直接
    ModuleNotFoundError —— 连 --help 都起不来。用户实际就是这么调用它的。
    """

    def _run(self, *args):
        import os
        import subprocess
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "heliotis_check.py"), *args],
            capture_output=True, text=True, env=env, timeout=120,
            cwd=str(ROOT),
        )

    def test_help_runs_as_a_file(self):
        result = self._run("--help")
        self.assertEqual(result.returncode, 0,
                         f"stderr: {result.stderr[:500]}")
        self.assertIn("Heliotis", result.stdout)

    def test_runs_as_a_file_without_pythonpath(self):
        """完整跑一遍（这台机器没有 SDK，会以 1 退出但是不崩）。"""
        result = self._run()
        self.assertNotIn("ModuleNotFoundError", result.stderr,
                         "以文件方式运行时应能导入 core")
        self.assertIn("stage-0 check", result.stdout)
        self.assertIn(result.returncode, (0, 1))

    def test_module_entry_point_still_works(self):
        import os
        import subprocess
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        result = subprocess.run(
            [sys.executable, "-m", "tools.heliotis_check", "--help"],
            capture_output=True, text=True, env=env, timeout=120,
            cwd=str(ROOT),
        )
        self.assertEqual(result.returncode, 0,
                         f"stderr: {result.stderr[:500]}")


if __name__ == "__main__":
    unittest.main()
