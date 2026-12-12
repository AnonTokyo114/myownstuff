"""The English guides must be executable, not illustrative.

Each test constructs what the corresponding document tells the reader to write,
using the real API. If a field name or a helper changes, these fail.
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class DeviceGuideTests(unittest.TestCase):
    """docs/ADDING_A_DEVICE.en.md"""

    def test_device_spec_has_exactly_the_documented_fields(self):
        import dataclasses
        from core.devices import DeviceSpec
        names = [f.name for f in dataclasses.fields(DeviceSpec)]
        self.assertEqual(
            names, ["key", "name", "transports", "description", "factory"],
            "文档里的 DeviceSpec 示例必须与真实字段一致")

    def test_documented_device_spec_can_be_built(self):
        from core.devices import DeviceSpec

        def _make(transport, **options):
            return None

        spec = DeviceSpec(
            key="examplemeter_default",
            name="Example Meter",
            transports=("local",),
            description="Example instrument.",
            factory=_make,
        )
        self.assertEqual(spec.name, "Example Meter")
        self.assertTrue(callable(spec.factory))

    def test_device_app_fields_match_the_document(self):
        import dataclasses
        from devicegui.base import DeviceApp
        names = [f.name for f in dataclasses.fields(DeviceApp)]
        self.assertIn("key", names)
        self.assertIn("module", names)
        self.assertIn("members", names)

    def test_run_device_app_exists(self):
        from devicegui.base import run_device_app
        self.assertTrue(callable(run_device_app),
                        "文档让读者用 run_device_app(kind)")

    def test_create_device_window_exists(self):
        from devicegui.base import create_device_window
        self.assertTrue(callable(create_device_window))

    def test_scaffold_command_runs(self):
        """文档里的脚手架命令必须真的能执行。"""
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "new_device.py"),
             "examplemeter", "--name", "Example Meter",
             "--transports", "local", "--method", "value", "--dry-run"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=120,
        )
        combined = result.stdout + result.stderr
        self.assertIn("core/examplemeter.py", combined.replace("\\", "/"),
                      f"脚手架没有按文档输出文件路径：{combined[:400]}")
        self.assertIn("Example Meter", combined)


class ExperimentGuideTests(unittest.TestCase):
    """docs/ADDING_AN_EXPERIMENT.md"""

    def test_experiment_type_has_the_documented_fields(self):
        import dataclasses
        from core.experiments.registry import ExperimentType
        names = [f.name for f in dataclasses.fields(ExperimentType)]
        for expected in ("key", "title", "description", "instruments",
                         "default_parameters", "supports", "help_path",
                         "validator"):
            self.assertIn(expected, names)
        # 文档明确说注册**不**提供 runner 和 window
        self.assertNotIn("runner", names,
                         "文档说没有 runner 字段，接口变了要同步改文档")
        self.assertNotIn("window", names)

    def test_instrument_role_fields(self):
        import dataclasses
        from core.experiments.registry import InstrumentRole
        names = [f.name for f in dataclasses.fields(InstrumentRole)]
        self.assertEqual(names, ["key", "label", "required", "hint"])

    def test_documented_registration_works(self):
        from core.experiments.registry import (
            ExperimentType, InstrumentRole, get_type, register,
        )

        def validate(parameters):
            sweep = parameters.get("sweep")
            if not isinstance(sweep, dict):
                raise ValueError("parameters.sweep must be an object.")
            if sweep.get("step_v", 0) <= 0:
                raise ValueError("parameters.sweep.step_v must be positive.")

        key = "docs_voltage_sweep_probe"
        register(ExperimentType(
            key=key,
            title="Voltage sweep",
            description="Docs example.",
            instruments=(
                InstrumentRole(key="source", label="Voltage source"),
                InstrumentRole(key="meter", label="Power meter"),
            ),
            default_parameters={"sweep": {"start_v": 0.0, "stop_v": 1.0,
                                          "step_v": 0.1}},
            supports=(),
            help_path=None,
            validator=validate,
        ))
        self.assertIsNotNone(get_type(key))
        # 文档承诺的严格校验
        with self.assertRaises(ValueError):
            get_type(key).validate_parameters({})
        with self.assertRaises(ValueError):
            get_type(key).validate_parameters({"sweep": {"step_v": 0}})
        get_type(key).validate_parameters({"sweep": {"step_v": 0.1}})

    def test_example_config_matches_a_registered_type(self):
        from core.experiments import ExperimentFile
        example = ROOT / "examples" / "quickstart_placeholder.experiment.json"
        exp = ExperimentFile.load(example)
        self.assertEqual(exp.experiment_type,
                         "wetlab_laser_power_vs_voltage")


class DocsLinkTests(unittest.TestCase):
    def test_every_local_link_resolves(self):
        import re
        for name in ("README.en.md", "docs/ADDING_A_DEVICE.en.md",
                     "docs/ADDING_AN_EXPERIMENT.md"):
            path = ROOT / name
            text = path.read_text(encoding="utf-8")
            for target in re.findall(r"\]\(([^)\s]+)\)", text):
                if target.startswith(("http://", "https://", "#")):
                    continue
                with self.subTest(doc=name, target=target):
                    self.assertTrue(
                        (ROOT / target).exists(),
                        f"{name} 里的链接指向不存在的 {target}")


if __name__ == "__main__":
    unittest.main()
