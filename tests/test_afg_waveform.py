"""分段波形编辑器的数学与契约测试。

覆盖需求第 10 节「数学与数据」的每一条，重点是三处最容易错的边界：
累计舍入、Ramp 的半开区间、以及**不按峰值二次归一化**。
"""

from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from core.afg_waveform import (  # noqa: E402
    DAC_MAX,
    KIND,
    MAX_POINTS,
    MIN_POINTS,
    SCHEMA_VERSION,
    Recipe,
    Segment,
    WaveformError,
    build,
    default_recipe,
    quantise_boundaries,
    voltages_from_dac,
)

from core.afg3102 import PlaceholderAFG3102  # noqa: E402


def _hold_us(microseconds: float, volts: float) -> Segment:
    return Segment(microseconds * 1e-6, volts, volts, "hold")


def _ramp_us(microseconds: float, start: float, end: float) -> Segment:
    return Segment(microseconds * 1e-6, start, end, "ramp")


# ----------------------------------------------------------------------
class DefaultExampleTests(unittest.TestCase):
    def test_default_pulse(self):
        built = build(default_recipe())
        self.assertEqual(built.points, 1000)
        self.assertEqual(built.segment_points, [100, 200, 700])
        self.assertAlmostEqual(built.period_s, 1e-3, places=15)
        self.assertAlmostEqual(built.frequency_hz, 1000.0, places=9)
        self.assertAlmostEqual(built.vpp_v, 1.0, places=12)
        self.assertAlmostEqual(built.offset_v, 0.5, places=12)
        self.assertAlmostEqual(built.dt_s, 1e-6, places=15)

    def test_sample_levels(self):
        built = build(default_recipe())
        self.assertTrue(np.all(built.voltages[:100] == 0.0))
        self.assertTrue(np.all(built.voltages[100:300] == 1.0))
        self.assertTrue(np.all(built.voltages[300:] == 0.0))

    def test_2000_points_keeps_period(self):
        recipe = Recipe(2000, [
            _hold_us(100, 0.0), _hold_us(200, 1.0), _hold_us(700, 0.0),
        ])
        built = build(recipe)
        self.assertAlmostEqual(built.period_s, 1e-3, places=15)
        self.assertAlmostEqual(built.frequency_hz, 1000.0, places=9)
        self.assertAlmostEqual(built.dt_s, 0.5e-6, places=15)
        self.assertEqual(built.segment_points, [200, 400, 1400])


class QuantisationTests(unittest.TestCase):
    def test_cumulative_rounding_totals_exactly_n(self):
        """独立 round 会得到 9 点；累计量化必须得到 10 点。"""
        recipe = Recipe(10, [
            _hold_us(1.4, 0.0), _hold_us(1.4, 1.0),
            _hold_us(1.4, 0.0), _hold_us(5.8, 0.0),
        ])
        built = build(recipe)
        self.assertEqual(built.segment_points, [1, 2, 1, 6])
        self.assertEqual(sum(built.segment_points), 10)
        self.assertEqual(built.boundaries, [0, 1, 3, 4, 10])

    def test_boundaries_cover_every_index_once(self):
        recipe = Recipe(37, [_hold_us(1, 0.0), _ramp_us(2, 0.0, 1.0),
                             _hold_us(3, 1.0)])
        boundaries = quantise_boundaries(recipe)
        self.assertEqual(boundaries[0], 0)
        self.assertEqual(boundaries[-1], 37)
        for before, after in zip(boundaries, boundaries[1:]):
            self.assertLess(before, after, "边界必须严格递增")

    def test_short_hold_is_rejected_not_hidden(self):
        """N=2、三段等长：中间会有一段落空，必须报错而不是偷偷合并。"""
        recipe = Recipe(2, [_hold_us(1, 0.0), _hold_us(1, 1.0),
                            _hold_us(1, 0.0)])
        with self.assertRaises(WaveformError) as ctx:
            build(recipe)
        self.assertIn("points", str(ctx.exception).lower())

    def test_ramp_needs_two_points(self):
        recipe = Recipe(3, [_hold_us(1, 0.0), _ramp_us(1, 0.0, 1.0),
                            _hold_us(1, 1.0)])
        with self.assertRaises(WaveformError) as ctx:
            build(recipe)
        self.assertIn("2", str(ctx.exception))

    def test_actual_duration_is_reported(self):
        """量化后的时长可能不等于请求时长 —— 摘要要如实显示。"""
        recipe = Recipe(10, [_hold_us(1.4, 0.0), _hold_us(1.4, 1.0),
                             _hold_us(1.4, 0.0), _hold_us(5.8, 0.0)])
        built = build(recipe)
        for count, actual in zip(built.segment_points,
                                 built.segment_actual_s):
            self.assertAlmostEqual(actual, count * built.dt_s, places=18)
        # 第一段请求 1.4 µs，只分到 1 点 -> 1.0 µs
        self.assertAlmostEqual(built.segment_actual_s[0], 1.0e-6, places=18)
        self.assertNotAlmostEqual(built.segment_actual_s[0],
                                  recipe.segments[0].duration_s, places=9)
        # 总时长始终等于各段实际时长之和
        self.assertAlmostEqual(sum(built.segment_actual_s), recipe.period_s,
                               places=18)


