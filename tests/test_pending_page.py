"""Tests for the Pending Changes page."""

import hyprmod.window  # noqa: F401  (loads every section page)
from hyprmod.pages.pending import _CATEGORY_ORDER
from hyprmod.pages.section import SavedListSectionPage


class TestCategoryOrder:
    def test_lists_every_saved_list_page(self) -> None:
        """A category missing from the order is counted but never rendered."""
        categories = {page._pending_category for page in SavedListSectionPage.__subclasses__()}
        assert categories
        assert categories <= set(_CATEGORY_ORDER)
