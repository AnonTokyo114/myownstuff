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


class DocSnippetExecutableTests(unittest.TestCase):
    """文档里的片段必须能真的跑 —— 直接执行，而不是人工比对。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_device_selector_constructs_as_documented(self):
        from ui.widgets.device_selector import DeviceSelector
        selector = DeviceSelector(
            kind="examplemeter", device_options=lambda: {}, hint="test")
        self.assertIsNone(selector.device)

    def test_device_selector_signature_is_keyword_only(self):
        import inspect
        from ui.widgets.device_selector import DeviceSelector
        signature = inspect.signature(DeviceSelector.__init__)
        self.assertIn("kind", signature.parameters)
        self.assertIn("device_options", signature.parameters)
        self.assertIn("hint", signature.parameters)
        for name in ("kind", "device_options", "hint", "parent"):
            if name in signature.parameters:
                self.assertIs(
                    signature.parameters[name].kind,
                    inspect.Parameter.KEYWORD_ONLY,
                    f"{name} 在文档里是关键字参数")

    def test_connection_dialog_is_a_different_widget(self):
        import inspect
        from ui.widgets.device_selector import ConnectionDialog
        self.assertIn("transports",
                      inspect.signature(ConnectionDialog.__init__).parameters)

    def test_experiment_modes_are_hardware_and_placeholder(self):
        from core.experiments.config import MODES
        self.assertEqual(set(MODES), {"hardware", "placeholder"})
        self.assertNotIn("real", MODES,
                         "文档以前写成 real，实际是 hardware")

    def test_open_window_takes_config(self):
        import inspect
        from ui.pages.experiment_hub_page import ExperimentHubPage
        signature = inspect.signature(ExperimentHubPage._open_window)
        parameters = list(signature.parameters)
        self.assertIn("config", parameters,
                      "文档让读者用 config 分支，签名必须匹配")
        self.assertNotIn("key", parameters)

    def test_scaffold_with_class_name_produces_that_name(self):
        import subprocess
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "new_device.py"),
             "examplemeter", "--name", "Example Meter",
             "--class-name", "ExampleMeter",
             "--transports", "local", "--method", "value", "--dry-run"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=120,
        )
        combined = result.stdout + result.stderr
        self.assertIn("class ExampleMeter", combined,
                      "--class-name 没有生效")
        self.assertIn("read_value", combined)


if __name__ == "__main__":
    unittest.main()


class GuidePageExampleTests(unittest.TestCase):
    """把 docs/ADDING_A_DEVICE.en.md 里的页面示例**原样**跑一遍。

    以前文档写的是不存在的 DeviceTaskRunner()，构造页面直接 NameError。
    这里把那段代码抄进来执行，接口一变就红。
    """

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_documented_page_example_constructs(self):
        from PySide6.QtWidgets import QLabel, QPushButton, QWidget

        from ui.widgets.device_selector import DeviceSelector
        from ui.workers import DeviceTaskSession

        class ExampleMeterPage(QWidget):      # == the guide's snippet
            def __init__(self) -> None:
                super().__init__()
                self._session = 0
                self._busy = False
                self._tasks = DeviceTaskSession(self)
                self.selector = DeviceSelector(
                    kind="examplemeter",
                    device_options=self._device_options,
                    hint="Choose 'Placeholder device' to try it without "
                         "hardware.",
                )
                self.read_btn = QPushButton("Read")
                self.read_btn.clicked.connect(self.read_once)
                self.value_label = QLabel("—")
                self.status = QLabel("")

            @property
            def device(self):
                return self.selector.device

            def _device_options(self) -> dict:
                return {}

            def read_once(self) -> None:
                device = self.device
                if device is None:
                    self.status.setText("Connect first.")
                    return
                self._tasks.submit(
                    device.read_value,
                    on_done=lambda v: self.value_label.setText(f"{v:.6g}"),
                    on_failed=lambda m: self.status.setText(
                        f"Read failed: {m}"),
                )

        page = ExampleMeterPage()
        try:
            self.assertIsNone(page.device)
            page.read_once()
            self.assertEqual(page.status.text(), "Connect first.")
            self.assertEqual(page._tasks.generation(), 0)
        finally:
            page.deleteLater()

    def test_task_session_requires_session_and_device(self):
        import inspect
        from ui.workers import DeviceTaskSession
        self.assertEqual(
            list(inspect.signature(DeviceTaskSession.__init__).parameters),
            ["self", "owner"],
            "DeviceTaskSession 只接受 owner —— 文档里不能写成无参构造")