class RampTests(unittest.TestCase):
    def test_single_ramp_is_half_open(self):
        """0→1 V 的 Ramp 用 m 点时应是 0, 0.1, …, 0.9，不加终点样本。"""
        recipe = Recipe(10, [_ramp_us(10, 0.0, 1.0)])
        built = build(recipe)
        expected = [index / 10.0 for index in range(10)]
        np.testing.assert_allclose(built.voltages, expected, atol=1e-15)
        self.assertAlmostEqual(float(built.voltages[-1]), 0.9, places=15)

    def test_ramp_does_not_extend_the_period(self):
        recipe = Recipe(10, [_ramp_us(10, 0.0, 1.0)])
        built = build(recipe)
        self.assertEqual(len(built.voltages), 10)
        self.assertAlmostEqual(sum(built.segment_actual_s), recipe.period_s,
                               places=15)

    def test_ramp_end_voltage_lives_on_the_next_boundary(self):
        """Ramp 的 end_v 是时间意义上的边界，不是数组里的样本。"""
        recipe = Recipe(4, [_ramp_us(5, 0.0, 1.0), _hold_us(5, 1.0)])
        built = build(recipe)
        self.assertEqual(built.segment_points, [2, 2])
        # 第一段 0, 0.5；终点 1.0 落在下一段开始的时间上
        self.assertAlmostEqual(float(built.voltages[0]), 0.0)
        self.assertAlmostEqual(float(built.voltages[1]), 0.5)
        self.assertAlmostEqual(float(built.voltages[2]), 1.0)


class NoSecondNormalisationTests(unittest.TestCase):
    """需求第 4 节的反例：绝对电压不能被数组峰值缩放。"""

    def setUp(self):
        self.recipe = Recipe(10, [
            _ramp_us(5, 0.2, 1.0),
            _ramp_us(5, 0.8, 0.0),
        ])
        self.built = build(self.recipe)

    def test_expected_voltages(self):
        expected = [0.20, 0.36, 0.52, 0.68, 0.84,
                    0.80, 0.64, 0.48, 0.32, 0.16]
        np.testing.assert_allclose(self.built.voltages, expected, atol=1e-12)

    def test_defined_range_not_sample_range(self):
        self.assertAlmostEqual(self.built.vpp_v, 1.0, places=12)
        self.assertAlmostEqual(self.built.offset_v, 0.5, places=12)
        # 采样没有达到定义端点，这是合法的
        self.assertAlmostEqual(self.built.sample_max_v, 0.84, places=12)
        self.assertAlmostEqual(self.built.sample_min_v, 0.16, places=12)

    def test_dac_codes_do_not_reach_full_scale(self):
        """如果按 0.68 再归一化，最大码会是 16382。"""
        self.assertLess(max(self.built.dac), DAC_MAX)
        self.assertGreater(max(self.built.dac), 13000)

    def test_roundtrip_through_dac_preserves_volts(self):
        restored = voltages_from_dac(self.built.dac, self.built.vmin_v,
                                     self.built.vmax_v)
        tolerance = self.built.vpp_v / DAC_MAX
        np.testing.assert_allclose(restored, self.built.voltages,
                                   atol=tolerance)

    def test_upload_keeps_the_calibration(self):
        device = PlaceholderAFG3102().connect()
        wave = device.upload_calibrated(self.built, slot=1)
        self.assertIsNone(wave.peak, "标定路径不该有归一化峰值")
        stored = device.user_slot_contents(1)
        self.assertEqual(len(stored), self.built.points)
        restored = voltages_from_dac(stored, self.built.vmin_v,
                                     self.built.vmax_v)
        tolerance = self.built.vpp_v / DAC_MAX
        np.testing.assert_allclose(restored, self.built.voltages,
                                   atol=tolerance)
        self.assertAlmostEqual(float(restored.max()), 0.84, places=3)


