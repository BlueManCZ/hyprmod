"""Monitor management page — orchestrates cards, preview, and Hyprland IPC."""

import copy
from collections.abc import Iterator
from contextlib import suppress

from gi.repository import Adw, Gtk
from hyprland_monitors import get_monitor_capabilities
from hyprland_monitors.monitors import (
    MonitorState,
    adjust_neighbors,
    all_monitors_connected,
    compute_valid_scales,
    is_adjacent,
    lines_from_monitors,
    merge_saved_state,
    nearest_scale_index,
    parse_extras,
    parse_mode,
    resolve_identifier,
    validate_mirror,
)
from hyprland_socket import HyprlandError

from hyprmod.core import config
from hyprmod.core.ownership import OwnershipSet
from hyprmod.core.pending import PendingChange
from hyprmod.core.undo import MonitorsUndoEntry
from hyprmod.i18n import _
from hyprmod.pages.monitors.card import MonitorCard
from hyprmod.pages.monitors.confirm_controller import ConfirmController
from hyprmod.pages.monitors.presets import (
    NO_PRESET,
    Layout,
    PresetStore,
    default_layout,
    matches_preset,
)
from hyprmod.pages.monitors.projection_switch import ProjectionPresetSwitch
from hyprmod.pages.section import SectionPage
from hyprmod.ui import clear_children, make_page_layout, try_with_toast
from hyprmod.ui.empty_state import EmptyState
from hyprmod.ui.icons import MONITORS_ICON
from hyprmod.ui.monitor_preview import MonitorLayoutPreview
from hyprmod.ui.timer import Timer

# Fields cleared on managed monitors that aren't present in the saved config.
# Kept aligned with hyprland-monitors's monitor-line serialization.
_EXTRA_FIELDS = (
    "bit_depth",
    "vrr",
    "color_management",
    "sdr_brightness",
    "sdr_saturation",
    "sdr_min_luminance",
    "sdr_max_luminance",
    "min_luminance",
    "max_luminance",
    "max_avg_luminance",
    "icc",
    "mirror_of",
)

# DRM connector types of panels wired into the machine itself (laptop, tablet).
_BUILTIN_CONNECTOR_PREFIXES = ("eDP-", "LVDS-", "DSI-")


def builtin_display_disabled(monitors: list[MonitorState]) -> bool:
    """A disabled built-in panel stays off at startup even with nothing else
    plugged in, which leaves the machine with a black screen."""
    return any(m.disabled and m.name.startswith(_BUILTIN_CONNECTOR_PREFIXES) for m in monitors)


