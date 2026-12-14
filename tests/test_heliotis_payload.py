"""Decoder regression against the real lab capture.

The fixture is the actual rawIQ payload from the AFG-lab camera: 8 Mono16 planes
of 512x542 for a request of 4 logical burst frames. Its statistics are recorded
in the handoff's analysis.json and are asserted here, because they are exactly
what distinguishes the correct first-block extraction from mixing the two
channel blocks.

If the layout assumption ever changes, these numbers will not match.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from core.heliotis.models import (  # noqa: E402
    CameraError,
    decode_rawiq_blocks,
    legacy_intensity_blocks,
)

CAPTURE = ROOT / "tests" / "fixtures" / "heliotis-payload.npz"

ROWS, COLS = 512, 542
N_FRAMES = 4
N_PLANES = 8


@unittest.skipUnless(CAPTURE.exists(), "capture fixture not present")
class RealCaptureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with np.load(CAPTURE, allow_pickle=False) as archive:
            cls.components = [
                archive[f"component_{index:02d}"]
                for index in range(N_PLANES)
            ]
        cls.blocks = decode_rawiq_blocks(
            cls.components, n_frames=N_FRAMES, height=ROWS, width=COLS)

    def test_capture_shape_and_dtype(self):
        self.assertEqual(len(self.components), N_PLANES)
        for index, component in enumerate(self.components):
            with self.subTest(component=index):
                self.assertEqual(component.dtype, np.uint16)
                self.assertEqual(component.size, ROWS * COLS)

    def test_decodes_to_two_blocks_of_four_frames(self):
        self.assertEqual(self.blocks.shape, (2, N_FRAMES, ROWS, COLS))
        self.assertEqual(self.blocks.dtype, np.int32)

    def test_first_block_is_the_legacy_i_stack(self):
        """Spatial correlation within a block is ~0.91; across is ~0.06."""
        flat = self.blocks.reshape(2, N_FRAMES, -1).astype(np.float64)
        within_first = np.corrcoef(flat[0, 1], flat[0, 2])[0, 1]
        across = np.corrcoef(flat[0, 1], flat[1, 0])[0, 1]
        self.assertGreater(within_first, 0.85)
        self.assertLess(abs(across), 0.2)
        self.assertGreater(within_first - abs(across), 0.6)

    def test_cropped_intensity_matches_the_reference_statistics(self):
        image = legacy_intensity_blocks(self.blocks, pixels=5)
        self.assertEqual(image.shape, (ROWS - 10, COLS))
        self.assertEqual(image.dtype, np.float64)
        self.assertAlmostEqual(float(image.min()), -26.0, places=3)
        self.assertAlmostEqual(float(image.max()), 10.0, places=3)
        self.assertAlmostEqual(float(image.mean()), -0.37473, places=4)
        self.assertAlmostEqual(float(image.std()), 1.65379, places=4)

    def test_mixing_the_blocks_changes_the_measurement(self):
        """Treating all 8 planes as 8 frames gives component 1 - 6.

        That is a different image (uncropped sigma 9.44 vs 2.91), not just a
        shape difference — this is why the layout fix matters.
        """
        correct = legacy_intensity_blocks(self.blocks, pixels=0)
        self.assertAlmostEqual(float(correct.std()), 2.90946, places=4)

        # The wrong extraction: difference frames 1 and -2 across the whole
        # 8-plane stack.
        wrong = (self.blocks[0, 1].astype(np.int32)
                 - self.blocks[1, 2].astype(np.int32)).astype(np.float64)
        self.assertAlmostEqual(float(wrong.std()), 9.44207, places=3)
        self.assertGreater(float(wrong.std()), 3 * float(correct.std()))

    def test_unsigned_subtraction_would_wrap(self):
        """461 of 1000 pixels are negative; uint16 would turn them positive."""
        image = legacy_intensity_blocks(self.blocks, pixels=0)
        negative = int(np.sum(image < 0))
        self.assertGreater(negative, 0)

        unsigned = (self.components[1].reshape(ROWS, COLS)
                    - self.components[2].reshape(ROWS, COLS))
        self.assertLessEqual(int(unsigned.max()), 65535)
        self.assertTrue(np.any(unsigned > 1000),
                        "unsigned difference should contain wrapped values")

    def test_decoder_does_not_modify_the_raw_arrays(self):
        before = [component.copy() for component in self.components]
        decode_rawiq_blocks(self.components, n_frames=N_FRAMES,
                            height=ROWS, width=COLS)
        for original, raw in zip(before, self.components):
            np.testing.assert_array_equal(original, raw)

    def test_wrong_plane_count_is_rejected(self):
        with self.assertRaises(CameraError) as ctx:
            decode_rawiq_blocks(self.components[:6], n_frames=N_FRAMES,
                                height=ROWS, width=COLS)
        self.assertIn("expected", str(ctx.exception))

    def test_wrong_dtype_is_rejected(self):
        bad = [component.astype(np.int32) for component in self.components]
        with self.assertRaises(CameraError) as ctx:
            decode_rawiq_blocks(bad, n_frames=N_FRAMES,
                                height=ROWS, width=COLS)
        self.assertIn("uint16", str(ctx.exception))


class DecoderLayoutTests(unittest.TestCase):
    """Small synthetic checks, independent of the capture."""

    def _components(self, height=4, width=4, n_frames=4):
        components = []
        for index in range(2 * n_frames):
            value = 4 * (index + 1)      # /4 -> index+1
            components.append(np.full((height * width,), value, np.uint16))
        return components

    def test_block_separation(self):
        components = self._components()
        blocks = decode_rawiq_blocks(components, n_frames=4, height=4, width=4)
        self.assertEqual(blocks.shape, (2, 4, 4, 4))
        # block 0 holds decoded planes 1..4, block 1 holds 5..8
        self.assertTrue(np.all(blocks[0, 0] == 1))
        self.assertTrue(np.all(blocks[1, 0] == 5))

    def test_intensity_uses_block_zero_frames_one_and_minus_two(self):
        blocks = np.zeros((2, 4, 8, 8), np.int32)
        blocks[0, 1] = 10
        blocks[0, 2] = 20
        blocks[1, 1] = 1000      # 第二个块不该被用
        image = legacy_intensity_blocks(blocks, pixels=0)
        self.assertTrue(np.all(image == -10.0))

    def test_crop_is_applied_once(self):
        blocks = np.zeros((2, 4, 20, 8), np.int32)
        blocks[0, 1] = 1
        blocks[0, -2] = 0
        image = legacy_intensity_blocks(blocks, pixels=5)
        self.assertEqual(image.shape, (10, 8))


if __name__ == "__main__":
    unittest.main()