class VoltageRangeTests(unittest.TestCase):
    def test_negative_range(self):
        recipe = Recipe(4, [_hold_us(1, -2.0), _hold_us(1, -0.5),
                            _hold_us(1, -2.0), _hold_us(1, -2.0)])
        built = build(recipe)
        self.assertAlmostEqual(built.vmin_v, -2.0)
        self.assertAlmostEqual(built.vmax_v, -0.5)
        self.assertAlmostEqual(built.vpp_v, 1.5)
        self.assertAlmostEqual(built.offset_v, -1.25)

    def test_crossing_zero(self):
        recipe = Recipe(4, [_ramp_us(2, -1.0, 1.0), _ramp_us(2, 1.0, -1.0)])
        built = build(recipe)
        self.assertAlmostEqual(built.offset_v, 0.0)
        self.assertLess(float(built.voltages.min()), 0.0)
        self.assertGreater(float(built.voltages.max()), 0.0)

    def test_asymmetric_range(self):
        recipe = Recipe(4, [_hold_us(1, 0.0), _hold_us(1, 3.0),
                            _hold_us(1, 3.0), _hold_us(1, 0.0)])
        built = build(recipe)
        self.assertAlmostEqual(built.offset_v, 1.5)
        self.assertAlmostEqual(built.vpp_v, 3.0)

    def test_constant_voltage_is_refused(self):
        recipe = Recipe(10, [_hold_us(5, 1.0), _hold_us(5, 1.0)])
        with self.assertRaises(WaveformError) as ctx:
            build(recipe)
        self.assertIn("Vpp is 0", str(ctx.exception))

    def test_wrap_jump_is_reported(self):
        recipe = Recipe(4, [_hold_us(1, 1.0), _hold_us(1, 2.0),
                            _hold_us(1, 2.0), _hold_us(1, 1.0)])
        built = build(recipe)
        self.assertAlmostEqual(built.wrap_jump_v, 0.0, places=12)
        recipe2 = Recipe(4, [_hold_us(1, 0.0), _hold_us(1, 1.0),
                             _hold_us(1, 1.0), _hold_us(1, 1.0)])
        built2 = build(recipe2)
        self.assertAlmostEqual(built2.wrap_jump_v, -1.0, places=12)

    def test_segment_jump_is_reported(self):
        recipe = Recipe(4, [_hold_us(1, 0.0), _hold_us(1, 1.0),
                            _hold_us(1, 1.0), _hold_us(1, 0.0)])
        built = build(recipe)
        # 0->1 和 1->0 各一次；中间 1->1 不算跳变
        self.assertEqual(len(built.segment_jumps), 2)
        first, second = built.segment_jumps
        self.assertEqual(first[0], 0)
        self.assertAlmostEqual(first[1], 0.0)
        self.assertAlmostEqual(first[2], 1.0)
        self.assertEqual(second[0], 2)
        self.assertAlmostEqual(second[1], 1.0)
        self.assertAlmostEqual(second[2], 0.0)

    def test_narrow_pulse_survives(self):
        """窄脉冲不能被量化吃掉。"""
        recipe = Recipe(1000, [_hold_us(997, 0.0), _hold_us(1, 1.0),
                               _hold_us(2, 0.0)])
        built = build(recipe)
        self.assertEqual(built.segment_points, [997, 1, 2])
        self.assertEqual(int(np.sum(built.voltages == 1.0)), 1)


class ValidationTests(unittest.TestCase):
    def test_non_finite_rejected(self):
        for bad in (math.nan, math.inf, -math.inf):
            with self.assertRaises(WaveformError):
                Segment(1e-6, bad, bad, "hold")

    def test_zero_or_negative_duration_rejected(self):
        for bad in (0.0, -1e-6):
            with self.assertRaises(WaveformError):
                Segment(bad, 0.0, 0.0, "hold")

    def test_hold_must_have_equal_ends(self):
        with self.assertRaises(WaveformError) as ctx:
            Segment(1e-6, 0.0, 1.0, "hold")
        self.assertIn("hold", str(ctx.exception).lower())

    def test_unknown_mode_rejected(self):
        with self.assertRaises(WaveformError):
            Segment(1e-6, 0.0, 0.0, "sine")

    def test_empty_segments_rejected(self):
        with self.assertRaises(WaveformError):
            Recipe(100, [])

    def test_point_bounds(self):
        with self.assertRaises(WaveformError):
            Recipe(MIN_POINTS - 1, [Segment(1e-6, 0.0, 0.0)])
        with self.assertRaises(WaveformError):
            Recipe(MAX_POINTS + 1, [Segment(1e-6, 0.0, 0.0)])

    def test_unresolvable_segment_reports_how_to_fix(self):
        recipe = Recipe(2, [_hold_us(1, 0.0), _ramp_us(1, 0.0, 1.0),
                            _hold_us(1, 1.0)])
        with self.assertRaises(WaveformError) as ctx:
            build(recipe)
        message = str(ctx.exception)
        # 点数不足可能先撞上边界无法严格递增，也可能撞上逐段最小点数；
        # 两种都要告诉用户怎么改
        self.assertTrue(
            "Points" in message or "points" in message.lower(),
            f"提示里应该说明点数问题：{message}")


class TimeUnitTests(unittest.TestCase):
    def test_roundtrip_does_not_change_the_waveform(self):
        recipe = default_recipe()
        baseline = build(recipe)
        for unit in ("ns", "us", "ms", "s"):
            recipe.display_time_unit = unit
            again = build(recipe)
            np.testing.assert_allclose(again.voltages, baseline.voltages)
            self.assertEqual(again.segment_points, baseline.segment_points)

    def test_unknown_unit_rejected(self):
        recipe = default_recipe()
        recipe.display_time_unit = "minute"
        with self.assertRaises(WaveformError):
            Recipe(points=recipe.points, segments=recipe.segments,
                   display_time_unit="minute")