class MonitorsPage(SectionPage):
    """Builds the monitor management page."""

    _RESTORABLE_FIELDS = (
        "width",
        "height",
        "refresh_rate",
        "mode",
        "x",
        "y",
        "position",
        "scale",
        "transform",
        "bit_depth",
        "vrr",
        "color_management",
        "sdr_brightness",
        "sdr_saturation",
        "sdr_min_luminance",
        "sdr_max_luminance",
        "min_luminance",
        "max_luminance",
        "max_avg_luminance",
        "icc",
        "mirror_of",
        "disabled",
        "identify_by_description",
    )

    def __init__(self, window, on_dirty_changed=None, push_undo=None, saved_sections=None):
        super().__init__(window, on_dirty_changed, push_undo)
        self._monitors: list[MonitorState] = []
        self._cards: list[MonitorCard] = []
        self._preview: MonitorLayoutPreview | None = None
        self._drag_hint: Gtk.Label | None = None
        self._gap_banner: Adw.Banner | None = None
        self._builtin_off_frame: Gtk.Frame | None = None
        self._confirm: ConfirmController | None = None
        self._applying = False
        self._resync_timer = Timer()
        self._saved_monitors: list[MonitorState] = []
        self._confirmed_monitors: list[MonitorState] = []
        self._content_box: Gtk.Box | None = None
        self._ownership = OwnershipSet()
        self._last_dragged_idx = -1
        self._drag_undo_state = None
        self._presets = PresetStore.load()
        self._active_preset = self._presets.active

        # Preset in effect when the monitor layout was last confirmed; restored on revert.
        self._confirmed_preset = self._active_preset
        self._switch: ProjectionPresetSwitch | None = None
        # Monitors owned by _pin_auto_positions; exempt from auto-disown until saved.
        self._pinned: set[str] = set()

        self._reload_monitors(saved_sections=saved_sections)
        if not matches_preset(self._active_preset, self._monitors):
            # The layout changed outside the app (config edit, hotplug) since the
            # preset was stored; showing it as active would be a lie.
            self._active_preset = self._confirmed_preset = self._presets.active = NO_PRESET
        self._save_snapshot()
        self._save_confirmed_snapshot()

        window.hypr.on_change(self._on_hypr_change)

    # -- Undo / Redo --

    def _monitors_key(self):
        """Serialized representation of current monitor state for comparison."""
        managed = [m for m in self._monitors if self._ownership.is_owned(m.name)]
        return sorted(lines_from_monitors(managed)), frozenset(self._ownership.owned)

    def _capture_undo(self):
        """Snapshot current monitors, ownership and preset for undo."""
        return copy.deepcopy(self._monitors), self._ownership.snapshot(), self._active_preset

    def _undo_key(self):
        return self._monitors_key()

    def _build_undo_entry(self, old, new):
        old_monitors, old_owned, old_preset = old
        new_monitors, new_owned, new_preset = new
        return MonitorsUndoEntry(
            old_monitors=old_monitors,
            new_monitors=new_monitors,
            old_owned=old_owned,
            new_owned=new_owned,
            old_preset=old_preset,
            new_preset=new_preset,
        )

    def _push_undo_from(self, old):
        """Push a MonitorsUndoEntry given a captured 'before' snapshot.

        Used by the preview drag path, where the snapshot is captured at
        drag-start (rather than via ``_undo_track``).
        """
        if self._push_undo is None:
            return
        self._push_undo(self._build_undo_entry(old, self._capture_undo()))

    @classmethod
    def _copy_editable_fields(cls, src: MonitorState, dst: MonitorState):
        """Copy the config-line fields (geometry, extras, keywords) from src to dst."""
        for field in cls._RESTORABLE_FIELDS:
            setattr(dst, field, getattr(src, field))

    def restore_snapshot(self, monitor_copies, owned_names, preset):
        """Restore monitors state from an undo/redo snapshot."""
        before = self._capture_undo()
        self._load_snapshot(monitor_copies, owned_names, preset)
        self._commit_to_hyprland(before)

    def _load_snapshot(self, monitor_copies, owned_names, preset):
        """Put a ``_capture_undo`` snapshot into the page without applying it."""
        by_name = {m.name: m for m in monitor_copies}
        for mon in self._monitors:
            saved = by_name.get(mon.name)
            if saved:
                self._copy_editable_fields(saved, mon)
        self._ownership.restore(owned_names)
        self._select_preset(preset)

    # -- Data loading --

    def _on_hypr_change(self, category: str, key: str | None):
        """React to library state changes (e.g. after sync for profile activation)."""
        if category != "monitors" or self._applying:
            return
        self.reload_from_saved()

    def _reload_monitors(self, saved_sections=None):
        """Fetch monitors from IPC, snap scales, and merge saved config."""
        self._monitors = sorted(self._window.hypr.monitors.get_all() or [], key=lambda m: m.name)
        self._snap_scales()
        sections = saved_sections if saved_sections is not None else self._window.saved_sections
        saved = config.collect_section(sections, config.KEYWORD_MONITOR)
        if saved:
            merge_saved_state(self._monitors, saved)

        self._ownership = OwnershipSet(self._managed_names_from_lines(saved))
        # Since monitor= is all-or-nothing, our line replaces the user's
        # entire line.  IPC may still report extras from the user's config
        # that our line doesn't include — clear them so the UI shows what
        # our config actually sets.
        self._clear_unmanaged_extras(saved)

    def _resolve_line_to_port(self, line: str) -> str | None:
        """Resolve a ``monitor = ...`` config line's identifier to a live connector name.

        Handles both port-name (``DP-1``) and description (``desc:Acme Pixel``) forms.
        Returns ``None`` when no currently-connected monitor matches.
        """
        cleaned = line.removeprefix(config.KEYWORD_MONITOR).strip().removeprefix("=").strip()
        token = cleaned.split(",")[0].strip()
        if not token:
            return None
        mon = resolve_identifier(token, self._monitors)
        return mon.name if mon else None

    def _clear_unmanaged_extras(self, saved_lines: list[str]):
        """Clear IPC-leaked extras on managed monitors not in our config."""
        saved_extras: dict[str, set[str]] = {}
        for line in saved_lines:
            port = self._resolve_line_to_port(line)
            if port is None:
                continue
            saved_extras[port] = set(parse_extras(line).keys())
        for mon in self._monitors:
            if not self._ownership.is_owned(mon.name):
                continue
            managed = saved_extras.get(mon.name, set())
            for field in _EXTRA_FIELDS:
                if field not in managed:
                    setattr(mon, field, None)

    def _snap_scales(self):
        """Map 2dp scales from Hyprland to full-precision 1/120 values."""
        for mon in self._monitors:
            # Skip disabled or unconfigured monitors from IPC that have 0 width/height
            if mon.disabled or mon.width == 0 or mon.height == 0:
                continue

            vs = compute_valid_scales(mon.width, mon.height)
            if not vs:
                continue

            si = nearest_scale_index(vs, mon.scale)
            mon.scale = vs[si][0]

    def _managed_names_from_lines(self, saved_lines: list[str]) -> set[str]:
        ports = {self._resolve_line_to_port(line) for line in saved_lines}
        ports.discard(None)
        return ports  # type: ignore[return-value]

    def _description_is_unique(self, mon: MonitorState) -> bool:
        """Check if mon's truncated description is unique among connected monitors.

        ``identify_by_description`` only works when no other connected monitor
        starts with the same description prefix — otherwise Hyprland's first-match
        rule could route the config to the wrong monitor.
        """
        if not mon.description:
            return False
        prefix = mon.description.split(",", 1)[0].strip()
        if not prefix:
            return False
        for other in self._monitors:
            if other.name == mon.name:
                continue
            if other.description.startswith(prefix):
                return False
        return True

    # -- UI building --

    def build(self, header: Adw.HeaderBar | None = None) -> Adw.ToolbarView:
        page_header = header or Adw.HeaderBar()

        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic")
        refresh_btn.set_tooltip_text(_("Refresh monitors"))
        refresh_btn.connect("clicked", self._on_refresh)
        page_header.pack_start(refresh_btn)

        toolbar_view, page_box, self._content_box, scrolled = make_page_layout(header=page_header)

        confirm_banner = Adw.Banner(title="")
        self._confirm = ConfirmController(
            confirm_banner,
            needs_confirm=self._needs_confirm,
            on_revert=self._revert_monitors,
            on_confirmed=self._on_confirmed,
        )
        # Overlay rather than dock — a docked banner shifts every card down
        # on reveal/hide during the countdown.
        confirm_banner.set_valign(Gtk.Align.START)
        overlay = Gtk.Overlay()
        page_box.remove(scrolled)
        overlay.set_child(scrolled)
        overlay.add_overlay(confirm_banner)
        page_box.append(overlay)

        self._rebuild()
        return toolbar_view

    def _rebuild(self):
        if self._content_box is None:
            return
        clear_children(self._content_box)
        self._preview = None
        self._drag_hint = None
        self._gap_banner = None
        self._builtin_off_frame = None
        self._switch = None

        if not self._monitors:
            self._content_box.append(
                EmptyState(
                    title=_("No Monitors Detected"),
                    description=_("Could not read monitor information from Hyprland."),
                    icon_name="computer-symbolic",
                )
            )
            return

        # Preview, drag hint, and gap-warning only make sense with more than
        # one monitor — a single box and a never-firing gap banner are noise.
        if len(self._monitors) > 1:
            self._preview = MonitorLayoutPreview(
                on_position_changed=self._on_preview_drag,
                on_drag_started=self._on_preview_drag_start,
                on_drag_ended=self._on_preview_drag_end,
            )
            self._preview.set_monitors(self._monitors)
            active = [m for m in self._monitors if not m.disabled and not m.mirror_of]
            multi = len(active) > 1
            self._preview.set_draggable(multi)
            preview_frame = Gtk.Frame()
            preview_frame.set_child(self._preview)

            preview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            preview_box.append(preview_frame)
            self._drag_hint = Gtk.Label(label=_("Drag monitors to reposition"), visible=multi)
            self._drag_hint.add_css_class("dim-label")
            self._drag_hint.set_margin_top(4)
            preview_box.append(self._drag_hint)
            self._content_box.append(preview_box)

            self._gap_banner = Adw.Banner(
                title=_("Monitors have gaps between them — cursor won't be able to move across"),
            )
            gap_frame = Gtk.Frame()
            gap_frame.add_css_class("gap-banner-frame")
            gap_frame.set_child(self._gap_banner)
            self._content_box.append(gap_frame)
            self._update_gap_warning()

        # Hidden through the frame rather than the banner's reveal, so a hidden
        # warning doesn't leave the box spacing behind as an empty gap.
        builtin_off_banner = Adw.Banner(
            title=_(
                "The built-in display is off. It stays off at startup, so without "
                "another monitor connected the screen will be black."
            ),
            revealed=True,
        )
        self._builtin_off_frame = Gtk.Frame()
        self._builtin_off_frame.add_css_class("gap-banner-frame")
        self._builtin_off_frame.set_child(builtin_off_banner)
        self._content_box.append(self._builtin_off_frame)
        self._update_builtin_off_warning()

        if len(self._monitors) > 1:
            self._switch = ProjectionPresetSwitch(
                self._monitors, self._active_preset, self._on_preset_selected
            )
            self._content_box.append(self._switch)

        self._cards = []
        for idx, mon in enumerate(self._monitors):
            caps = get_monitor_capabilities(mon.name)
            others = [
                (m.name, f"{m.make} {m.model}".strip() or m.name)
                for m in self._monitors
                if m.name != mon.name
            ]
            card = MonitorCard(
                mon,
                index=idx + 1,
                on_changed=self._apply_change_for_card,
                on_discard=self._discard_monitor,
                on_remove=self._remove_monitor,
                caps=caps,  # type: ignore[arg-type]  # MonitorCapabilities is a TypedDict
                mirror_choices=others,
                desc_unique=self._description_is_unique(mon),
            )
            self._cards.append(card)
            self._content_box.append(card)

        for widget in self._window.build_schema_group_widgets("monitor_globals"):
            self._content_box.append(widget)

        self._update_card_states()

    # -- State updates --

    def _on_monitors_changed(self):
        """Single hook called after any monitor state change."""
        self._update_card_states()
        # Arm the confirm controller before notifying the window so the
        # auto-save gate (window._schedule_auto_save) sees is_confirm_pending
        # as True and defers the write until the user keeps or reverts.
        if self._confirm:
            self._confirm.maybe_confirm()
            # Ensures that the persistent preset memory is getting updated even if
            # no changes are made to the config file.
            # For example:
            # 1. Extend is active and the config on disk has DP-2 at -1920x0.
            # 2. You drag DP-2 to 2560x0 and press Keep. The store now has 2560x0.
            # 3. You drag DP-2 back to -1920x0.
            #    That matches the config on disk, so no banner appears.
            # 4. The store still says 2560x0.
            if not self._confirm.is_pending:
                # Nothing awaits Keep/Revert, so this is the state a later revert
                # returns to. Otherwise it would drop a color profile chosen since.
                self._save_confirmed_snapshot()
                self._remember_active_preset()
        self._notify_dirty()
        self._update_gap_warning()
        self._update_builtin_off_warning()
        self._update_preview_draggable()

    def _update_gap_warning(self):
        if self._gap_banner is not None:
            self._gap_banner.set_revealed(not all_monitors_connected(self._monitors))

    def _update_builtin_off_warning(self):
        if self._builtin_off_frame is not None:
            # Only a managed monitor gets a rule written that keeps it off at startup.
            managed = [m for m in self._monitors if self._ownership.is_owned(m.name)]
            self._builtin_off_frame.set_visible(builtin_display_disabled(managed))

    def _update_preview_draggable(self):
        if self._preview is not None:
            active = [m for m in self._monitors if not m.disabled and not m.mirror_of]
            multi = len(active) > 1
            self._preview.set_draggable(multi)
            if self._drag_hint is not None:
                self._drag_hint.set_visible(multi)

    def _push_to_ui(self):
        """Sync all card widgets and preview canvas from the monitor list."""
        for idx, card in enumerate(self._cards):
            if idx < len(self._monitors):
                card.push_from_monitor(self._monitors[idx])
        if self._preview is not None:
            # Rebinds the list reference too — callers that replace
            # self._monitors (e.g. revert) don't need to do it themselves.
            self._preview.set_monitors(self._monitors)

    def _update_card_states(self):
        if not self._cards:
            return
        saved_by_name = {m.name: m for m in self._saved_monitors}
        for card, mon in zip(self._cards, self._monitors, strict=True):
            is_managed = self._ownership.is_owned(mon.name)
            is_saved = self._ownership.is_saved(mon.name)
            baseline = saved_by_name.get(mon.name)
            # Auto-disown if all fields match baseline (change fully reverted).
            # Pinned monitors match their baseline by design but must stay managed.
            if (
                is_managed
                and not is_saved
                and baseline is not None
                and mon.name not in self._pinned
            ):
                if lines_from_monitors([mon]) == lines_from_monitors([baseline]):
                    self._ownership.disown(mon.name)
                    is_managed = False
            card.update_managed_state(baseline, is_managed, is_saved)

    # -- Applying changes --

    def _mutate_monitor_state(self, mon: MonitorState, new_vals: dict) -> None:
        """Handle a widget change: update Monitor, adjust neighbors, commit."""
        self._ownership.own(mon.name)

        old_w, old_h = mon.effective_size
        # Detect if the display is transitioning from disabled to enabled
        is_being_enabled = mon.disabled and not new_vals.get("disabled", mon.disabled)

        for k, v in new_vals.items():
            setattr(mon, k, v)
        if is_being_enabled and mon.width == 0 and mon.height == 0:
            mon.mode = "preferred"

        # Clear special keywords if explicit resolution/positioning changes are targeted
        if not is_being_enabled:
            if "width" in new_vals or "height" in new_vals or "refresh_rate" in new_vals:
                mon.mode = None
            if "x" in new_vals or "y" in new_vals:
                mon.position = None
                self._pin_auto_positions(mon)

        # Calculate side-effects (neighbor offsets / breaking mirror lines)
        if not is_being_enabled and "disabled" not in new_vals and "mirror_of" not in new_vals:
            adjust_neighbors(self._monitors, mon, old_w, old_h)

        # Disabling a monitor clears any monitors mirroring it
        if new_vals.get("disabled"):
            for other in self._monitors:
                if other.mirror_of == mon.name:
                    other.mirror_of = None
                    self._ownership.own(other.name)

        if is_being_enabled:
            has_active_neighbor = any(
                is_adjacent(mon, other)
                for other in self._monitors
                if other.name != mon.name and not other.disabled
            )
            if not has_active_neighbor:
                mon.position = "auto"

    def _pin_auto_positions(self, moved: MonitorState) -> None:
        """Freeze other monitors' "auto" placement at their current coordinates.
        Resolves the ambiguity of "auto" when a monitor is moved, so that restoring a preset
        puts the monitor back exactly where it was.
        """
        # Without a preset there is nothing to restore, and pinning would take
        # ownership of monitors the user never touched.
        if self._active_preset == NO_PRESET:
            return
        for other in self._monitors:
            if other is moved:
                continue
            # A monitor we don't manage is also auto-placed: with no config line,
            # Hyprland falls back to its default rule, which re-places it on reload.
            if other.position != "auto" and self._ownership.is_owned(other.name):
                continue
            if other.disabled or other.mirror_of:
                continue
            other.position = None
            self._ownership.own(other.name)
            self._pinned.add(other.name)

    def _apply_change_for_card(self, mon: MonitorState, new_vals: dict) -> None:
        if self._applying:
            return
        if all(getattr(mon, k) == v for k, v in new_vals.items()):
            return

        if "mirror_of" in new_vals:
            error = validate_mirror(self._monitors, mon, new_vals["mirror_of"])
            if error:
                self._window.show_toast(error, timeout=3, copy=True)
                return
        # A monitor line is comma-separated, so the path would be cut at the comma.
        if "," in (new_vals.get("icc") or ""):
            self._window.show_toast(
                _("Hyprland can't use a color profile with a comma in its path"), timeout=3
            )
            return
        with self._undo_track() as before:
            self._mutate_monitor_state(mon, new_vals)
            self._commit_to_hyprland(before)

    def _on_preset_selected(self, key: str) -> None:
        if self._applying:
            return
        # Remember the outgoing preset's layout so switching back restores it,
        # unless it is still awaiting Keep/Revert or no longer is that preset.
        if not self.is_confirm_pending() and matches_preset(self._active_preset, self._monitors):
            self._presets.remember(self._active_preset, self._monitors, self._RESTORABLE_FIELDS)
        # Tracked from before the key changes, so undo brings the outgoing preset back.
        with self._undo_track() as before:
            self._active_preset = self._presets.active = key
            self._presets.save()

            if key == NO_PRESET:
                # Leave the current layout as is
                self._confirmed_preset = key
                return

            saved = self._presets.remembered(key, self._monitors)
            if saved is not None:
                self._apply_preset(
                    {
                        name: {k: v for k, v in fields.items() if k in self._RESTORABLE_FIELDS}
                        for name, fields in saved.items()
                    },
                    before,
                    restore=True,
                )
            elif not matches_preset(key, self._monitors):
                # A layout that already is this preset keeps the user's arrangement.
                # Use restore=True for the extend preset to avoid hyprland `auto` positioning
                # when a neighbour monitor is an island
                _restore = key == "extend"
                self._apply_preset(default_layout(key, self._monitors), before, restore=_restore)
        # No confirm countdown means nothing changed or the result matches disk.
        if not self.is_confirm_pending():
            self._confirmed_preset = self._active_preset

    def _select_preset(self, key: str) -> None:
        """Make *key* the active preset without applying its layout."""
        if key == self._active_preset:
            return
        self._active_preset = self._presets.active = key
        self._presets.save()
        if self._switch is not None:
            self._switch.set_active(key)

    def _apply_preset(self, new_vals: Layout, before, restore: bool = False) -> None:
        """Apply a preset layout.
        restore=False: Use the default values of a preset.
        restore=True: Use an already saved layout.
        """
        if self._applying:
            return

        by_name = {m.name: m for m in self._monitors}
        changes = []
        for name, val in new_vals.items():
            mon = by_name.get(name)
            if mon is not None and not all(getattr(mon, k) == v for k, v in val.items()):
                changes.append((mon, val))

        if not changes:
            return

        # This is needed to ensure that disabled monitors are applied last,
        # so that they don't override the enabled monitors
        changes.sort(key=lambda c: bool(c[1].get("disabled")))
        for mon, val in changes:
            if restore:
                self._ownership.own(mon.name)
                for k, v in val.items():
                    setattr(mon, k, v)
            else:
                self._mutate_monitor_state(mon, val)
        self._commit_to_hyprland(before)

    def _send_monitors(self, monitors: list[MonitorState], error_prefix: str) -> bool:
        """Apply *monitors* live, with a toast when Hyprland doesn't take them."""

        def send():
            # A rejected line is reported through the return value, not raised.
            if not self._window.hypr.monitors.apply(monitors):
                raise HyprlandError(_("Hyprland rejected the monitor configuration"))

        return try_with_toast(self._window.show_bug_toast, error_prefix, send, catch=HyprlandError)

    def _commit_to_hyprland(self, before) -> bool:
        """Send all monitors to Hyprland, push to UI.

        If Hyprland refuses them, the page goes back to *before*, a
        ``_capture_undo`` snapshot from ahead of the change.
        """
        self._applying = True
        try:
            success = self._send_monitors(self._monitors, _("Monitor config failed"))
            if not success:
                self._load_snapshot(*before)
                # Lines ahead of the rejected one may have taken effect, such as
                # turning off the only display that was on.
                with suppress(HyprlandError):
                    self._window.hypr.monitors.apply(self._monitors)

            self._push_to_ui()

            # Notify the state tracking system that updates occurred
            # (e.g., triggers confirm banner)
            self._on_monitors_changed()
            self._schedule_resync()
            return success
        finally:
            self._applying = False

    def _discard_monitor(self, mon: MonitorState):
        """Revert a single monitor to its saved state."""
        saved_by_name = {m.name: m for m in self._saved_monitors}
        baseline = saved_by_name.get(mon.name)
        if baseline is None:
            self._remove_monitor(mon)
            return
        with self._undo_track() as before:
            self._copy_editable_fields(baseline, mon)
            self._ownership.discard(mon.name)
            self._commit_to_hyprland(before)

    def _remove_monitor(self, mon: MonitorState):
        """Remove a monitor from HyprMod management."""
        with self._undo_track() as before:
            self._ownership.disown(mon.name)
            self._apply_monitor_fallback(mon)
            self._commit_to_hyprland(before)

    def _apply_monitor_fallback(self, mon: MonitorState):
        """Revert a monitor to user-config values (excluding HyprMod).

        Parses the user's own monitor line and restores all fields:
        core geometry (resolution, position, scale, transform) and extras.
        """
        doc = self._window.hypr.document
        if doc is None:
            return
        excluded = frozenset({config.managed_path().resolve()})
        user_lines = doc.find_all(config.KEYWORD_MONITOR, exclude_sources=excluded)
        # Find the last matching line (Hyprland semantics).
        # A line refers to ``mon`` if its leading token resolves to it — handles
        # both port-name (``DP-1``) and ``desc:`` forms.
        parts: list[str] = []
        for kw in user_lines:
            p = [s.strip() for s in kw.value.split(",")]
            if p and resolve_identifier(p[0], [mon]) is mon:
                parts = p
        if len(parts) < 4:
            return
        # Core: NAME, RESxREFRESH, XxY, SCALE
        mode = parse_mode(parts[1])
        mon.width = mode["width"]
        mon.height = mode["height"]
        mon.refresh_rate = mode["refresh_rate"]
        try:
            px, py = parts[2].split("x")
            mon.x, mon.y = int(px), int(py)
        except (ValueError, IndexError):
            pass
        try:
            mon.scale = float(parts[3])
        except ValueError:
            pass
        # Transform + extras from tail key-value pairs
        mon.transform = 0
        tail = parts[4:]
        for i in range(0, len(tail) - 1, 2):
            if tail[i].lower() == "transform":
                try:
                    mon.transform = int(tail[i + 1])
                except ValueError:
                    pass
                break
        extras = parse_extras(",".join(parts))
        for field in _EXTRA_FIELDS:
            setattr(mon, field, extras.get(field))

    # -- IPC resync --

    def _schedule_resync(self):
        self._resync_timer.schedule(200, self._deferred_resync)

    def _deferred_resync(self):
        old_managed = [m for m in self._monitors if self._ownership.is_owned(m.name)]
        old_lines = sorted(lines_from_monitors(old_managed))

        # Retrieve live dimensions directly from hardware with error handling

        actual = self._window.hypr.monitors.get_all()
        if actual:
            actual_by_name = {m.name: m for m in actual if not m.disabled}
            for mon in self._monitors:
                hw_mon = actual_by_name.get(mon.name)
                if not hw_mon:
                    continue

                # MonitorState and Monitor share the geometry fields used here;
                # update_geometry_from_ipc declares Monitor but tolerates either.
                mon.update_geometry_from_ipc(hw_mon)  # type: ignore[arg-type]
                vs = compute_valid_scales(mon.width, mon.height)
                if vs:
                    si = nearest_scale_index(vs, hw_mon.scale)
                    mon.scale = vs[si][0]

        self._applying = True
        try:
            self._push_to_ui()
        finally:
            self._applying = False

        # Only trigger change events if the geometry actually moved
        new_managed = [m for m in self._monitors if self._ownership.is_owned(m.name)]
        new_lines = sorted(lines_from_monitors(new_managed))

        if new_lines != old_lines:
            self._on_monitors_changed()

    # -- Preview drag --

    def _on_preview_drag_start(self):
        self._drag_undo_state = self._capture_undo()

    def _on_preview_drag(self, idx: int, x: int, y: int):
        if self._applying:
            return
        if self._confirm:
            self._confirm.cancel_debounce()
        self._last_dragged_idx = idx
        if 0 <= idx < len(self._cards):
            self._cards[idx].set_position_silent(x, y)

    def _on_preview_drag_end(self):
        idx = self._last_dragged_idx
        self._last_dragged_idx = -1
        before = self._drag_undo_state
        self._drag_undo_state = None

        if before is not None and 0 <= idx < len(self._monitors):
            mon = self._monitors[idx]
            self._ownership.own(mon.name)

            # Clear positional keywords (like "auto") so that
            # Hyprland respects the explicit numeric x,y coordinates from the drag.
            mon.position = None
            self._pin_auto_positions(mon)
            if self._commit_to_hyprland(before):
                self._push_undo_from(before)

    def _on_refresh(self, _button):
        self._resync_timer.cancel()
        old_names = [m.name for m in self._monitors]

        # The reload re-reads live IPC and re-applies the saved config, which
        # flattens unsaved extra-field edits (IPC reports vrr as a bool, etc.)
        # and resets ownership to the disk set. Capture pending edits first so
        # we can layer them back on afterward.
        was_dirty = self.is_dirty()
        pending = {
            m.name: copy.deepcopy(m) for m in self._monitors if self._ownership.is_owned(m.name)
        }
        prev_owned = self._ownership.snapshot()

        self._reload_monitors()

        if was_dirty:
            # Restore the user's unsaved edits and ownership. _reload_monitors
            # leaves _saved_monitors untouched, so keeping (not re-snapshotting)
            # the baseline is what preserves the dirty flag across a refresh.
            by_name = {m.name: m for m in self._monitors}
            for name, edited in pending.items():
                mon = by_name.get(name)
                if mon is not None:
                    self._copy_editable_fields(edited, mon)
            self._ownership.restore(prev_owned)
        else:
            # No pending edits — adopt the freshly-read state as the new
            # baseline. This also clears any phantom dirty from a monitor that
            # came back on a different connector (which renames its ownership
            # key while the old snapshot still holds the old name).
            self._save_snapshot()
            self._save_confirmed_snapshot()

        # Push in place when the connector set is unchanged so any expanded
        # Advanced expander stays open; only rebuild when monitors actually
        # appeared, disappeared, or reordered.
        if self._cards and [m.name for m in self._monitors] == old_names:
            self._push_to_ui()
        else:
            self._rebuild()
        self._on_monitors_changed()

    # -- Confirm/revert callbacks --

    def _on_confirmed(self):
        self._save_confirmed_snapshot()
        self._remember_active_preset()
        # Update UI state without re-triggering the confirm flow —
        # the page is still dirty (unsaved to disk) but the IPC change
        # has been accepted, so the banner should stay hidden.
        self._update_card_states()
        self._notify_dirty()
        self._update_gap_warning()

    def _remember_active_preset(self):
        """Store the current layout under the active preset once it has been accepted."""
        self._drop_broken_preset()
        self._presets.remember(self._active_preset, self._monitors, self._RESTORABLE_FIELDS)
        self._presets.save()

    def _drop_broken_preset(self):
        """Fall back to "none" when the accepted layout is no longer the active preset.

        E.g. DP-1 turned back on under "only:DP-2". The preset's last valid slot
        stays intact.
        """
        if not matches_preset(self._active_preset, self._monitors):
            self._select_preset(NO_PRESET)
        self._confirmed_preset = self._active_preset

    def _revert_monitors(self):
        if not self._confirmed_monitors:
            return
        self._applying = True
        try:
            # Even if this fails the page returns to the confirmed layout, so the
            # one the user didn't keep can't be saved.
            self._send_monitors(self._confirmed_monitors, _("Monitor revert failed"))
            self._monitors = copy.deepcopy(self._confirmed_monitors)
            self._snap_scales()
            self._select_preset(self._confirmed_preset)
            # Update in place — a full rebuild would collapse the Advanced expander.
            self._push_to_ui()
        finally:
            self._applying = False
        self._on_monitors_changed()
        self._schedule_resync()

    # -- Public interface --

    def confirm_changes(self):
        """Accept the current monitor configuration (e.g. when navigating away)."""
        if self._confirm:
            self._confirm.confirm()

    def is_confirm_pending(self) -> bool:
        # True while a monitor change is mid-confirm (debounce or 15s
        # countdown). Auto-save defers writes during this window —
        # otherwise a broken config would land on disk before the user
        # has a chance to keep or revert, and mark_saved() would cancel
        # the auto-revert.
        return self._confirm is not None and self._confirm.is_pending

    def _needs_confirm(self) -> bool:
        """Whether Hyprland holds an unsaved monitor change the user hasn't kept yet.

        A color profile is only written on save, never sent live, so choosing
        one leaves nothing to revert and doesn't start the countdown.
        """
        return self.is_dirty() and lines_from_monitors(
            self._monitors, for_live_apply=True
        ) != lines_from_monitors(self._confirmed_monitors, for_live_apply=True)

    def _save_snapshot(self):
        self._saved_monitors = copy.deepcopy(self._monitors)

    def _save_confirmed_snapshot(self):
        self._confirmed_monitors = copy.deepcopy(self._monitors)

    def is_dirty(self) -> bool:
        managed = [m for m in self._monitors if self._ownership.is_owned(m.name)]
        saved = [m for m in self._saved_monitors if self._ownership.is_saved(m.name)]
        return sorted(lines_from_monitors(managed)) != sorted(lines_from_monitors(saved))

    def iter_pending_changes(self) -> Iterator[PendingChange]:
        if not self.is_dirty():
            return
        saved_by_name = {m.name: m for m in self._saved_monitors}
        for mon in self._monitors:
            is_owned = self._ownership.is_owned(mon.name)
            was_saved = self._ownership.is_saved(mon.name)
            baseline = saved_by_name.get(mon.name)
            if is_owned and not was_saved:
                kind, subtitle = "added", self._summarize_monitor(mon)
            elif was_saved and not is_owned:
                kind, subtitle = "removed", _("remove from managed config")
            elif (
                is_owned
                and baseline is not None
                and lines_from_monitors([mon]) != lines_from_monitors([baseline])
            ):
                kind, subtitle = "modified", self._diff_monitor(baseline, mon)
            else:
                continue
            yield PendingChange(
                category="Monitors",
                title=self._monitor_label(mon),
                subtitle=subtitle,
                kind=kind,
                revert=lambda m=mon: self._discard_monitor(m),
                navigate_to="monitors",
                icon=MONITORS_ICON,
            )

    @staticmethod
    def _monitor_label(mon: MonitorState) -> str:
        desc = f"{mon.make} {mon.model}".strip()
        return f"{mon.name} — {desc}" if desc else mon.name

    @staticmethod
    def _summarize_monitor(mon: MonitorState) -> str:
        if mon.disabled:
            return _("disabled")
        return (
            f"{mon.width}x{mon.height}@{mon.refresh_rate:.0f}Hz · "
            f"{mon.x},{mon.y} · {_('scale')} {mon.scale:g}"
        )

    @staticmethod
    def _diff_monitor(baseline: MonitorState, current: MonitorState) -> str:
        diffs: list[str] = []
        if baseline.disabled != current.disabled:
            diffs.append(_("disabled") if current.disabled else _("re-enabled"))
        if (baseline.width, baseline.height) != (current.width, current.height):
            diffs.append(f"{baseline.width}x{baseline.height} → {current.width}x{current.height}")
        if abs(baseline.refresh_rate - current.refresh_rate) > 0.01:
            diffs.append(f"{baseline.refresh_rate:.0f}Hz → {current.refresh_rate:.0f}Hz")
        if (baseline.x, baseline.y) != (current.x, current.y):
            diffs.append(f"{_('pos')} {baseline.x},{baseline.y} → {current.x},{current.y}")
        if abs(baseline.scale - current.scale) > 1e-6:
            diffs.append(f"{_('scale')} {baseline.scale:g} → {current.scale:g}")
        if baseline.transform != current.transform:
            diffs.append(f"{_('rotate')} {baseline.transform} → {current.transform}")
        if (baseline.mirror_of or "") != (current.mirror_of or ""):
            diffs.append(f"{_('mirror')} {baseline.mirror_of or '—'} → {current.mirror_of or '—'}")
        return " · ".join(diffs) if diffs else _("updated")

    def dirty_count(self) -> int:
        """Count individual monitors with unsaved changes."""
        saved_by_name = {m.name: m for m in self._saved_monitors}
        count = 0
        for mon in self._monitors:
            is_owned = self._ownership.is_owned(mon.name)
            was_saved = self._ownership.is_saved(mon.name)
            if is_owned != was_saved:
                count += 1
                continue
            if not is_owned:
                continue
            baseline = saved_by_name.get(mon.name)
            if baseline is None:
                count += 1
            elif lines_from_monitors([mon]) != lines_from_monitors([baseline]):
                count += 1
        return count

    def mark_saved(self):
        self._ownership.mark_saved()
        self._pinned.clear()
        self._save_snapshot()
        self._save_confirmed_snapshot()
        self._remember_active_preset()
        if self._confirm:
            self._confirm.cancel()
        if self._content_box is not None:
            self._update_card_states()

    def discard(self):
        if not self._saved_monitors or not self.is_dirty():
            return
        self._applying = True
        try:
            if not self._send_monitors(self._saved_monitors, _("Monitor discard failed")):
                return
            self._ownership.discard_all()
            self._pinned.clear()
            self._monitors = copy.deepcopy(self._saved_monitors)
            self._snap_scales()
            self._save_confirmed_snapshot()
            # Update in place — a full rebuild would collapse the Advanced expander
            # and any other transient UI state (matches _revert_monitors behaviour).
            self._push_to_ui()
        finally:
            self._applying = False
        self._on_monitors_changed()
        self._schedule_resync()

    def reload_from_saved(self):
        """Re-read ownership from the config file and rebuild.

        Called after profile activation — the config file has changed but
        Hyprland may not fire a monitor change event if only ownership differs.
        """
        self._resync_timer.cancel()
        self._reload_monitors()
        self._save_snapshot()
        self._save_confirmed_snapshot()
        self._drop_broken_preset()
        if self._content_box is not None:
            self._rebuild()

    def get_search_entries(self) -> list[dict]:
        """Collect searchable fields from all monitor cards (deduplicated)."""
        seen = set()
        entries = []
        for card in self._cards:
            for title, description in card.searchable_fields:
                if title in seen:
                    continue
                seen.add(title)
                entries.append(
                    {
                        "key": title.lower().replace(" ", "_"),
                        "label": title,
                        "description": description,
                        "_group_id": "monitors",
                        "_group_label": _("Monitors"),
                        "_section_label": "",
                    }
                )
        return entries

    def get_monitor_lines(self) -> list[str]:
        managed = [m for m in self._monitors if self._ownership.is_owned(m.name)]
        return [f"monitor = {line}" for line in lines_from_monitors(managed)]
