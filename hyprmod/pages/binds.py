"""Keybind management page — categorized list with override support."""

import copy
from collections.abc import Iterator
from html import escape as html_escape

from gi.repository import Adw, GLib, Gtk
from hyprland_config import BindData, parse_bind_line
from hyprland_socket import HyprlandError

from hyprmod.binds import (
    CATEGORY_BY_ID,
    DISPATCHER_CATEGORIES,
    OPAQUE_LUA_DISPATCHER,
    OverrideTracker,
    categorize_bind,
    enrich_lua_binds,
    format_bind_action,
    live_bind_to_data,
)
from hyprmod.binds.dialog import BindEditDialog
from hyprmod.core import config
from hyprmod.core.ownership import SavedList
from hyprmod.core.pending import PendingChange
from hyprmod.core.undo import BindsUndoEntry
from hyprmod.i18n import _, ngettext
from hyprmod.pages.section import SectionPage
from hyprmod.ui import clear_children, make_inline_hint, make_page_layout, try_with_toast
from hyprmod.ui.empty_state import EmptyState
from hyprmod.ui.icons import BINDS_ICON
from hyprmod.ui.row_actions import RowActions


def _bind_action_text(bind: BindData) -> str:
    if bind.dispatcher == OPAQUE_LUA_DISPATCHER:
        return _("Lua callback (read-only)")
    action = format_bind_action(bind.bind_type, bind.dispatcher, bind.arg)
    if not BindEditDialog.can_represent(bind):
        return _("{action} (read-only)").format(action=action)
    return action