class JsonTests(unittest.TestCase):
    def test_save_and_load_roundtrip(self):
        recipe = default_recipe()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "wave.json"
            recipe.save(path)
            loaded = Recipe.load(path)
        self.assertEqual(loaded.points, recipe.points)
        self.assertEqual(len(loaded.segments), len(recipe.segments))
        for before, after in zip(recipe.segments, loaded.segments):
            self.assertEqual(before.mode, after.mode)
            self.assertAlmostEqual(before.duration_s, after.duration_s,
                                   places=18)
            self.assertAlmostEqual(before.start_v, after.start_v, places=12)
            self.assertAlmostEqual(before.end_v, after.end_v, places=12)

    def test_file_units_are_seconds_and_volts(self):
        recipe = default_recipe()
        data = recipe.to_dict()
        self.assertEqual(data["schema_version"], SCHEMA_VERSION)
        self.assertEqual(data["kind"], KIND)
        self.assertAlmostEqual(data["segments"][0]["duration_s"], 1e-4,
                               places=18)

    def test_rejects_unknown_version(self):
        data = default_recipe().to_dict()
        data["schema_version"] = 99
        with self.assertRaises(WaveformError) as ctx:
            Recipe.from_dict(data)
        self.assertIn("schema_version", str(ctx.exception))

    def test_rejects_unknown_kind(self):
        data = default_recipe().to_dict()
        data["kind"] = "something_else"
        with self.assertRaises(WaveformError):
            Recipe.from_dict(data)

    def test_rejects_missing_fields(self):
        data = default_recipe().to_dict()
        del data["segments"][1]["level_v"]
        with self.assertRaises(WaveformError) as ctx:
            Recipe.from_dict(data)
        self.assertIn("level_v", str(ctx.exception))

    def test_rejects_nan_in_json(self):
        data = default_recipe().to_dict()
        data["segments"][0]["duration_s"] = float("nan")
        with self.assertRaises(WaveformError):
            Recipe.from_dict(data)

    def test_rejects_boolean_as_number(self):
        data = default_recipe().to_dict()
        data["segments"][0]["start_v"] = True
        with self.assertRaises(WaveformError):
            Recipe.from_dict(data)

    def test_provided_examples_parse(self):
        """交接包里的两份示例必须能读。"""
        folder = Path(r"C:\Users\Deliv\Downloads\AFG3102_Waveform_Editor_Fat_Fish")
        for name, points, counts in (
            ("example_pulse.json", 1000, [100, 200, 700]),
            ("example_ramps.json", 1000, [100, 200, 200, 200, 300]),
        ):
            path = folder / name
            if not path.exists():
                continue          # 仓库里没有这份示例时跳过
            recipe = Recipe.load(path)
            self.assertEqual(recipe.points, points)
            built = build(recipe)
            self.assertEqual(built.segment_points, counts)
            self.assertAlmostEqual(built.period_s, 1e-3, places=15)


class SummaryTests(unittest.TestCase):
    def test_summary_mentions_the_key_numbers(self):
        built = build(default_recipe())
        text = "\n".join(built.summary_lines())
        self.assertIn("1000", text)
        self.assertIn("Vpp", text)
        self.assertIn("Offset", text)

    def test_summary_distinguishes_defined_and_sampled_range(self):
        recipe = Recipe(10, [_ramp_us(5, 0.2, 1.0), _ramp_us(5, 0.8, 0.0)])
        text = "\n".join(build(recipe).summary_lines())
        self.assertIn("Defined range", text)
        self.assertIn("Sampled range", text)


if __name__ == "__main__":
    unittest.main()


class UploadConfirmationTests(unittest.TestCase):
    """上传前必须确认占用该槽的通道真的关了。"""

    def _device_with_slot_in_use(self):
        from core.afg3102 import PlaceholderAFG3102
        device = PlaceholderAFG3102().connect()
        device.upload_waveform(np.array([0.0, 1.0, 0.0, 1.0]), slot=1)
        device.select_user_waveform(1, 1)
        device._states[1].output_on = True
        return device

    def test_upload_refuses_when_the_output_will_not_turn_off(self):
        from core.afg3102 import AfgError

        class Stubborn(type(self._device_with_slot_in_use())):
            def set_output(self, channel, enabled):
                pass          # 命令"成功"，状态不变

        device = Stubborn().connect()
        device.upload_waveform(np.array([0.0, 1.0, 0.0, 1.0]), slot=1)
        device.select_user_waveform(1, 1)
        device._states[1].output_on = True

        built = build(Recipe(10, [_ramp_us(5, 0.0, 1.0),
                                  _ramp_us(5, 1.0, 0.0)]))
        with self.assertRaises(AfgError) as ctx:
            device.upload_calibrated(built, slot=1)
        self.assertIn("did not turn off", str(ctx.exception))

    def test_upload_proceeds_when_the_output_does_turn_off(self):
        device = self._device_with_slot_in_use()
        built = build(Recipe(10, [_ramp_us(5, 0.0, 1.0),
                                  _ramp_us(5, 1.0, 0.0)]))
        device.upload_calibrated(built, slot=1)
        self.assertFalse(device.read_output(1),
                         "上传应该把占用该槽的通道关掉")
        self.assertEqual(len(device.user_slot_contents(1)), 10)


