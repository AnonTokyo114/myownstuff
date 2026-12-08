"""Real-driver regressions for the bare USER reply observed on an AFG3102.

The transport simulates the lab reply; production AFG3102 code performs all
parsing, application and occupancy checks. No real instrument is contacted.
"""

from __future__ import annotations

import unittest
from unittest.mock import Mock

from core.afg3102 import AFG3102, AfgError
from core.afg_waveform import Recipe, Segment, build
from tests.test_afg3102 import FakeResource, FakeTransport


class LegacyUserResource(FakeResource):
    """Slot 1 reports USER; numbered slots 2–4 retain their own identities."""

    ignore_off = False

    def query(self, command):
        result = super().query(command)
        if command.strip().upper() == "*OPC?":
            return "1"
        if command.strip().upper().endswith(":FUNC?") and result == "USER1":
            return "USER"
        return result

    def write(self, command):
        if self.ignore_off and command.strip().upper().endswith(":STAT OFF"):
            self.commands.append(command)
            return
        super().write(command)


def lab_waveform():
    """100 + 300 + 500 + 800 µs, with the screenshot's −1..+1 V range."""
    return build(Recipe(1000, [
        Segment(100e-6, 1.0, 1.0, "hold"),
        Segment(300e-6, mode="square", low_v=0.0, high_v=1.0,
                cycles=1, phase_deg=0.0, duty=0.5),
        Segment(500e-6, mode="sine", low_v=0.0, high_v=1.0,
                cycles=1, phase_deg=-90.0),
        Segment(800e-6, -1.0, -1.0, "hold"),
    ]))


class LegacyUserReplyTests(unittest.TestCase):
    def setUp(self):
        self.resource = LegacyUserResource()
        self.device = AFG3102(FakeTransport(self.resource)).connect()
        self.addCleanup(self.device.close)

    def test_bare_user_reply_is_canonical_slot_one(self):
        for channel in (1, 2):
            with self.subTest(channel=channel):
                self.device.select_user_waveform(channel, 1)
                self.assertEqual(self.device.read_waveform(channel), "USER1")

    def test_numbered_slots_remain_distinct_on_both_channels(self):
        for channel in (1, 2):
            for slot in (2, 3, 4):
                with self.subTest(channel=channel, slot=slot):
                    self.device.select_user_waveform(channel, slot)
                    self.assertEqual(self.device.read_waveform(channel),
                                     f"USER{slot}")

    def test_apply_after_legacy_readback_finishes_without_enabling_output(self):
        for channel in (1, 2):
            with self.subTest(channel=channel):
                self.device.select_user_waveform(channel, 1)
                state = self.device.read_channel_state(channel)
                state.frequency_hz = 1.0 / 0.0017
                state.amplitude_vpp = 2.0
                state.offset_v = 0.0
                actual = self.device.apply_channel(channel, state)
                self.assertEqual(actual.waveform, "USER1")
                self.assertAlmostEqual(actual.frequency_hz, state.frequency_hz,
                                       places=6)
                self.assertEqual(actual.amplitude_vpp, 2.0)
                self.assertEqual(actual.offset_v, 0.0)
                self.assertFalse(actual.output_on)

    def test_legacy_reply_counts_as_slot_one_occupancy(self):
        for channel in (1, 2):
            self.device.select_user_waveform(channel, 1)
        self.assertEqual(self.device.user_slot_holders(1), [1, 2])
        self.assertEqual(self.device.user_slot_holders(2), [])

    def test_reupload_turns_bare_user_holders_off_before_binary_write(self):
        for channel in (1, 2):
            self.device.select_user_waveform(channel, 1)
            self.device.set_output(channel, True)

        def write_binary(_dac):
            self.assertFalse(self.device.read_output(1))
            self.assertFalse(self.device.read_output(2))

        self.device._upload_binary = Mock(side_effect=write_binary)
        self.device.upload_calibrated(lab_waveform(), slot=1, verify=False)
        self.device._upload_binary.assert_called_once()
        self.assertFalse(self.device.read_output(1))
        self.assertFalse(self.device.read_output(2))

    def test_reupload_aborts_when_bare_user_holder_will_not_turn_off(self):
        self.device.select_user_waveform(2, 1)
        self.device.set_output(2, True)
        self.resource.ignore_off = True
        self.addCleanup(setattr, self.resource, "ignore_off", False)
        self.device._upload_binary = Mock()
        with self.assertRaisesRegex(AfgError, "did not turn off"):
            self.device.upload_calibrated(lab_waveform(), slot=1, verify=False)
        self.device._upload_binary.assert_not_called()

    def test_unknown_reply_does_not_get_mapped_to_slot_one(self):
        self.resource.state[1]["func"] = "USERX"
        self.assertEqual(self.device.read_waveform(1), "USERX")
        with self.assertRaises(ValueError):
            self.device.apply_channel(1, self.device.read_channel_state(1))


class LegacyUserGuiTests(unittest.TestCase):
    def test_use_on_channel_applies_lab_waveform_with_legacy_reply(self):
        from PySide6.QtWidgets import QApplication
        from tests import wait_idle
        from ui.pages.afg3102_page import Afg3102Page

        app = QApplication.instance() or QApplication([])
        resource = LegacyUserResource()
        device = AFG3102(FakeTransport(resource)).connect()
        page = Afg3102Page()
        try:
            page.selector._device = device
            panel = page.waveform_panel
            page.apply_built(1, 1, lab_waveform(), panel)
            self.assertTrue(wait_idle())
            app.processEvents()
            self.assertFalse(page._busy)
            self.assertIn("CH1 applied USER1", panel.status.text())
            state = device.read_channel_state(1)
            self.assertAlmostEqual(state.frequency_hz, 588.2352941176471,
                                   places=6)
            self.assertEqual(state.amplitude_vpp, 2.0)
            self.assertEqual(state.offset_v, 0.0)
            self.assertFalse(state.output_on)
            self.assertNotIn("OUTP1:STAT ON", resource.commands)
        finally:
            wait_idle()
            page.cleanup()
            device.close()


if __name__ == "__main__":
    unittest.main()
