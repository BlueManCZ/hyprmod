"""Startup screen shown when the Hyprland config can't be read.

Every page is built from the parsed config, so a config the parser
rejects leaves nothing to show. This window takes the main window's
place for that launch, reports what the parser said, and offers a retry
once the file has been fixed or the missing Lua interpreter installed.
"""

from collections.abc import Callable

from gi.repository import Adw, GLib, Gtk
from hyprland_config import LuaNotFoundError, ParseError

from hyprmod.core.bug_report import build_bug_report_url
from hyprmod.i18n import _
from hyprmod.ui.empty_state import EmptyState


def build_config_error_window(
    application: Adw.Application,
    *,
    error: OSError | ParseError,
    on_retry: Callable[[], None],
) -> Adw.ApplicationWindow:
    """Build the error window for a config that failed to load."""
    window = Adw.ApplicationWindow(application=application, title="HyprMod")
    window.set_default_size(700, 500)

    view = Adw.ToolbarView()
    view.add_top_bar(Adw.HeaderBar())
    if isinstance(error, LuaNotFoundError):
        # No bug report button: the fix is a package on the user's system.
        content = EmptyState(
            title=_("Lua Is Not Installed"),
            description=_(
                "HyprMod needs the Lua interpreter to read your Hyprland config.\n\n"
                "Install it with your package manager (the package is usually called "
                "lua or lua5.4), then try again."
            ),
            icon_name="dialog-warning-symbolic",
            primary_action=(_("Try Again"), on_retry),
        )
    else:
        # The parser's own text already names the file and the offending line.
        message = str(error)
        content = EmptyState(
            title=_("Can't Read Your Config"),
            # Lua's "near <eof>" is invalid markup, which would blank the text.
            description=_("{message}\n\nFix the file, then try again.").format(
                message=GLib.markup_escape_text(message)
            ),
            icon_name="dialog-warning-symbolic",
            primary_action=(_("Try Again"), on_retry),
            secondary_action=(_("Report a Bug"), lambda: _report_bug(window, message)),
        )
    view.set_content(content)
    window.set_content(view)
    return window


def _report_bug(window: Gtk.Window, message: str) -> None:
    # No HyprlandState to ask for the running compositor version: it is
    # the object that failed to build.
    url = build_bug_report_url(title=message, body_extra=message)
    Gtk.UriLauncher.new(url).launch(window, None, None)