class BindsPage(SectionPage):
    """Builds the keybinds management page with categorized layout."""

    def __init__(self, window, on_dirty_changed=None, push_undo=None, saved_sections=None):
        super().__init__(window, on_dirty_changed, push_undo)
        self._hypr_binds: list[BindData] = []
        self._search_term: str = ""
        self._group_widgets: dict[str, Adw.PreferencesGroup] = {}
        self._row_widgets: list[tuple[Adw.ActionRow, BindData, bool]] = []
        self._content_box: Gtk.Box
        self._scrolled: Gtk.ScrolledWindow
        self._search_entry: Gtk.SearchEntry
        self._search_bar: Gtk.SearchBar
        self._search_btn: Gtk.ToggleButton
        self._overrides: OverrideTracker
        self._owned_binds: SavedList[BindData]
        self._load_binds(saved_sections)

    def _apply_bind_live(self, bind: BindData) -> bool:
        """Register a bind in the running Hyprland instance.

        ``bindm`` rejects a trailing comma (``bind: too many args``) so the
        argument is only appended when present. Other bind variants tolerate
        either form.
        """
        value = f"{bind.mods_str}, {bind.key}, {bind.dispatcher}"
        if bind.arg:
            value += f", {bind.arg}"
        return try_with_toast(
            self._window.show_bug_toast,
            _("Bind failed"),
            lambda: self._window.hypr.keyword(bind.bind_type, value),
            catch=HyprlandError,
        )

    def _revert_bind_live(self, bind: BindData) -> bool:
        """Remove a bind from the running Hyprland instance."""
        return try_with_toast(
            self._window.show_bug_toast,
            _("Unbind failed"),
            lambda: self._window.hypr.keyword(
                config.KEYWORD_UNBIND, f"{bind.mods_str}, {bind.key}"
            ),
            catch=HyprlandError,
        )

    def _load_binds(self, saved_sections=None):
        live_binds = self._window.hypr.get_binds() or []
        all_hypr_binds = [live_bind_to_data(b) for b in live_binds]
        # Lua-mode IPC labels every bind ``__lua: <line>``; swap in real
        # dispatcher info from the parsed source so categorisation and
        # row labels match what the user actually configured.
        all_hypr_binds = enrich_lua_binds(all_hypr_binds, self._window.hypr.document)

        sections = saved_sections if saved_sections is not None else self._window.saved_sections
        bind_lines = config.collect_bind_section(sections)
        parsed_binds: list[BindData] = []
        for line in bind_lines:
            parsed = parse_bind_line(line)
            if parsed:
                parsed_binds.append(parsed)

        self._overrides = OverrideTracker(
            all_hypr_binds,
            managed_path=config.managed_path(),
            document=self._window.hypr.document,
        )
        self._overrides.parse_saved_overrides(parsed_binds)
        self._owned_binds = SavedList(parsed_binds, key=lambda b: b.to_line())

    # -- Undo / Redo --

    def _binds_key(self) -> list[str]:
        """Serialized representation of current binds state for comparison."""
        return [b.to_line() for b in self._owned_binds]

    def _capture_undo(self):
        """Snapshot binds + override state for undo."""
        return self._owned_binds.snapshot(), self._overrides.snapshot_session()

    def _undo_key(self):
        return self._binds_key()

    def _build_undo_entry(self, old, new):
        (old_items, old_baselines), old_overrides = old
        (new_items, new_baselines), new_overrides = new
        return BindsUndoEntry(
            old_items=old_items,
            new_items=new_items,
            old_baselines=old_baselines,
            new_baselines=new_baselines,
            old_session_overrides=old_overrides,
            new_session_overrides=new_overrides,
        )

    def restore_snapshot(self, items, baselines, session_overrides):
        """Restore binds state from an undo/redo snapshot.

        Each ``_apply_bind_live`` / ``_revert_bind_live`` call already
        toasts on failure via ``try_with_toast``, so we deliberately
        ignore their boolean returns: a single undo can touch dozens of
        binds and a per-bind toast cascade would drown the user. The
        first failure is signal enough — subsequent ones almost always
        share a root cause.
        """
        # Undo live: unbind all current owned, restore overridden originals
        for b in self._owned_binds:
            self._revert_bind_live(b)
        for orig in self._overrides.snapshot_session().values():
            self._apply_bind_live(orig)

        # Restore internal state
        self._owned_binds.restore(items, baselines)
        self._overrides.restore_session(session_overrides)

        # Redo live: unbind restored override originals, bind all restored
        for orig in session_overrides.values():
            self._revert_bind_live(orig)
        for b in items:
            self._apply_bind_live(b)

        self._rebuild_list()
        self._notify_dirty()

    def build(self, header: Adw.HeaderBar | None = None) -> Adw.ToolbarView:
        page_header = header or Adw.HeaderBar()

        add_btn = Gtk.Button(icon_name="list-add-symbolic")
        add_btn.set_tooltip_text(_("Add keybind"))
        add_btn.connect("clicked", self._on_add)
        page_header.pack_start(add_btn)

        self._search_btn = Gtk.ToggleButton(icon_name="system-search-symbolic")
        self._search_btn.set_tooltip_text(_("Search keybinds"))
        self._search_btn.connect("toggled", self._on_search_toggled)
        page_header.pack_end(self._search_btn)

        toolbar_view, page_box, self._content_box, self._scrolled = make_page_layout(
            header=page_header
        )

        self._search_entry = Gtk.SearchEntry()
        self._search_entry.set_placeholder_text(_("Filter keybinds\u2026"))
        self._search_entry.connect("search-changed", self._on_search_changed)
        self._search_bar = Gtk.SearchBar()
        self._search_bar.set_child(self._search_entry)
        self._search_bar.connect_entry(self._search_entry)
        page_box.prepend(self._search_bar)

        self._rebuild_list()

        return toolbar_view

    # -- List building --

    def _refilter_hypr_binds(self):
        self._hypr_binds = self._overrides.filter_hypr_binds(self._owned_binds)  # type: ignore[arg-type]

    def _rebuild_list(self):
        self._refilter_hypr_binds()
        has_hypr_binds = bool(self._hypr_binds)

        vadj = self._scrolled.get_vadjustment()
        scroll_pos = vadj.get_value() if vadj else 0

        clear_children(self._content_box)

        self._group_widgets.clear()
        self._row_widgets.clear()

        categories: dict[str, list[tuple[BindData, bool, int]]] = {}
        for cat in DISPATCHER_CATEGORIES:
            categories[cat["id"]] = []

        for i, bind in enumerate(self._owned_binds):
            cat_id = categorize_bind(bind.bind_type, bind.dispatcher)
            if cat_id not in categories:
                cat_id = "advanced"
            categories[cat_id].append((bind, True, i))

        owned_combos = {b.combo for b in self._owned_binds}
        for bind in self._hypr_binds:
            if bind.combo in owned_combos:
                continue
            cat_id = categorize_bind(bind.bind_type, bind.dispatcher)
            if cat_id not in categories:
                cat_id = "advanced"
            categories[cat_id].append((bind, False, -1))

        # Info note for locked binds
        if has_hypr_binds:
            self._content_box.append(
                make_inline_hint(
                    _(
                        "Locked keybinds come from your hyprland.conf. "
                        "Supported keybinds can be overridden with the edit button."
                    )
                )
            )

        for cat in DISPATCHER_CATEGORIES:
            binds_in_cat = categories.get(cat["id"], [])
            if not binds_in_cat:
                continue

            group = Adw.PreferencesGroup(title=_(cat["label"]))
            group.set_description(
                ngettext("1 keybind", "{n} keybinds", len(binds_in_cat)).format(n=len(binds_in_cat))
            )

            add_btn = Gtk.Button(icon_name="list-add-symbolic")
            add_btn.set_valign(Gtk.Align.CENTER)
            add_btn.add_css_class("flat")
            add_btn.set_tooltip_text(
                _("Add keybind to {category}").format(category=_(cat["label"]))
            )
            add_btn.connect("clicked", lambda _btn, cid=cat["id"]: self._on_add(category=cid))
            group.set_header_suffix(add_btn)

            for bind, editable, index in binds_in_cat:
                row = self._make_bind_row(bind, editable=editable, index=index, icon=cat["icon"])
                group.add(row)
                self._row_widgets.append((row, bind, editable))

            self._group_widgets[cat["id"]] = group
            self._content_box.append(group)

        if not self._row_widgets:
            self._content_box.append(
                EmptyState(
                    title=_("No Keybinds"),
                    description=(
                        _(
                            "Bind keys to launch apps, switch workspaces, or trigger "
                            "any Hyprland dispatcher."
                        )
                    ),
                    icon_name=BINDS_ICON,
                    primary_action=(_("Add Keybind…"), self._on_add),
                )
            )

        if vadj and scroll_pos > 0:
            GLib.idle_add(lambda: vadj.set_value(scroll_pos) or False)

        self._apply_filter()

    def _make_bind_row(
        self, bind: BindData, editable: bool, index: int = -1, icon: str = ""
    ) -> Adw.ActionRow:
        shortcut = bind.format_shortcut()
        edit_supported = BindEditDialog.can_represent(bind)
        action_str = _bind_action_text(bind)

        row = Adw.ActionRow(
            title=html_escape(shortcut),
            subtitle=html_escape(action_str),
        )

        if icon:
            prefix_icon = Gtk.Image.new_from_icon_name(icon)
            prefix_icon.set_opacity(0.6)
            row.add_prefix(prefix_icon)

        if not editable:
            row.add_css_class("option-default")

            if edit_supported:
                override_btn = Gtk.Button(icon_name="document-edit-symbolic")
                override_btn.set_valign(Gtk.Align.CENTER)
                override_btn.add_css_class("flat")
                override_btn.set_tooltip_text(_("Override this keybind"))
                override_btn.connect("clicked", lambda _btn, b=bind: self._on_override(b))
                row.add_suffix(override_btn)

            lock_icon = Gtk.Image.new_from_icon_name("changes-prevent-symbolic")
            if not edit_supported:
                lock_icon.set_tooltip_text(_("HyprMod cannot safely edit this keybind"))
            lock_icon.set_opacity(0.4)
            row.add_suffix(lock_icon)
            row.set_opacity(0.65)
        else:
            if edit_supported:
                row.set_activatable(True)
                row.connect("activated", lambda _row, idx=index: self._on_edit_at(idx))

            is_dirty = self._owned_binds.is_item_dirty(index)
            is_saved = self._owned_binds.get_baseline(index) is not None

            actions = RowActions(
                row,
                on_discard=lambda idx=index: self._discard_bind_at(idx),
                on_reset=lambda idx=index: self._on_delete_at(idx),
            )
            row.add_suffix(actions.box)

            actions.update(
                is_managed=True,
                is_dirty=is_dirty,
                is_saved=is_saved,
            )

            if edit_supported:
                row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            else:
                lock_icon = Gtk.Image.new_from_icon_name("changes-prevent-symbolic")
                lock_icon.set_tooltip_text(_("HyprMod cannot safely edit this keybind"))
                lock_icon.set_opacity(0.4)
                row.add_suffix(lock_icon)

        return row

    # -- Search --

    def _on_search_toggled(self, btn):
        self._search_bar.set_search_mode(btn.get_active())
        if btn.get_active():
            self._search_entry.grab_focus()
        else:
            self._search_entry.set_text("")

    def _on_search_changed(self, entry):
        self._search_term = entry.get_text().strip().lower()
        self._apply_filter()

    def _apply_filter(self):
        term = self._search_term
        for cat_id, group in self._group_widgets.items():
            visible_count = 0
            for row, bind, _editable in self._row_widgets:
                if row.get_parent() is None:
                    continue
                row_cat = categorize_bind(bind.bind_type, bind.dispatcher)
                if row_cat != cat_id:
                    continue
                if not term:
                    row.set_visible(True)
                    visible_count += 1
                else:
                    shortcut = bind.format_shortcut().lower()
                    action = _bind_action_text(bind).lower()
                    cat_label = _(CATEGORY_BY_ID.get(cat_id, {}).get("label", "")).lower()
                    if term in shortcut or term in action or term in cat_label:
                        row.set_visible(True)
                        visible_count += 1
                    else:
                        row.set_visible(False)
            group.set_visible(visible_count > 0)

    # -- Duplicate detection --

    def _find_conflicts(self, bind: BindData, exclude_idx: int = -1) -> list[BindData]:
        target = bind.combo
        conflicts = []
        for i, b in enumerate(self._owned_binds):
            if i == exclude_idx:
                continue
            if b.combo == target:
                conflicts.append(b)
        for b in self._hypr_binds:
            if b.combo == target:
                conflicts.append(b)
        return conflicts

    # -- Add / Edit / Delete --

    def _on_add(self, _button=None, category: str = ""):
        owned_binds = self._owned_binds

        def on_apply(bind):
            with self._undo_track():
                self._apply_bind_live(bind)
                owned_binds.append_new(bind)
            self._notify_dirty()
            self._rebuild_list()

        dialog = BindEditDialog(
            window=self._window,
            initial_category=category,
            on_apply=on_apply,
            conflict_finder=lambda candidate: self._find_conflicts(candidate),
        )
        dialog.present(self._window)

    def _on_edit_at(self, idx):
        owned_binds = self._owned_binds
        if idx < 0 or idx >= len(owned_binds):
            return
        bind = owned_binds[idx]
        if not BindEditDialog.can_represent(bind):
            return

        def on_apply(new_bind):
            with self._undo_track():
                self._revert_bind_live(bind)
                self._apply_bind_live(new_bind)
                owned_binds[idx] = new_bind
            self._notify_dirty()
            self._rebuild_list()

        dialog = BindEditDialog(
            bind=bind,
            window=self._window,
            on_apply=on_apply,
            conflict_finder=lambda candidate: self._find_conflicts(candidate, exclude_idx=idx),
        )
        dialog.present(self._window)

    def _on_override(self, hypr_bind):
        if not BindEditDialog.can_represent(hypr_bind):
            return
        owned_binds = self._owned_binds
        overrides = self._overrides
        owned = copy.deepcopy(hypr_bind)
        hypr_c = hypr_bind.combo

        def on_apply(new_bind):
            with self._undo_track():
                self._revert_bind_live(hypr_bind)
                self._apply_bind_live(new_bind)
                owned_binds.append_new(new_bind)
                idx = len(owned_binds) - 1
                overrides.add_override(idx, hypr_bind)
            self._notify_dirty()
            self._rebuild_list()

        dialog = BindEditDialog(
            bind=owned,
            window=self._window,
            on_apply=on_apply,
            conflict_finder=lambda candidate: [
                c for c in self._find_conflicts(candidate) if c.combo != hypr_c
            ],
        )
        dialog.present(self._window)

    def _on_delete_at(self, idx):
        if idx < 0 or idx >= len(self._owned_binds):
            return
        with self._undo_track():
            removed = self._owned_binds.pop_at(idx)
            self._revert_bind_live(removed)
            original = self._overrides.remove_at(idx, removed_bind=removed)
            if original:
                self._apply_bind_live(original)
        self._notify_dirty()
        self._rebuild_list()

    # -- Dirty state --

    def _discard_bind_at(self, idx: int):
        """Revert a single bind to its saved state."""
        baseline = self._owned_binds.get_baseline(idx)
        if baseline is None:
            # New bind — discard means delete
            self._on_delete_at(idx)
            return
        # Revert to saved version — _undo_track handles pop-or-push
        with self._undo_track():
            current = self._owned_binds[idx]
            self._revert_bind_live(current)
            self._apply_bind_live(baseline)
            self._owned_binds.discard_at(idx)
        self._notify_dirty()
        self._rebuild_list()

    def is_dirty(self) -> bool:
        return self._owned_binds.is_dirty()

    def mark_saved(self):
        self._owned_binds.mark_saved()
        self._overrides.mark_saved(self._owned_binds)  # type: ignore[arg-type]
        self._rebuild_list()

    def reload_from_live(self):
        """Re-read binds from Hyprland and reset baselines.

        Used after profile activation to sync with the new live state.
        """
        self._load_binds()
        self._rebuild_list()

    def discard(self):
        saved_lines = self._owned_binds.saved_set
        current_lines = {b.to_line() for b in self._owned_binds}

        for b in self._owned_binds:
            if b.to_line() not in saved_lines:
                self._revert_bind_live(b)
        for b in self._owned_binds.saved:
            if b.to_line() not in current_lines:
                self._apply_bind_live(b)

        self._owned_binds.discard_all()

        for original in self._overrides.clear_session_overrides():
            self._apply_bind_live(original)

        self._rebuild_list()

    def get_bind_lines(self) -> list[str]:
        return self._overrides.get_bind_lines(self._owned_binds)  # type: ignore[arg-type]

    # ── Pending changes ──

    def iter_pending_changes(self) -> Iterator[PendingChange]:
        if not self.is_dirty():
            return
        current_lines: set[str] = set()
        for idx, bind in enumerate(self._owned_binds):
            current_lines.add(bind.to_line())
            baseline = self._owned_binds.get_baseline(idx)
            if baseline is None:
                shortcut = bind.format_shortcut() or _("(no shortcut)")
                yield PendingChange(
                    category="Keybinds",
                    title=shortcut,
                    subtitle=f"{_('new')} · {bind.format_action()}",
                    kind="added",
                    revert=lambda i=idx: self._discard_bind_at(i),
                    navigate_to="binds",
                    icon=BINDS_ICON,
                )
                continue
            if not self._owned_binds.is_item_dirty(idx):
                continue
            old_shortcut = baseline.format_shortcut() or _("(none)")
            new_shortcut = bind.format_shortcut() or _("(none)")
            if old_shortcut == new_shortcut:
                subtitle = f"{baseline.format_action()} → {bind.format_action()}"
            else:
                subtitle = f"{old_shortcut} → {new_shortcut}"
            yield PendingChange(
                category="Keybinds",
                title=new_shortcut,
                subtitle=subtitle,
                kind="modified",
                revert=lambda i=idx: self._discard_bind_at(i),
                navigate_to="binds",
                icon=BINDS_ICON,
            )
        for saved_bind in self._owned_binds.saved:
            if saved_bind.to_line() not in current_lines:
                shortcut = saved_bind.format_shortcut() or _("(none)")
                yield PendingChange(
                    category="Keybinds",
                    title=shortcut,
                    subtitle=f"{_('deleted')} · {saved_bind.format_action()}",
                    kind="removed",
                    revert=lambda b=saved_bind: self._restore_deleted(b),
                    navigate_to="binds",
                    icon=BINDS_ICON,
                )

    def _restore_deleted(self, bind: BindData) -> None:
        """Re-insert a previously-deleted saved bind at its saved position.

        Pushes a single undo entry, replays the bind to the running
        compositor, and repaints the list — a pure delete-then-restore
        round trip leaves the page non-dirty.
        """
        with self._undo_track():
            self._apply_bind_live(bind)
            self._owned_binds.restore_deleted(bind)
        self._notify_dirty()
        self._rebuild_list()
