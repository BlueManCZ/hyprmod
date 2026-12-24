"""Tests for projection presets: the pure layout rules, the store, and the page wiring."""

import json
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

from hyprland_monitors import MonitorState

from hyprmod.core.undo import MonitorsUndoEntry
from hyprmod.pages.monitors.page import MonitorsPage
from hyprmod.pages.monitors.presets import (
    NO_PRESET,
    PresetStore,
    default_layout,
    matches_preset,
)


def _monitor(name: str, **overrides) -> MonitorState:
    fields = {
        "name": name,
        "make": "Acme",
        "model": "Pixel",
        "width": 1920,
        "height": 1080,
        "refresh_rate": 60.0,
        "x": 0,
        "y": 0,
        "scale": 1.0,
    }
    return MonitorState(**(fields | overrides))


def _page(monitors: list[MonitorState], push_undo=None) -> MonitorsPage:
    ipc = MagicMock()
    ipc.get_all.return_value = monitors
    ipc.apply.return_value = True
    window = SimpleNamespace(
        hypr=SimpleNamespace(monitors=ipc, on_change=MagicMock(), document=None),
        show_toast=MagicMock(),
        show_bug_toast=MagicMock(),
        saved_sections={},
    )
    return MonitorsPage(window, push_undo=push_undo)


class TestMatchesPreset:
    def test_only_requires_exactly_that_monitor_enabled(self):
        monitors = [_monitor("DP-1"), _monitor("DP-2", disabled=True)]
        assert matches_preset("only:DP-1", monitors)
        assert not matches_preset("only:DP-2", monitors)

    def test_only_for_a_disconnected_monitor_never_matches(self):
        assert not matches_preset("only:HDMI-A-1", [_monitor("DP-1")])

    def test_extend_rejects_disabled_and_mirrored(self):
        assert matches_preset("extend", [_monitor("DP-1"), _monitor("DP-2", x=1920)])
        assert not matches_preset("extend", [_monitor("DP-1"), _monitor("DP-2", disabled=True)])
        assert not matches_preset("extend", [_monitor("DP-1"), _monitor("DP-2", mirror_of="DP-1")])

    def test_mirror_requires_one_source_and_every_monitor_on(self):
        assert matches_preset("mirror", [_monitor("DP-1"), _monitor("DP-2", mirror_of="DP-1")])
        assert not matches_preset("mirror", [_monitor("DP-1"), _monitor("DP-2", x=1920)])
        assert not matches_preset(
            "mirror", [_monitor("DP-1"), _monitor("DP-2", mirror_of="DP-1", disabled=True)]
        )

    def test_mirror_of_a_disconnected_monitor_does_not_match(self):
        assert not matches_preset(
            "mirror", [_monitor("DP-1"), _monitor("eDP-1", mirror_of="HDMI-A-1")]
        )

    def test_no_preset_matches_anything(self):
        assert matches_preset(NO_PRESET, [_monitor("DP-1", disabled=True)])


class TestDefaultLayout:
    def test_extend_places_monitors_in_natural_name_order(self):
        monitors = [_monitor("DP-10"), _monitor("DP-2", scale=2.0)]
        layout = default_layout("extend", monitors)
        # DP-2 comes first and is 960 logical pixels wide at scale 2.
        assert (layout["DP-2"]["x"], layout["DP-10"]["x"]) == (0, 960)

    def test_extend_gives_a_never_enabled_monitor_its_preferred_mode(self):
        off = _monitor(
            "DP-1", width=0, height=0, disabled=True, available_modes=("2560x1440@144.00Hz",)
        )
        layout = default_layout("extend", [off, _monitor("DP-2")])
        assert (layout["DP-1"]["width"], layout["DP-1"]["height"]) == (2560, 1440)
        assert layout["DP-2"]["x"] == 2560

    def test_mirror_points_every_other_monitor_at_the_focused_one(self):
        monitors = [_monitor("DP-1"), _monitor("DP-2", focused=True), _monitor("DP-3")]
        layout = default_layout("mirror", monitors)
        assert layout == {
            "DP-1": {"disabled": False, "mirror_of": "DP-2"},
            "DP-2": {"disabled": False, "mirror_of": None},
            "DP-3": {"disabled": False, "mirror_of": "DP-2"},
        }

    def test_mirror_falls_back_to_the_first_monitor_without_focus(self):
        layout = default_layout("mirror", [_monitor("DP-1"), _monitor("DP-2")])
        assert (layout["DP-1"]["mirror_of"], layout["DP-2"]["mirror_of"]) == (None, "DP-1")

    def test_only_disables_every_other_monitor(self):
        layout = default_layout("only:DP-2", [_monitor("DP-1"), _monitor("DP-2")])
        assert layout == {"DP-1": {"disabled": True}, "DP-2": {"disabled": False}}


