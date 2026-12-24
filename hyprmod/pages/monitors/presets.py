"""Projection preset store and default layouts."""

import dataclasses
import json
import re
from collections.abc import Iterable
from typing import Any, cast

from hyprland_config import atomic_write
from hyprland_monitors.monitors import MonitorState, parse_mode

from hyprmod.core.config import HYPRMOD_DIR

_PRESET_FILE = HYPRMOD_DIR / "projection_preset"

# "No preset selected": presets leave the layout alone and it never gets a slot.
NO_PRESET = "none"

Layout = dict[str, dict[str, Any]]


class PresetStore:
    """Handles the storage and retrieval of monitor layout presets.
    Persisted as JSON at ``HYPRMOD_DIR/projection_preset``::
    Example:
        {
            "active": "only:DP-1",          # preset key selected in the dropdown
            "layouts": {                    # preset key -> Layout
                "extend": {                 # monitor name -> restorable fields
                    "DP-1": {
                        "width": 2560, "height": 1440, "refresh_rate": 144.0,
                        "x": 0, "y": 0, "scale": 1.0, "transform": 0,
                        "mode": None, "position": None,
                        "mirror_of": None, "disabled": False,
                        ...                 # extras (vrr, bit_depth, sdr_*, ...)
                    },
                    "DP-2": {
                        "width": 1920, "height": 1080, "refresh_rate": 60.0,
                        "x": 2560, "y": 0, ...
                    },
                },
                "only:DP-1": {
                    "DP-1": {"disabled": False, ...},
                    "DP-2: {"disabled": True, ...},
                },
            },
        }
    """

    def __init__(self, active: str, layouts: dict[str, Layout]):
        self.active = active
        self.layouts = layouts

    @classmethod
    def load(cls) -> "PresetStore":
        try:
            data: object = json.loads(_PRESET_FILE.read_text())
        except (OSError, json.JSONDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        data = cast(dict[str, object], data)

        active = data.get("active")
        raw_layouts = data.get("layouts")
        layouts: dict[str, Layout] = {}
        if isinstance(raw_layouts, dict):
            for key, layout in cast(dict[str, object], raw_layouts).items():
                if not isinstance(layout, dict):
                    continue
                layouts[key] = {
                    name: cast(dict[str, Any], fields)
                    for name, fields in cast(dict[str, object], layout).items()
                    if isinstance(fields, dict)
                }
        return cls(active if isinstance(active, str) else NO_PRESET, layouts)

    def save(self) -> None:
        data = {"active": self.active, "layouts": self.layouts}
        _PRESET_FILE.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(_PRESET_FILE, json.dumps(data, indent=2) + "\n")

    def remember(self, key: str, monitors: list[MonitorState], fields: Iterable[str]) -> None:
        if key == NO_PRESET:
            return
        fields = tuple(fields)
        layout: Layout = {}
        for m in monitors:
            snapshot = {f: getattr(m, f) for f in fields}
            if snapshot.get("position") == "auto" and not m.disabled and not m.mirror_of:
                snapshot["position"] = None
            layout[m.name] = snapshot
        self.layouts[key] = layout

    def remembered(self, key: str, monitors: list[MonitorState]) -> Layout | None:
        """Layout stored for *key*, if it was stored for the same connectors.

        With a different set it would leave new monitors as they are, or mirror
        one that is gone.
        """
        layout = self.layouts.get(key)
        if layout is None or layout.keys() != {m.name for m in monitors}:
            return None
        return layout


# Monitor layout presets


def _only(selected: str, monitors: list[MonitorState]) -> Layout:
    return {m.name: {"disabled": m.name != selected} for m in monitors}


def _display_number(name: str) -> list[str | int]:
    # Sort key that compares the numbers in a name as numbers, so "DP-2" sorts
    # before "DP-10".
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def _extend(monitors: list[MonitorState]) -> Layout:
    """Turn every monitor on and place them side by side, left to right by name."""
    layout: Layout = {}
    x = 0
    for m in sorted(monitors, key=lambda m: _display_number(m.name)):
        fields: dict[str, Any] = {
            "disabled": False,
            "mirror_of": None,
            "position": None,
            "x": x,
            "y": 0,
        }
        placed = m
        if m.width == 0 and m.height == 0 and m.available_modes:
            # Never enabled, so there's no current mode to keep: use the monitor's preferred one.
            fields.update(parse_mode(m.available_modes[0]), mode=None)
            placed = dataclasses.replace(m, width=fields["width"], height=fields["height"])
        layout[m.name] = fields
        x += placed.effective_size[0]
    return layout


def _mirror(monitors: list[MonitorState]) -> Layout:
    """Turn every monitor on and have the others mirror the focused one."""
    if not monitors:
        return {}
    source = next((m for m in monitors if m.focused), monitors[0])
    return {
        m.name: {"disabled": False, "mirror_of": None if m is source else source.name}
        for m in monitors
    }


def matches_preset(key: str, monitors: list[MonitorState]) -> bool:
    """Check whether a preset is `valid` by rules. Used to revert to `none` preset
    if the user modifies a setting that breaks the rules.
    Only the rules that define a preset are checked (which monitors are on or
    mirroring); positions, modes and scale are free to change.
    """
    action, _, arg = key.partition(":")
    if action == "only":
        return all(m.disabled == (m.name != arg) for m in monitors)
    if action == "extend":
        return all(not m.disabled and not m.mirror_of for m in monitors)
    if action == "mirror":
        sources = [m for m in monitors if not m.mirror_of]
        return len(sources) == 1 and all(
            not m.disabled and (m is sources[0] or m.mirror_of == sources[0].name) for m in monitors
        )
    return True


def default_layout(key: str, monitors: list[MonitorState]) -> Layout:
    """Layout to apply for a preset that has never been used before."""
    action, _, arg = key.partition(":")
    if action == "only":
        return _only(arg, monitors)
    if action == "extend":
        return _extend(monitors)
    if action == "mirror":
        return _mirror(monitors)
    return {}
