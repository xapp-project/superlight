from abc import ABC, abstractmethod

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib

from superlight.common_windows import Window


class WindowProvider(ABC):
    """A desktop-specific source of the open windows.

    A provider knows how to read the windows of one environment and, when possible, how to close one of them.
    The Apps page uses provider.read_windows_async() to stay responsive, and falls back to grouping processes
    when no provider is available."""

    # True when close_window() can close one window without touching the other windows of the application
    can_close_window = False

    @abstractmethod
    def is_available(self):
        """Returns True if this provider can read the windows of the current session."""

    @abstractmethod
    def read_windows(self):
        """Returns the open windows as a list of Window, or an empty list if they can't be read."""

    def read_windows_async(self, callback):
        """Reads the windows in an idle callback, then calls callback with the list.

        Providers whose read is slow can override this to do the work in a background thread."""
        def run():
            try:
                windows = self.read_windows()
            except Exception:
                windows = []
            callback(windows)
            return GLib.SOURCE_REMOVE
        GLib.idle_add(run)

    def close_window(self, window_id):
        """Closes one window. Returns False when this provider can't close a single window."""
        return False
