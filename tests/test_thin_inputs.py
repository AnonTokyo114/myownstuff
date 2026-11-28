"""口径列的解析：空 = 不限，非法 = 错误（不能退化成不限）。

这条路径出过一次真问题：把 Diameter 填成 abc 时，同步函数把半口径
清空，模型读到 None 就当成无限口径，本该被挡的边缘光线被放行，
摘要还正常显示。空和非法必须是两种不同结果。
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("QT_API", "pyside6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtWidgets import QApplication
    HAVE_QT = True
except ImportError:                     # pragma: no cover
    QApplication = None                 # type: ignore[assignment]
    HAVE_QT = False


@unittest.skipUnless(HAVE_QT, "PySide6 not available")
class TestParseOptionalPositive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        from ui.pages.ray_thin_page import parse_optional_positive
        cls.parse = staticmethod(parse_optional_positive)

    def test_blank_means_unlimited(self):
        for raw in ("", "   ", "\t"):
            with self.subTest(raw=raw):
                self.assertIsNone(self.parse(raw))

    def test_valid_positive_numbers(self):
        for raw, want in (("1", 1.0), ("12.5", 12.5), ("0.5", 0.5),
                          (" 25 ", 25.0), ("1e2", 100.0)):
            with self.subTest(raw=raw):
                self.assertAlmostEqual(self.parse(raw), want)

    def test_invalid_text_raises_instead_of_becoming_unlimited(self):
        for raw in ("abc", "1..2", "--3", "1,5"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    self.parse(raw)

    def test_non_positive_and_non_finite_raise(self):
        for raw in ("0", "-1", "-0.5", "inf", "nan", "1e309"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    self.parse(raw)


@unittest.skipUnless(HAVE_QT, "PySide6 not available")
class TestDiameterSyncInPage(unittest.TestCase):
    """界面上的双向同步：非法输入不能放宽口径。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _page(self):
        from ui.pages.ray_thin_page import ThinLensPage
        page = ThinLensPage()
        page.show()
        self.app.processEvents()
        return page

    def test_default_is_consistent(self):
        page = self._page()
        try:
            self.assertAlmostEqual(
                float(page.table.item(0, 3).text()), 12.5, places=12)
            self.assertAlmostEqual(
                float(page.table.item(0, 4).text()), 25.0, places=12)
        finally:
            page.cleanup()

    def test_diameter_drives_semi(self):
        page = self._page()
        try:
            page.table.item(0, 4).setText("10")
            self.app.processEvents()
            self.assertAlmostEqual(
                float(page.table.item(0, 3).text()), 5.0, places=12)
        finally:
            page.cleanup()

    def test_invalid_diameter_keeps_previous_aperture(self):
        """关键回归：abc 不能把半口径变成空（= 不限）。"""
        page = self._page()
        try:
            page.table.item(0, 4).setText("2")
            self.app.processEvents()
            self.assertAlmostEqual(
                float(page.table.item(0, 3).text()), 1.0, places=12)

            page.table.item(0, 4).setText("abc")
            self.app.processEvents()
            self.assertAlmostEqual(
                float(page.table.item(0, 3).text()), 1.0, places=12,
                msg="非法直径不应清空半口径")
            self.assertIn("Cannot compute", page.summary.text())
        finally:
            page.cleanup()

    def test_invalid_semi_keeps_previous_diameter(self):
        page = self._page()
        try:
            page.table.item(0, 3).setText("5")
            self.app.processEvents()
            self.assertAlmostEqual(
                float(page.table.item(0, 4).text()), 10.0, places=12)

            page.table.item(0, 3).setText("oops")
            self.app.processEvents()
            self.assertAlmostEqual(
                float(page.table.item(0, 4).text()), 10.0, places=12)
            self.assertIn("Cannot compute", page.summary.text())
        finally:
            page.cleanup()

    def test_multi_digit_inputs_round_trip(self):
        """无论从哪一列输入，另一列都要能精确还原到同一对数值。"""
        cases = [
            (4, "25.12345"),
            (3, "12.34567"),
            (4, "24.9999"),
            (4, "25.4"),
            (3, "0.000123456"),
            (4, "1.23456789"),
        ]
        for column, value in cases:
            with self.subTest(column=column, value=value):
                page = self._page()
                try:
                    page.table.item(0, column).setText(value)
                    self.app.processEvents()

                    semi_text = page.table.item(0, 3).text()
                    diam_text = page.table.item(0, 4).text()
                    semi = float(semi_text) if semi_text else None
                    diam = float(diam_text) if diam_text else None

                    self.assertIsNotNone(semi)
                    self.assertIsNotNone(diam)
                    # 两列严格一致
                    self.assertAlmostEqual(
                        diam, 2.0 * semi, places=12,
                        msg=f"semi={semi_text!r} diam={diam_text!r}")
                    # 用户输入的那个值本身必须被保住
                    entered = float(value)
                    self.assertAlmostEqual(
                        entered, diam if column == 4 else semi,
                        places=15)
                    # 并且仍然可以计算
                    self.assertNotIn("Cannot compute", page.summary.text())
                finally:
                    page.cleanup()

    def test_clearing_means_unlimited(self):
        """明确清空才是"不限" —— 两列一起空。"""
        page = self._page()
        try:
            page.table.item(0, 3).setText("")
            self.app.processEvents()
            self.assertEqual(page.table.item(0, 3).text(), "")
            self.assertEqual(page.table.item(0, 4).text(), "")
        finally:
            page.cleanup()


if __name__ == "__main__":
    unittest.main()
