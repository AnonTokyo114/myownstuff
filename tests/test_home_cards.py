"""The home page must list every page in ``PAGES``.

The cards used to be a hardcoded list inside ``_build``. Adding a page meant
remembering to add a card, and the Other Calculators page was added to the
sidebar with no home card — the pages existed but the home screen said nothing
about them.

This is the check that makes "add a page, forget the card" fail immediately.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ui.main_window import PAGES  # noqa: E402
from ui.pages.home_page import HOME_CARDS  # noqa: E402


def _page_keys() -> list[str]:
    return [entry[0] for entry in PAGES if entry[0] != "home"]


class HomeCardCoverageTests(unittest.TestCase):
    def test_every_page_has_a_card(self):
        missing = set(_page_keys()) - {card[0] for card in HOME_CARDS}
        self.assertFalse(
            missing,
            f"这些页面在侧边栏有、首页没有卡片：{sorted(missing)}")

    def test_no_card_refers_to_a_page_that_does_not_exist(self):
        extra = {card[0] for card in HOME_CARDS} - set(_page_keys())
        self.assertFalse(
            extra,
            f"这些卡片指向不存在的页面：{sorted(extra)}")

    def test_the_order_matches_the_sidebar(self):
        self.assertEqual([card[0] for card in HOME_CARDS], _page_keys(),
                         "首页卡片的顺序应与侧边栏一致")

    def test_each_card_has_the_fields_the_grid_needs(self):
        for key, icon, title, description in HOME_CARDS:
            with self.subTest(key=key):
                self.assertTrue(key)
                self.assertTrue(icon, "图标为空，卡片会缺一块")
                self.assertTrue(title, "标题为空")
                self.assertTrue(description, "说明为空")

    def test_keys_are_unique(self):
        keys = [card[0] for card in HOME_CARDS]
        self.assertEqual(len(keys), len(set(keys)))


class HomeCardRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_the_page_renders_one_card_per_entry(self):
        from PySide6.QtWidgets import QFrame
        from ui.pages.home_page import HomePage, NavCard

        page = HomePage()
        try:
            cards = page.findChildren(NavCard)
            self.assertEqual(len(cards), len(HOME_CARDS),
                             "渲染出的卡片数与 HOME_CARDS 不符")
        finally:
            page.deleteLater()

    def test_the_calculators_card_is_present_and_clickable(self):
        from ui.pages.home_page import HomePage, NavCard

        page = HomePage()
        try:
            keys = [card._key for card in page.findChildren(NavCard)]
            self.assertIn("calculators", keys,
                          "Other Calculators 的卡片没有渲染出来")
            card = next(c for c in page.findChildren(NavCard)
                        if c._key == "calculators")
            emitted: list[str] = []
            page.navigate.connect(emitted.append)
            card.clicked.emit(card._key)
            self.assertEqual(emitted, ["calculators"])
        finally:
            page.deleteLater()


if __name__ == "__main__":
    unittest.main()
