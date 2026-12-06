"""AFG 波形编辑器的状态机回归测试。

每个用例都走**两条边**：先进入异常状态，再确认能**恢复**。

这是过去几轮反复出问题的地方 —— 修了"进入坏状态"却漏了"改回来能解开"，
所以这里对每一对都同时断言。
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PySide6.QtWidgets import QApplication  # noqa: E402

from core.afg_waveform import Segment, Recipe, build  # noqa: E402
from core.afg3102 import PlaceholderAFG3102, AfgError  # noqa: E402


def _app():
    return QApplication.instance() or QApplication([])


class _EditorCase(unittest.TestCase):
    """每个用例一个干净的页面 + 假设备，并等异步任务收尾。"""

    app = None

    @classmethod
    def setUpClass(cls):
        cls.app = _app()

    def make(self):
        from ui.pages.afg3102_page import Afg3102Page
        page = Afg3102Page()
        panel = page.waveform_panel
        panel.template_box.setCurrentIndex(
            panel.template_box.findData("custom"))
        self.addCleanup(page.cleanup)
        return page, panel

    def attach(self, page):
        device = PlaceholderAFG3102().connect()
        page.selector._device = device
        return device

    def wait(self, predicate, timeout=15.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    def settle(self, page):
        self.wait(lambda: not page._busy)

    def mixed(self, points=2000):
        return Recipe(points, [
            Segment(100e-6, 0.0, 0.0, "hold"),
            Segment(200e-6, mode="square", low_v=0.0, high_v=1.0,
                    cycles=2, phase_deg=0.0, duty=0.25),
            Segment(400e-6, mode="triangle", low_v=0.0, high_v=1.0,
                    cycles=4, phase_deg=0.0),
            Segment(300e-6, 0.0, 0.0, "hold"),
        ])

    def sine_recipe(self):
        return Recipe(1000, [
            Segment(100e-6, 0.0, 0.0, "hold"),
            Segment(200e-6, mode="sine", low_v=0.0, high_v=1.0, cycles=2,
                    phase_deg=-90.0),
            Segment(700e-6, 0.0, 0.0, "hold"),
        ])


# ----------------------------------------------------------------------
class PreviewVersusUploadTests(_EditorCase):
    def test_preview_does_not_authorise_then_upload_does(self):
        page, panel = self.make()
        device = self.attach(page)
        panel._recipe = self.sine_recipe()
        panel._sync_table_from_recipe()

        panel.build_preview()
        self.assertIsNotNone(panel.built(), "预览本身应该能构建")
        self.assertIsNotNone(panel.use_blocked_reason(device, 1),
                             "只预览不该授权 Use on CH")

        panel.upload()
        self.settle(page)
        self.assertIsNone(panel.use_blocked_reason(device, 1),
                          "上传成功后应该可以应用")

    def test_uploaded_then_edited_is_blocked_again(self):
        page, panel = self.make()
        device = self.attach(page)
        panel._recipe = self.sine_recipe()
        panel._sync_table_from_recipe()
        panel.upload()
        self.settle(page)
        self.assertIsNone(panel.use_blocked_reason(device, 1))

        panel.points_spin.setValue(2000)
        self.app.processEvents()
        self.assertIsNotNone(panel.use_blocked_reason(device, 1),
                             "改动后旧上传必须失效")


class UnitSwitchKeepsUploadTests(_EditorCase):
    def test_switching_units_keeps_the_upload_valid(self):
        page, panel = self.make()
        device = self.attach(page)
        panel._recipe = self.sine_recipe()
        panel._sync_table_from_recipe()
        panel.upload()
        self.settle(page)
        self.assertIsNone(panel.use_blocked_reason(device, 1))

        for unit in ("ns", "ms", "s", "us"):
            panel.unit_box.setCurrentIndex(panel.unit_box.findData(unit))
            self.app.processEvents()
            self.assertIsNone(
                panel.use_blocked_reason(device, 1),
                f"切到 {unit} 不应该让上传失效")

        # 但改物理值仍然要失效
        panel.points_spin.setValue(2000)
        self.app.processEvents()
        self.assertIsNotNone(panel.use_blocked_reason(device, 1))


class InvalidDraftTests(_EditorCase):
    def test_invalid_then_corrected_unlocks(self):
        """这是 c44668d 把状态做成死锁的那条边。"""
        page, panel = self.make()
        panel.table.item(0, 0).setText("abc")
        self.app.processEvents()
        self.assertIsNotNone(panel._draft_error)
        panel.build_preview()
        self.assertIsNone(panel.built(), "非法草稿不该构建出波形")

        panel.table.item(0, 0).setText("100")
        self.app.processEvents()
        self.assertIsNone(panel._draft_error, "改对之后必须能解开")
        panel.build_preview()
        self.assertIsNotNone(panel.built())
        self.assertEqual(panel.built().points, panel.points_spin.value())

    def test_invalid_periodic_parameter_blocks_until_fixed(self):
        page, panel = self.make()
        device = self.attach(page)
        panel._recipe = self.sine_recipe()
        panel._sync_table_from_recipe()
        panel.upload()
        self.settle(page)
        self.assertIsNone(panel.use_blocked_reason(device, 1))

        panel.table.selectRow(1)
        self.app.processEvents()
        panel._params.low_spin.setValue(2.0)      # Low > High
        self.app.processEvents()
        self.assertIsNotNone(panel._draft_error)
        panel.build_preview()
        self.assertIsNone(panel.built(),
                          "非法周期参数不能让 Preview 退回旧值")
        self.assertIsNotNone(panel.use_blocked_reason(device, 1))

        panel._params.low_spin.setValue(0.0)
        self.app.processEvents()
        self.assertIsNone(panel._draft_error, "改回合法值必须能解开")
        panel.build_preview()
        self.assertIsNotNone(panel.built())

    def test_loading_a_valid_config_clears_a_stale_error(self):
        page, panel = self.make()
        panel.table.item(0, 0).setText("bogus")
        self.app.processEvents()
        self.assertIsNotNone(panel._draft_error)

        folder = tempfile.mkdtemp()
        path = Path(folder) / "ok.json"
        self.sine_recipe().save(path)
        panel._recipe = Recipe.load(path)
        # 模拟 load_waveform 成功后的状态
        panel.load_waveform_path = None
        panel._draft_error = None
        panel._sync_table_from_recipe()
        panel.build_preview()
        self.assertIsNone(panel._draft_error)
        self.assertIsNotNone(panel.built())


class SignatureRoundTripTests(_EditorCase):
    def test_loaded_config_matches_table_roundtrip(self):
        page, panel = self.make()
        panel._recipe = self.sine_recipe()
        panel._sync_table_from_recipe()
        rebuilt = panel.recipe_from_table()
        self.assertEqual(panel._signature(panel._recipe),
                         panel._signature(rebuilt),
                         "文件里的秒经界面单位换算再读回后签名必须不变")

    def test_high_precision_duration_survives(self):
        page, panel = self.make()
        recipe = Recipe(1000, [
            Segment(0.10000000001, 0.0, 0.0, "hold"),
            Segment(0.0002, 1.0, 1.0, "hold"),
            Segment(0.0007, 0.0, 0.0, "hold"),
        ])
        panel._recipe = recipe
        panel._sync_table_from_recipe()
        self.assertIn("100000.00001", panel.table.item(0, 0).text())
        rebuilt = panel.recipe_from_table()
        self.assertEqual(panel._signature(recipe),
                         panel._signature(rebuilt))


class SegmentEditingTests(_EditorCase):
    def test_hold_end_follows_start_but_ramp_stays_independent(self):
        page, panel = self.make()
        panel._recipe = self.mixed()
        panel._sync_table_from_recipe()

        panel.table.item(0, 1).setText("2")
        self.app.processEvents()
        self.assertEqual(panel.table.item(0, 2).text(), "2")

        ramp_row = 2
        mode_box = panel.table.cellWidget(ramp_row, 3)
        mode_box.setCurrentIndex(mode_box.findData("ramp"))
        self.app.processEvents()
        panel.table.item(ramp_row, 1).setText("0.5")
        self.app.processEvents()
        end_text = panel.table.item(ramp_row, 2).text()
        self.assertAlmostEqual(float(end_text), 0.0, places=6,
                               msg=f"Ramp 的 End 被 Start 覆盖成了 {end_text}")

    def test_adding_after_a_periodic_segment_uses_its_end_voltage(self):
        page, panel = self.make()
        mode_box_recipe = Recipe(1000, [
            Segment(500e-6, 0.0, 0.0, "hold"),
            Segment(500e-6, mode="sine", low_v=0.0, high_v=1.0, cycles=1,
                    phase_deg=-90.0),
        ])
        panel._recipe = mode_box_recipe
        panel._sync_table_from_recipe()
        before = panel.table.rowCount()
        panel.add_segment()
        self.app.processEvents()
        self.assertEqual(panel.table.rowCount(), before + 1)
        tail = panel._recipe.segments[-1]
        self.assertAlmostEqual(tail.start_v,
                               mode_box_recipe.segments[-1].end_voltage())

    def test_cannot_remove_every_row(self):
        page, panel = self.make()
        panel._recipe = self.sine_recipe()
        panel._sync_table_from_recipe()
        before = panel.table.rowCount()
        panel.table.selectAll()
        panel.remove_segment()
        self.app.processEvents()
        self.assertEqual(panel.table.rowCount(), before)

        # 恢复路径：删掉一部分仍然可以
        panel.table.clearSelection()
        panel.table.selectRow(1)
        self.app.processEvents()
        panel.remove_segment()
        self.app.processEvents()
        self.assertEqual(panel.table.rowCount(), before - 1)

    def test_mode_switch_refreshes_editability_both_ways(self):
        from PySide6.QtCore import Qt
        page, panel = self.make()
        panel._recipe = self.sine_recipe()
        panel._sync_table_from_recipe()
        box = panel.table.cellWidget(1, 3)

        box.setCurrentIndex(box.findData("hold"))
        self.app.processEvents()
        self.assertTrue(panel.table.item(1, 1).flags()
                        & Qt.ItemFlag.ItemIsEditable)

        box = panel.table.cellWidget(1, 3)
        box.setCurrentIndex(box.findData("sine"))
        self.app.processEvents()
        self.assertFalse(panel.table.item(1, 1).flags()
                         & Qt.ItemFlag.ItemIsEditable)


class PeriodicRowIsolationTests(_EditorCase):
    def test_rows_keep_their_own_parameters(self):
        page, panel = self.make()
        panel._recipe = self.mixed()
        panel._sync_table_from_recipe()
        panel.table.selectRow(1)
        self.app.processEvents()
        panel.build_preview()
        built = panel.built()
        self.assertEqual(built.recipe.segments[1].cycles, 2)
        self.assertEqual(built.recipe.segments[2].cycles, 4,
                         "Triangle 被 Square 的参数覆盖了")
        self.assertAlmostEqual(built.segment_frequency_hz[2], 10000.0,
                               places=3)

    def test_editing_one_row_does_not_touch_the_other(self):
        page, panel = self.make()
        panel._recipe = self.mixed()
        panel._sync_table_from_recipe()
        panel.table.selectRow(2)
        self.app.processEvents()
        panel._params.cycles_spin.setValue(8)
        self.app.processEvents()
        self.assertEqual(panel._recipe.segments[2].cycles, 8)
        self.assertEqual(panel._recipe.segments[1].cycles, 2)


class UploadSafetyTests(_EditorCase):
    def test_upload_blocked_when_occupying_output_will_not_turn_off(self):
        class Stubborn(PlaceholderAFG3102):
            def set_output(self, channel, enabled):
                pass

        device = Stubborn().connect()
        device.upload_waveform([0.0, 1.0, 0.0, 1.0], slot=1)
        device.select_user_waveform(1, 1)
        device._states[1].output_on = True
        before = list(device.user_slot_contents(1))

        built = build(Recipe(10, [
            Segment(5e-6, 0.0, 1.0, "ramp"),
            Segment(5e-6, 1.0, 0.0, "ramp"),
        ]))
        with self.assertRaises(AfgError):
            device.upload_calibrated(built, slot=1)
        self.assertEqual(device.user_slot_contents(1), before,
                         "中止时槽内容不能改变")

    def test_upload_proceeds_when_the_output_does_turn_off(self):
        device = PlaceholderAFG3102().connect()
        device.upload_waveform([0.0, 1.0, 0.0, 1.0], slot=1)
        device.select_user_waveform(1, 1)
        device._states[1].output_on = True
        built = build(Recipe(10, [
            Segment(5e-6, 0.0, 1.0, "ramp"),
            Segment(5e-6, 1.0, 0.0, "ramp"),
        ]))
        device.upload_calibrated(built, slot=1)
        self.assertFalse(device.read_output(1))
        self.assertEqual(len(device.user_slot_contents(1)), 10)

    def test_upload_blocked_when_occupancy_is_unknown(self):
        class Blind(PlaceholderAFG3102):
            blind = False

            def read_waveform(self, channel):
                if self.blind and channel == 1:
                    raise AfgError("simulated timeout")
                return super().read_waveform(channel)

        device = Blind().connect()
        device.upload_waveform([0.0, 1.0, 0.0, 1.0], slot=1)
        before = list(device.user_slot_contents(1))
        device.blind = True
        built = build(Recipe(10, [
            Segment(5e-6, 0.0, 1.0, "ramp"),
            Segment(5e-6, 1.0, 0.0, "ramp"),
        ]))
        with self.assertRaises(AfgError):
            device.upload_calibrated(built, slot=1)
        self.assertEqual(device.user_slot_contents(1), before)


class PanelSyncOnLoadTests(_EditorCase):
    """连续加载两份配置后，参数面板必须跟着换。"""

    def _sine(self):
        return Recipe(1000, [
            Segment(100e-6, 0.0, 0.0, "hold"),
            Segment(200e-6, mode="sine", low_v=0.0, high_v=1.0, cycles=2,
                    phase_deg=-90.0),
            Segment(700e-6, 0.0, 0.0, "hold"),
        ])

    def _square(self):
        return Recipe(1000, [
            Segment(100e-6, 0.0, 0.0, "hold"),
            Segment(200e-6, mode="square", low_v=0.0, high_v=1.0, cycles=2,
                    phase_deg=0.0, duty=0.25),
            Segment(700e-6, 0.0, 0.0, "hold"),
        ])

    def test_loading_another_config_refreshes_the_panel(self):
        page, panel = self.make()
        panel._recipe = self._sine()
        panel._sync_table_from_recipe()
        panel.table.selectRow(1)
        self.app.processEvents()
        self.assertAlmostEqual(panel._params.phase_spin.value(), -90.0)
        self.assertAlmostEqual(panel._params.duty_spin.value(), 50.0)

        panel._recipe = self._square()
        panel._sync_table_from_recipe()
        self.app.processEvents()
        self.assertAlmostEqual(
            panel._params.phase_spin.value(), 0.0,
            msg="加载 Square 后面板仍显示上一份配置的 Phase")
        self.assertAlmostEqual(panel._params.duty_spin.value(), 25.0)
        self.assertEqual(sorted({i.row() for i in
                                 panel.table.selectedIndexes()}), [1],
                         "重建后应该恢复原来的选中行")

    def test_editing_cycles_after_reload_does_not_inject_stale_values(self):
        """只改 Cycles，不能把上一份配置的 Phase/Duty 带进新波形。"""
        page, panel = self.make()
        panel._recipe = self._sine()
        panel._sync_table_from_recipe()
        panel.table.selectRow(1)
        self.app.processEvents()

        panel._recipe = self._square()
        panel._sync_table_from_recipe()
        self.app.processEvents()

        panel._params.cycles_spin.setValue(3)
        self.app.processEvents()
        segment = panel._recipe.segments[1]
        self.assertEqual(segment.mode, "square")
        self.assertEqual(segment.cycles, 3)
        self.assertAlmostEqual(segment.phase_deg, 0.0,
                               msg="旧配置的 -90° 被写进了新波形")
        self.assertAlmostEqual(segment.duty, 0.25,
                               msg="旧配置的 50 % 占空比被写进了新波形")

        # 上传内容也要一致
        panel.build_preview()
        built = panel.built()
        self.assertAlmostEqual(built.recipe.segments[1].phase_deg, 0.0)
        self.assertAlmostEqual(built.recipe.segments[1].duty, 0.25)

    def test_multiple_selected_rows_survive_a_unit_switch(self):
        """切换显示单位不能丢掉多行选中。"""
        from PySide6.QtCore import QItemSelectionModel
        page, panel = self.make()
        panel._recipe = self._sine()
        panel._sync_table_from_recipe()

        model = panel.table.selectionModel()
        flags = (QItemSelectionModel.SelectionFlag.Select
                 | QItemSelectionModel.SelectionFlag.Rows)
        for row in (0, 1):
            model.select(panel.table.model().index(row, 0), flags)
        self.app.processEvents()
        self.assertEqual(
            sorted({i.row() for i in panel.table.selectedIndexes()}), [0, 1])

        panel.unit_box.setCurrentIndex(panel.unit_box.findData("ms"))
        self.app.processEvents()
        self.assertEqual(
            sorted({i.row() for i in panel.table.selectedIndexes()}), [0, 1],
            "切到 ms 后多行选中被缩减了")
        # 数值只是换单位显示
        self.assertAlmostEqual(float(panel.table.item(1, 0).text()), 0.2,
                               places=12)



if __name__ == "__main__":
    unittest.main()
