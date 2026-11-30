import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gtk

from superlight.common_windows import Window
from superlight.window_providers.base import WindowProvider

try:
    gi.require_version("GdkX11", "3.0")
    from gi.repository import GdkX11
except (ImportError, ValueError):
    GdkX11 = None

try:
    gi.require_version("Wnck", "3.0")
    from gi.repository import Wnck
except (ImportError, ValueError):
    Wnck = None


class X11Provider(WindowProvider):
    """Reads the windows of any X11 desktop, through EWMH as implemented by libwnck."""

    can_close_window = True

    def is_available(self):
        if Wnck is None or GdkX11 is None:
            return False
        display = Gdk.Display.get_default()
        # In a Wayland session there is an XWayland display, but it only lists the X11 applications
        if not isinstance(display, GdkX11.X11Display):
            return False
        return Wnck.Screen.get_default() is not None

    def read_windows(self):
        if Wnck is None:
            return []
        screen = Wnck.Screen.get_default()
        if screen is None:
            return []
        screen.force_update()
        windows = []
        for window in screen.get_windows():
            # Only normal windows: no panels, desktop, menus or tooltips
            if window.get_window_type() != Wnck.WindowType.NORMAL or window.is_skip_tasklist():
                continue
            pid = window.get_pid()
            windows.append(Window(window.get_xid(), window.get_name() or "",
                                  window.get_class_group_name() or "",
                                  window.get_class_instance_name() or "",
                                  pid if pid > 0 else -1))
        return windows

    def close_window(self, window_id):
        if Wnck is None:
            return False
        try:
            window = Wnck.Window.get(int(window_id))
        except (TypeError, ValueError):
            return False
        if window is None:
            return False
        window.close(Gtk.get_current_event_time())
        return True