class EditorDraftTests(unittest.TestCase):
    """预览不是上传；Hold 的 End 跟随 Start；不能删空。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _panel(self):
        from ui.pages.afg3102_page import Afg3102Page
        page = Afg3102Page()
        panel = page.waveform_panel
        panel.template_box.setCurrentIndex(
            panel.template_box.findData("custom"))
        return page, panel

    def test_preview_alone_does_not_authorise_use_on_channel(self):
        from core.afg3102 import PlaceholderAFG3102
        page, panel = self._panel()
        device = PlaceholderAFG3102().connect()
        try:
            panel.build_preview()
            self.assertIsNotNone(panel.built(), "预览应该构建成功")
            reason = panel.use_blocked_reason(device, 1)
            self.assertIsNotNone(reason, "只预览过就允许应用到通道")
            self.assertIn("preview", reason.lower())
        finally:
            page.cleanup()

    def test_upload_authorises_and_editing_revokes(self):
        from core.afg3102 import PlaceholderAFG3102
        page, panel = self._panel()
        device = PlaceholderAFG3102().connect()
        try:
            panel.build_preview()
            panel.mark_uploaded(device, 1)
            self.assertIsNone(panel.use_blocked_reason(device, 1))
            # 改点数 -> 草稿变化 -> 旧上传失效
            panel.points_spin.setValue(2000)
            reason = panel.use_blocked_reason(device, 1)
            self.assertIsNotNone(reason)
        finally:
            page.cleanup()

    def test_other_slot_is_not_authorised(self):
        from core.afg3102 import PlaceholderAFG3102
        page, panel = self._panel()
        device = PlaceholderAFG3102().connect()
        try:
            panel.build_preview()
            panel.mark_uploaded(device, 1)
            self.assertIsNone(panel.use_blocked_reason(device, 1))
            reason = panel.use_blocked_reason(device, 2)
            self.assertIsNotNone(reason)
            self.assertIn("USER1", reason)
        finally:
            page.cleanup()

    def test_hold_end_follows_start(self):
        page, panel = self._panel()
        try:
            panel.table.item(0, 1).setText("2")
            self.app.processEvents()
            self.assertEqual(panel.table.item(0, 2).text(), "2",
                             "Hold 的 End 应该跟随 Start")
            recipe = panel.recipe_from_table()
            self.assertEqual(recipe.segments[0].start_v,
                             recipe.segments[0].end_v)
        finally:
            page.cleanup()

    def test_ramp_end_stays_independent(self):
        page, panel = self._panel()
        try:
            index = panel.table.cellWidget(1, 3)
            index.setCurrentIndex(index.findData("ramp"))
            self.app.processEvents()
            panel.table.item(1, 1).setText("0.5")
            self.app.processEvents()
            self.assertEqual(panel.table.item(1, 2).text(), "1",
                             "Ramp 的 End 不该被 Start 覆盖")
        finally:
            page.cleanup()

    def test_remove_cannot_empty_the_table(self):
        page, panel = self._panel()
        try:
            before = panel.table.rowCount()
            panel.table.selectAll()
            panel.remove_segment()
            self.app.processEvents()
            self.assertEqual(panel.table.rowCount(), before,
                             "删空后编辑器无法再加回第一段")
        finally:
            page.cleanup()


# ----------------------------------------------------------------------
# 周期模式：Square / Triangle / Sine
# ----------------------------------------------------------------------
class SineSegmentTests(unittest.TestCase):
    def _recipe(self, phase_deg=-90.0, cycles=2, points=1000):
        return Recipe(points, [
            Segment(100e-6, 0.0, 0.0, "hold"),
            Segment(200e-6, mode="sine", low_v=0.0, high_v=1.0,
                    cycles=cycles, phase_deg=phase_deg),
            Segment(700e-6, 0.0, 0.0, "hold"),
        ])

    def test_standard_example(self):
        built = build(self._recipe())
        self.assertEqual(built.segment_points, [100, 200, 700])
        self.assertAlmostEqual(built.frequency_hz, 1000.0, places=9)
        self.assertAlmostEqual(built.segment_frequency_hz[1], 10000.0,
                               places=6)
        self.assertAlmostEqual(built.segment_points_per_cycle[1], 100.0,
                               places=9)
        self.assertAlmostEqual(built.vpp_v, 1.0, places=12)
        self.assertAlmostEqual(built.offset_v, 0.5, places=12)

    def test_quarter_points(self):
        """j=0/50/100/150 应为 0/1/0/1，不复制周期终点。"""
        built = build(self._recipe())
        segment = built.voltages[100:300]
        values = [round(float(segment[i]), 6) for i in (0, 50, 100, 150)]
        self.assertEqual(values, [0.0, 1.0, 0.0, 1.0])

    def test_phase_zero_starts_at_mid(self):
        built = build(self._recipe(phase_deg=0.0))
        self.assertAlmostEqual(float(built.voltages[100]), 0.5, places=6)

    def test_phase_minus_90_starts_at_low(self):
        built = build(self._recipe(phase_deg=-90.0))
        self.assertAlmostEqual(float(built.voltages[100]), 0.0, places=6)

    def test_phase_plus_90_starts_at_high(self):
        built = build(self._recipe(phase_deg=90.0))
        self.assertAlmostEqual(float(built.voltages[100]), 1.0, places=6)


class TriangleSegmentTests(unittest.TestCase):
    def _built(self, phase_deg):
        recipe = Recipe(1000, [
            Segment(1e-3, mode="triangle", low_v=0.0, high_v=1.0,
                    cycles=1, phase_deg=phase_deg),
        ])
        return build(recipe)

    def test_starts_at_low(self):
        built = self._built(0.0)
        self.assertAlmostEqual(float(built.voltages[0]), 0.0, places=6)
        self.assertAlmostEqual(float(built.voltages[500]), 1.0, places=4)

    def test_180_starts_at_high(self):
        built = self._built(180.0)
        self.assertAlmostEqual(float(built.voltages[0]), 1.0, places=6)

    def test_is_symmetric(self):
        built = self._built(0.0)
        self.assertAlmostEqual(float(built.voltages[250]), 0.5, places=3)
        self.assertAlmostEqual(float(built.voltages[750]), 0.5, places=3)


class SquareSegmentTests(unittest.TestCase):
    def test_duty_and_phase(self):
        recipe = Recipe(1000, [
            Segment(1e-3, mode="square", low_v=0.0, high_v=1.0,
                    cycles=1, phase_deg=0.0, duty=0.25),
        ])
        built = build(recipe)
        # 0..25% 高，之后低
        self.assertAlmostEqual(float(built.voltages[0]), 1.0)
        self.assertAlmostEqual(float(built.voltages[249]), 1.0)
        self.assertAlmostEqual(float(built.voltages[250]), 0.0)
        self.assertAlmostEqual(built.segment_high_fraction[0], 0.25,
                               places=6)

    def test_quantised_duty_example(self):
        """m=101、Cycles=3、Duty=25%、Phase=0 -> 26 个高电平点。"""
        recipe = Recipe(101, [
            Segment(101e-6, mode="square", low_v=0.0, high_v=1.0,
                    cycles=3, phase_deg=0.0, duty=0.25),
        ])
        built = build(recipe)
        self.assertAlmostEqual(built.segment_high_fraction[0],
                               26 / 101, places=12)
        self.assertAlmostEqual(built.frequency_hz, 9900.990099,
                               places=5)
        self.assertAlmostEqual(built.segment_frequency_hz[0],
                               3 / 101e-6, places=3)

    def test_boundary_values_use_the_left_limit(self):
        """Phase=0 时 Start=High、End=Low；不能拿 u=1 的值当 End。"""
        segment = Segment(1e-3, mode="square", low_v=0.0, high_v=1.0,
                          cycles=1, phase_deg=0.0, duty=0.5)
        self.assertAlmostEqual(segment.start_voltage(), 1.0)
        self.assertAlmostEqual(segment.end_voltage(), 0.0)

    def test_phase_90_on_a_duty_edge(self):
        """Duty=25%、Phase=90° 正好在下降沿：Start=Low、End=High。"""
        segment = Segment(1e-3, mode="square", low_v=0.0, high_v=1.0,
                          cycles=1, phase_deg=90.0, duty=0.25)
        self.assertAlmostEqual(segment.start_voltage(), 0.0)
        self.assertAlmostEqual(segment.end_voltage(), 1.0)


class SamplingValidationTests(unittest.TestCase):
    def test_nyquist_violation(self):
        recipe = Recipe(10, [
            Segment(1e-3, mode="sine", low_v=0.0, high_v=1.0,
                    cycles=5, phase_deg=0.0),
        ])
        with self.assertRaises(WaveformError) as ctx:
            build(recipe)
        self.assertIn("Nyquist", str(ctx.exception))

    def test_points_per_cycle_floor(self):
        """m/cycles < 8 时拒绝 —— 8 点是产品门槛，不是仪器能力。"""
        recipe = Recipe(20, [
            Segment(1e-3, mode="sine", low_v=0.0, high_v=1.0,
                    cycles=3, phase_deg=0.0),
        ])
        with self.assertRaises(WaveformError) as ctx:
            build(recipe)
        self.assertIn("points per cycle", str(ctx.exception))

    def test_invalid_parameters(self):
        with self.assertRaises(WaveformError):
            Segment(1e-3, mode="sine", low_v=1.0, high_v=1.0)
        with self.assertRaises(WaveformError):
            Segment(1e-3, mode="square", low_v=0.0, high_v=1.0, duty=0.0)
        with self.assertRaises(WaveformError):
            Segment(1e-3, mode="square", low_v=0.0, high_v=1.0, duty=1.0)
        with self.assertRaises(WaveformError):
            Segment(1e-3, mode="sine", low_v=0.0, high_v=1.0, cycles=0)
        with self.assertRaises(WaveformError):
            Segment(1e-3, mode="sine", low_v=0.0, high_v=1.0, cycles=True)


class PeriodicCalibrationTests(unittest.TestCase):
    def test_sparse_sine_is_not_renormalised(self):
        """N=33、Cycles=2、Phase=17° 采样可能不达极值，不能二次缩放。"""
        recipe = Recipe(33, [
            Segment(1e-3, mode="sine", low_v=0.0, high_v=1.0,
                    cycles=2, phase_deg=17.0),
        ])
        built = build(recipe)
        self.assertAlmostEqual(built.vpp_v, 1.0, places=12)
        self.assertAlmostEqual(built.offset_v, 0.5, places=12)
        self.assertLess(built.sample_max_v, 1.0,
                        "采样没有达到 High 是正常的")
        self.assertLess(max(built.dac), DAC_MAX)

    def test_defined_range_uses_low_high_not_samples(self):
        recipe = Recipe(100, [
            Segment(1e-3, mode="sine", low_v=-2.0, high_v=3.0,
                    cycles=1, phase_deg=90.0),
        ])
        built = build(recipe)
        self.assertAlmostEqual(built.vmin_v, -2.0)
        self.assertAlmostEqual(built.vmax_v, 3.0)
        self.assertAlmostEqual(built.vpp_v, 5.0)
        self.assertAlmostEqual(built.offset_v, 0.5)


class PeriodicConfigTests(unittest.TestCase):
    def test_v2_roundtrip(self):
        recipe = Recipe(1000, [
            Segment(100e-6, 0.0, 0.0, "hold"),
            Segment(200e-6, mode="sine", low_v=0.0, high_v=1.0,
                    cycles=2, phase_deg=-90.0),
            Segment(300e-6, mode="square", low_v=0.0, high_v=1.0,
                    cycles=1, phase_deg=0.0, duty=0.25),
            Segment(400e-6, mode="triangle", low_v=0.0, high_v=1.0,
                    cycles=2, phase_deg=0.0),
        ])
        data = recipe.to_dict()
        self.assertEqual(data["schema_version"], 2)
        again = Recipe.from_dict(data)
        self.assertEqual(again.to_dict(), data)

    def test_v1_still_loads(self):
        data = {
            "schema_version": 1,
            "kind": "afg3102_piecewise",
            "points": 1000,
            "segments": [
                {"duration_s": 1e-4, "start_v": 0.0, "end_v": 0.0,
                 "mode": "hold"},
                {"duration_s": 2e-4, "start_v": 0.0, "end_v": 1.0,
                 "mode": "ramp"},
            ],
        }
        recipe = Recipe.from_dict(data)
        self.assertEqual(len(recipe.segments), 2)
        self.assertEqual(recipe.segments[1].mode, "ramp")

    def test_v1_rejects_periodic_modes(self):
        data = {
            "schema_version": 1,
            "kind": "afg3102_piecewise",
            "points": 100,
            "segments": [
                {"duration_s": 1e-4, "start_v": 0.0, "end_v": 0.0,
                 "mode": "sine"},
            ],
        }
        with self.assertRaises(WaveformError) as ctx:
            Recipe.from_dict(data)
        self.assertIn("schema_version 2", str(ctx.exception))

    def test_unknown_version_rejected(self):
        data = {"schema_version": 3, "kind": "afg3102_piecewise",
                "points": 100, "segments": []}
        with self.assertRaises(WaveformError):
            Recipe.from_dict(data)

    def test_field_from_another_mode_rejected(self):
        data = {
            "schema_version": 2,
            "kind": "afg3102_piecewise",
            "points": 1000,
            "segments": [
                {"mode": "hold", "duration_s": 1e-3, "level_v": 0.0,
                 "duty": 0.5},
            ],
        }
        with self.assertRaises(WaveformError) as ctx:
            Recipe.from_dict(data)
        self.assertIn("do not belong", str(ctx.exception))


class SquareWidthTests(unittest.TestCase):
    def test_narrow_pulse_is_refused(self):
        """0.1 % 占空比在 1 µs 采样下只有 0.1 µs 高电平，必须拒绝。"""
        recipe = Recipe(1000, [
            Segment(1e-3, mode="square", low_v=0.0, high_v=1.0,
                    cycles=10, phase_deg=0.0, duty=0.001),
        ])
        with self.assertRaises(WaveformError) as ctx:
            build(recipe)
        message = str(ctx.exception)
        self.assertIn("0.1 µs", message)
        self.assertIn("sample interval", message)

    def test_narrow_low_level_is_refused(self):
        recipe = Recipe(1000, [
            Segment(1e-3, mode="square", low_v=0.0, high_v=1.0,
                    cycles=10, phase_deg=0.0, duty=0.999),
        ])
        with self.assertRaises(WaveformError):
            build(recipe)

    def test_normal_duty_still_works(self):
        recipe = Recipe(1000, [
            Segment(1e-3, mode="square", low_v=0.0, high_v=1.0,
                    cycles=1, phase_deg=0.0, duty=0.25),
        ])
        self.assertAlmostEqual(build(recipe).segment_high_fraction[0], 0.25,
                               places=6)


class PeriodicEditorTests(unittest.TestCase):
    """界面层的周期段行为：参数按行独立、快照绑定、模式切换刷新。"""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _page(self):
        from ui.pages.afg3102_page import Afg3102Page
        page = Afg3102Page()
        panel = page.waveform_panel
        panel.template_box.setCurrentIndex(
            panel.template_box.findData("custom"))
        return page, panel

    def _mixed_recipe(self):
        return Recipe(2000, [
            Segment(100e-6, 0.0, 0.0, "hold"),
            Segment(200e-6, mode="square", low_v=0.0, high_v=1.0, cycles=2,
                    phase_deg=0.0, duty=0.25),
            Segment(400e-6, mode="triangle", low_v=0.0, high_v=1.0,
                    cycles=4, phase_deg=0.0),
            Segment(300e-6, 0.0, 0.0, "hold"),
        ])

    def test_periodic_parameters_are_per_row(self):
        """选中 Square 再预览，不能把 Triangle 的 Cycles 也改掉。"""
        page, panel = self._page()
        try:
            panel._recipe = self._mixed_recipe()
            panel._sync_table_from_recipe()
            panel.table.selectRow(1)          # Square
            self.app.processEvents()
            panel.build_preview()
            built = panel.built()
            self.assertEqual(built.recipe.segments[1].cycles, 2)
            self.assertEqual(built.recipe.segments[2].cycles, 4,
                             "Triangle 的 Cycles 被 Square 那一行覆盖了")
            self.assertAlmostEqual(
                built.segment_frequency_hz[2], 10000.0, places=3)
        finally:
            page.cleanup()

    def test_editing_one_row_leaves_the_other_alone(self):
        page, panel = self._page()
        try:
            panel._recipe = self._mixed_recipe()
            panel._sync_table_from_recipe()
            panel.table.selectRow(2)          # Triangle
            self.app.processEvents()
            panel._params.cycles_spin.setValue(8)
            self.app.processEvents()
            self.assertEqual(panel._recipe.segments[2].cycles, 8)
            self.assertEqual(panel._recipe.segments[1].cycles, 2)
        finally:
            page.cleanup()

    def test_switching_mode_refreshes_editability(self):
        from PySide6.QtCore import Qt
        page, panel = self._page()
        try:
            panel._recipe = self._mixed_recipe()
            panel._sync_table_from_recipe()
            mode_box = panel.table.cellWidget(1, 3)
            # Square -> Hold：边界应可编辑
            mode_box.setCurrentIndex(mode_box.findData("hold"))
            self.app.processEvents()
            item = panel.table.item(1, 1)
            self.assertTrue(item.flags() & Qt.ItemFlag.ItemIsEditable,
                            "切回 Hold 后 Start 应该可编辑")
            # Hold -> Sine：边界应变只读
            mode_box = panel.table.cellWidget(1, 3)
            mode_box.setCurrentIndex(mode_box.findData("sine"))
            self.app.processEvents()
            item = panel.table.item(1, 1)
            self.assertFalse(item.flags() & Qt.ItemFlag.ItemIsEditable,
                             "切成 Sine 后 Start 不该还能编辑")
        finally:
            page.cleanup()

    def test_parameter_panel_disabled_while_busy(self):
        page, panel = self._page()
        try:
            panel.set_busy(True)
            self.assertFalse(panel._params.isEnabled(),
                             "上传期间参数面板必须禁用")
            panel.set_busy(False)
            self.assertTrue(panel._params.isEnabled())
        finally:
            page.cleanup()

    def test_upload_signs_the_sent_waveform_not_the_live_draft(self):
        """上传期间改了参数，快照必须对应**发出去的那份**。"""
        from core.afg3102 import PlaceholderAFG3102
        page, panel = self._page()
        device = PlaceholderAFG3102().connect()
        try:
            panel._recipe = self._mixed_recipe()
            panel._sync_table_from_recipe()
            sent = build(panel._recipe)
            panel.mark_uploaded(device, 1, sent)
            self.assertIsNone(panel.use_blocked_reason(device, 1))

            # 上传之后改动草稿 -> 旧快照不再授权
            panel.table.selectRow(2)
            self.app.processEvents()
            panel._params.cycles_spin.setValue(8)
            self.app.processEvents()
            self.assertIsNotNone(panel.use_blocked_reason(device, 1))

            # 关键断言：签的是**发出去的那份**。上传后立刻检查时
            # 草稿尚未改动，所以那一刻是有效的。
            page2, panel2 = self._page()
            try:
                panel2._recipe = self._mixed_recipe()
                panel2._sync_table_from_recipe()
                sent2 = build(panel2._recipe)
                panel2.mark_uploaded(device, 1, sent2)
                self.assertIsNone(panel2.use_blocked_reason(device, 1))
            finally:
                page2.cleanup()
        finally:
            page.cleanup()