class TestPresetStore:
    def test_round_trip(self):
        store = PresetStore.load()
        store.active = "extend"
        store.remember("extend", [_monitor("DP-1", x=100)], ("x", "y"))
        store.save()

        loaded = PresetStore.load()
        assert loaded.active == "extend"
        assert loaded.layouts == {"extend": {"DP-1": {"x": 100, "y": 0}}}

    def test_corrupt_file_falls_back_to_no_preset(self, preset_file_tmp):
        preset_file_tmp.write_text("{not json")
        store = PresetStore.load()
        assert (store.active, store.layouts) == (NO_PRESET, {})

    def test_no_preset_never_gets_a_slot(self):
        store = PresetStore.load()
        store.remember(NO_PRESET, [_monitor("DP-1")], ("x",))
        assert store.layouts == {}

    def test_auto_position_is_stored_as_explicit_coordinates(self):
        store = PresetStore.load()
        store.remember("extend", [_monitor("DP-1", position="auto")], ("x", "position"))
        assert store.layouts["extend"]["DP-1"]["position"] is None


class TestPageWiring:
    def test_stale_active_preset_is_dropped_on_startup(self, preset_file_tmp):
        preset_file_tmp.write_text(json.dumps({"active": "extend", "layouts": {}}))
        page = _page([_monitor("DP-1"), _monitor("DP-2", disabled=True)])
        assert page._active_preset == NO_PRESET

    def test_matching_active_preset_survives_startup(self, preset_file_tmp):
        preset_file_tmp.write_text(json.dumps({"active": "extend", "layouts": {}}))
        page = _page([_monitor("DP-1"), _monitor("DP-2", x=1920)])
        assert page._active_preset == "extend"

    def test_moving_a_monitor_without_a_preset_leaves_the_others_unowned(self):
        page = _page([_monitor("DP-1"), _monitor("DP-2", x=1920)])
        page._apply_change_for_card(page._monitors[0], {"y": 200})
        assert page._ownership.owned == {"DP-1"}

    def test_moving_a_monitor_under_a_preset_pins_the_others(self):
        page = _page([_monitor("DP-1"), _monitor("DP-2", x=1920)])
        page._on_preset_selected("extend")
        page._apply_change_for_card(page._monitors[0], {"y": 200})
        assert page._ownership.owned == {"DP-1", "DP-2"}

    def test_extend_keeps_an_already_extended_arrangement(self):
        page = _page([_monitor("DP-1", x=1920, y=300), _monitor("DP-2")])
        page._on_preset_selected("extend")
        cast(MagicMock, page._window.hypr.monitors.apply).assert_not_called()
        assert (page._monitors[0].x, page._monitors[0].y) == (1920, 300)

    def test_mirror_turns_a_disabled_monitor_on_and_mirrors_the_focused_one(self):
        page = _page([_monitor("DP-1", focused=True), _monitor("DP-2", disabled=True)])
        page._on_preset_selected("mirror")
        cast(MagicMock, page._window.hypr.monitors.apply).assert_called_once()
        assert (page._monitors[1].disabled, page._monitors[1].mirror_of) == (False, "DP-1")
        assert page._monitors[0].mirror_of is None

    def test_extend_after_mirror_clears_the_mirror(self):
        page = _page([_monitor("DP-1", focused=True), _monitor("DP-2", x=1920)])
        page._on_preset_selected("mirror")
        page._on_preset_selected("extend")
        assert all(m.mirror_of is None for m in page._monitors)

    def test_mirror_remembered_for_another_monitor_uses_the_connected_one(self):
        page = _page([_monitor("HDMI-A-1", focused=True), _monitor("eDP-1", x=1920)])
        page._on_preset_selected("mirror")
        page._on_confirmed()
        page._on_preset_selected("extend")

        page = _page([_monitor("DP-3", focused=True), _monitor("eDP-1", x=1920)])
        page._on_preset_selected("mirror")
        assert [m.mirror_of for m in page._monitors] == [None, "DP-3"]

    def test_only_turns_off_a_monitor_connected_since_it_was_remembered(self):
        page = _page([_monitor("DP-1"), _monitor("DP-2", x=1920)])
        page._on_preset_selected("only:DP-1")
        page._on_confirmed()
        page._on_preset_selected("extend")

        page = _page([_monitor("DP-1"), _monitor("DP-2", x=1920), _monitor("DP-3", x=3840)])
        page._on_preset_selected("only:DP-1")
        assert [m.disabled for m in page._monitors] == [False, True, True]

    def test_remembered_layout_is_restored_for_the_same_monitors(self):
        page = _page([_monitor("DP-1", x=1920, y=300), _monitor("DP-2")])
        page._on_preset_selected("extend")
        page._on_preset_selected("mirror")
        page._on_confirmed()
        page._monitors[0].x = page._monitors[0].y = 0
        page._on_preset_selected("extend")
        assert (page._monitors[0].x, page._monitors[0].y) == (1920, 300)

    def test_profile_switch_drops_a_preset_that_no_longer_matches(self):
        monitors = [_monitor("DP-1"), _monitor("DP-2", x=1920)]
        page = _page(monitors)
        page._on_preset_selected("extend")
        monitors[1].disabled = True
        page.reload_from_saved()
        assert (page._active_preset, page._confirmed_preset) == (NO_PRESET, NO_PRESET)

    def test_rejected_preset_restores_the_previous_one(self):
        entries: list[MonitorsUndoEntry] = []
        page = _page([_monitor("DP-1"), _monitor("DP-2", x=1920)], push_undo=entries.append)
        page._on_preset_selected("extend")
        cast(MagicMock, page._window.hypr.monitors.apply).return_value = False
        page._on_preset_selected("only:DP-1")
        assert (page._active_preset, page._confirmed_preset) == ("extend", "extend")
        assert not page._monitors[1].disabled
        assert entries == []

    def test_broken_outgoing_layout_is_not_remembered(self):
        page = _page([_monitor("DP-1"), _monitor("DP-2", x=1920)])
        page._on_preset_selected("extend")
        # Bypass the page so the layout stops being "extend" without the preset noticing.
        page._monitors[1].disabled = True
        page._on_preset_selected(NO_PRESET)
        assert "extend" not in page._presets.layouts

    def test_undo_and_redo_of_a_preset_switch_restore_the_preset(self):
        entries: list[MonitorsUndoEntry] = []
        page = _page([_monitor("DP-1"), _monitor("DP-2", x=1920)], push_undo=entries.append)
        page._on_preset_selected("extend")
        page._on_preset_selected("only:DP-1")
        (entry,) = entries

        page.restore_snapshot(entry.old_monitors, entry.old_owned, entry.old_preset)
        assert page._active_preset == "extend"
        assert not page._monitors[1].disabled

        page.restore_snapshot(entry.new_monitors, entry.new_owned, entry.new_preset)
        assert page._active_preset == "only:DP-1"
        assert page._monitors[1].disabled

    def test_undo_of_an_edit_that_broke_the_preset_restores_the_preset(self):
        entries: list[MonitorsUndoEntry] = []
        page = _page([_monitor("DP-1"), _monitor("DP-2", x=1920)], push_undo=entries.append)
        page._on_preset_selected("extend")
        page._apply_change_for_card(page._monitors[1], {"disabled": True})
        page._on_confirmed()
        assert page._active_preset == NO_PRESET
        (entry,) = entries

        page.restore_snapshot(entry.old_monitors, entry.old_owned, entry.old_preset)
        assert page._active_preset == "extend"
