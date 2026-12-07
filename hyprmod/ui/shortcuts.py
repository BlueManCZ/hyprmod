"""Keyboard shortcuts overlay — standard GNOME ``Gtk.ShortcutsWindow``.

Built from an XML template via ``Gtk.Builder``; the translated values are
XML-escaped before formatting so markup characters cannot break parsing. The window is
attached to the main window with ``set_help_overlay()``, which automatically
wires the ``win.show-help-overlay`` action.
"""

from gi.repository import GLib, Gtk

from hyprmod.i18n import _

# Each ``<GtkShortcutsShortcut>`` pairs an accelerator (GTK accelerator syntax)
# with a user-facing title. Keep this list in sync with ``_setup_shortcuts`` in
# ``window.py`` — the action registration is the source of truth, this overlay
# is documentation.
SHORTCUTS_UI = """<?xml version="1.0" encoding="UTF-8"?>
<interface>
  <object class="GtkShortcutsWindow" id="shortcuts_window">
    <property name="modal">true</property>
    <child>
      <object class="GtkShortcutsSection">
        <property name="section-name">shortcuts</property>
        <property name="max-height">10</property>
        <child>
          <object class="GtkShortcutsGroup">
            <property name="title">{general}</property>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="accelerator">&lt;Control&gt;s</property>
                <property name="title">{save_changes}</property>
              </object>
            </child>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="accelerator">&lt;Control&gt;z</property>
                <property name="title">{undo}</property>
              </object>
            </child>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="accelerator">&lt;Control&gt;&lt;Shift&gt;z</property>
                <property name="title">{redo}</property>
              </object>
            </child>
          </object>
        </child>
        <child>
          <object class="GtkShortcutsGroup">
            <property name="title">{search}</property>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="accelerator">&lt;Control&gt;f</property>
                <property name="title">{search_options}</property>
              </object>
            </child>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="accelerator">Escape</property>
                <property name="title">{close_search}</property>
              </object>
            </child>
          </object>
        </child>
        <child>
          <object class="GtkShortcutsGroup">
            <property name="title">{help}</property>
            <child>
              <object class="GtkShortcutsShortcut">
                <property name="accelerator">&lt;Control&gt;question F1</property>
                <property name="title">{show_shortcuts}</property>
              </object>
            </child>
          </object>
        </child>
      </object>
    </child>
  </object>
</interface>
"""


def build_shortcuts_window() -> Gtk.ShortcutsWindow:
    """Construct the keyboard shortcuts overlay from the XML template."""

    def escape(message: str) -> str:
        return GLib.markup_escape_text(message)

    xml = SHORTCUTS_UI.format(
        general=escape(_("General")),
        save_changes=escape(_("Save changes")),
        undo=escape(_("Undo last change")),
        redo=escape(_("Redo change")),
        search=escape(_("Search")),
        search_options=escape(_("Search options")),
        close_search=escape(_("Close search")),
        help=escape(_("Help")),
        show_shortcuts=escape(_("Show keyboard shortcuts")),
    )
    builder = Gtk.Builder.new_from_string(xml, -1)
    window = builder.get_object("shortcuts_window")
    if not isinstance(window, Gtk.ShortcutsWindow):
        raise RuntimeError("Failed to build Gtk.ShortcutsWindow from template")
    return window
