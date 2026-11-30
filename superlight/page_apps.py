import os
import re
import signal

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio, GLib, GObject, Gtk, Pango

from superlight import MARGIN, _, format_value
from superlight.common_proc import process_stat
from superlight.common_process import ProcessTable
from superlight.common_windows import catalog, group_apps, group_windows


# The columns, as (key used in the settings, title, column number in the store, kind of value, shown by default)
COLUMNS = (("name", _("Name"), 2, "text", True),
           ("processes", _("Processes"), 3, "number", True),
           # Translators: Application
           ("started", _("Started"), 16, "time", False),
           ("cpu", _("CPU"), 4, "percent", True),
           ("cpu-time", _("CPU Time"), 10, "duration", False),
           ("memory", _("Memory"), 5, "size", True),
           ("swap", _("Swap"), 9, "total", False),
           ("disk-read", _("Disk Read"), 6, "rate", False),
           ("disk-write", _("Disk Write"), 7, "rate", False),
           ("disk-read-total", _("Disk Read Total"), 11, "total", False),
           ("disk-write-total", _("Disk Write Total"), 12, "total", False),
           ("gpu", _("GPU"), 8, "gpu", False),
           ("video-memory", _("Video Memory"), 13, "total", False),
           ("video-encoder", _("Video Encoder"), 14, "gpu", False),
           ("video-decoder", _("Video Decoder"), 15, "gpu", False))
# In the menu of the columns, a separator is added after each of these
GROUP_ENDS = ("started", "cpu-time", "swap", "disk-write-total")
KEYS = tuple(column[0] for column in COLUMNS)
DEFAULT_VISIBLE = tuple(column[0] for column in COLUMNS if column[4])
STORE_COLUMNS = {column[0]: column[2] for column in COLUMNS}
IO_KEYS = ("disk-read", "disk-write", "disk-read-total", "disk-write-total")
GPU_KEYS = ("gpu", "video-memory", "video-encoder", "video-decoder")
# The number of windows in the name of an application, as in "(2) Chrome"
WINDOW_COUNT = re.compile(r"^\(\d+\) ")
# The actions, as (signal, menu entry, question, warning, button of the question, title of the error). The question
# is None for actions that don't ask first.
ACTIONS = {"end": (signal.SIGTERM, _("End Application"), _('End "%s"?'),
                   _("All its processes will be asked to quit. They may lose unsaved work."), _("End Application"),
                   _("Could not end the application")),
           "kill": (signal.SIGKILL, _("Kill Application"), _('Kill "%s"?'),
                    _("All its processes will stop immediately. Unsaved work may be lost."), _("Kill Application"),
                    _("Could not kill the application")),
           "stop": (signal.SIGSTOP, _("Stop Application"), None, None, None, _("Could not stop the application")),
           "continue": (signal.SIGCONT, _("Continue Application"), None, None, None,
                        _("Could not continue the application"))}


def total(values):
    """Returns the sum of the values that are known (not -1), or -1 if none is."""
    known = [value for value in values if value >= 0]
    return sum(known) if known else -1


class AppsPage(ProcessTable, Gtk.Box):

    PREFIX = "apps"
    COLUMNS = COLUMNS
    KEYS = KEYS
    GROUP_ENDS = GROUP_ENDS
    DEFAULT_VISIBLE = DEFAULT_VISIBLE
    STORE_COLUMNS = STORE_COLUMNS
    ACTIONS = ACTIONS
    STOP_TOOLTIP = _("Pauses the application")

    def __init__(self, window, settings, scanner, provider):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0, border_width=MARGIN)
        self.window = window
        self.settings = settings
        self.scanner = scanner
        self.provider = provider   # None when no desktop can report its windows
        self.can_close_window = provider is not None and provider.can_close_window
        self.user = GLib.get_user_name()
        self.windows = []   # the windows that the provider reported in the last scan
        self.reading = False
        self.icon_theme = Gtk.IconTheme.get_default()
        self.members = {}   # the processes of each row, as (pid, start)
        self.counts = {}    # the number of processes of each row, and how many are stopped
        self.window_ids = {}   # the provider window of each row
        self.iters = {}     # the row of each application or window in the store
        self.parents = {}   # the application of each row, or None for an application
        self.group_children = {}   # the windows of each application
        self.signaled = set()   # the rows that were asked to end or were killed, and are still running
        self.search_text = ""
        # id, icon, name, number of processes, CPU, memory, disk read, disk write, GPU, swap, CPU time, disk read
        # total, disk write total, video memory, video encoder, video decoder, start time, number of stopped processes
        self.store = Gtk.TreeStore(str, Gio.Icon, str, int, float, GObject.TYPE_INT64, float, float, float,
                                   GObject.TYPE_INT64, float, GObject.TYPE_INT64, GObject.TYPE_INT64,
                                   GObject.TYPE_INT64, float, float, GObject.TYPE_INT64, int)
        self.filter = self.store.filter_new()
        self.filter.set_visible_func(self.matches_search)
        self.sorted_store = Gtk.TreeModelSort(model=self.filter)
        self.sorted_store.set_sort_func(STORE_COLUMNS["name"], self.sort_name)
        view = Gtk.TreeView(model=self.sorted_store, headers_visible=True)
        view.set_enable_search(False)
        view.connect("button-press-event", self.on_view_pressed)
        self.columns = {}
        for key, title, number, kind, _default in COLUMNS:
            renderer = Gtk.CellRendererText(ellipsize=Pango.EllipsizeMode.END, width_chars=12)
            column = Gtk.TreeViewColumn(title)
            if key == "name":
                icon_renderer = Gtk.CellRendererPixbuf()
                icon_renderer.set_property("stock-size", Gtk.IconSize.MENU)
                column.pack_start(icon_renderer, False)
                column.add_attribute(icon_renderer, "gicon", 1)
                column.set_cell_data_func(icon_renderer, self.style_icon)
            column.pack_start(renderer, True)
            column.set_cell_data_func(renderer, self.format_cell, (number, kind))
            if kind != "text":
                renderer.set_property("xalign", 1.0)
            column.set_sort_column_id(number)
            column.set_resizable(True)
            column.set_reorderable(True)
            column.set_expand(key == "name")
            column.key = key
            column.get_button().connect("button-press-event", self.on_header_pressed)
            self.columns[key] = column
            view.append_column(column)
        self.view = view
        view.set_expander_column(self.columns["name"])
        self.restore_columns()
        view.connect("columns-changed", self.on_columns_changed)
        sort_column = self.settings.get_string("apps-sort-column")
        self.sorted_store.set_sort_column_id(
            STORE_COLUMNS.get(sort_column, STORE_COLUMNS["memory"]),
            Gtk.SortType.ASCENDING if self.settings.get_boolean("apps-sort-order-ascending") else Gtk.SortType.DESCENDING)
        self.sorted_store.connect("sort-column-changed", self.on_sort_changed)
        self.selection = view.get_selection()
        self.selection.connect("changed", self.on_selected)
        scroll = Gtk.ScrolledWindow()
        scroll.set_overlay_scrolling(False)
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.set_shadow_type(Gtk.ShadowType.IN)
        scroll.add(view)
        self.pack_start(scroll, True, True, 0)

        bar = Gtk.Box(spacing=MARGIN, margin_top=MARGIN)
        self.search_entry = Gtk.SearchEntry(placeholder_text=_("Search"), width_chars=24)
        # Typing in the list goes to the search entry
        view.connect("key-press-event", lambda _view, event: self.search_entry.handle_event(event))
        self.search_entry.connect("search-changed", self.on_search_changed)
        self.search_entry.connect("stop-search", self.on_search_stopped)
        bar.pack_start(self.search_entry, True, True, 0)
        self.end_button = Gtk.Button(label=_("End Application"), sensitive=False)
        self.end_button.connect("clicked", lambda *_: self.signal_selected("end"))
        self.end_button.get_style_context().add_class("destructive-action")
        menu, self.action_items = self.actions_menu(("kill", "stop", "continue"))
        menu.connect("show", lambda *_: self.update_actions(self.action_items))
        self.more_button = Gtk.MenuButton(popup=menu, sensitive=False)
        self.more_button.set_image(Gtk.Image.new_from_icon_name("xsi-pan-down-symbolic", Gtk.IconSize.BUTTON))
        self.more_button.get_style_context().add_class("destructive-action")
        split = Gtk.Box()
        split.get_style_context().add_class("linked")
        split.pack_start(self.end_button, False, False, 0)
        split.pack_start(self.more_button, False, False, 0)
        bar.pack_end(split, False, False, 0)
        self.pack_start(bar, False, False, 0)

    def is_paused(self, model, iterator):
        count, stopped = self.counts.get(model.get_value(iterator, 0), (0, 0))
        return count > 0 and stopped == count   # all its processes are stopped

    def is_active(self, model, iterator):
        """Returns True if the window is running normally: not paused, and not asked to end."""
        return not self.is_paused(model, iterator) and model.get_value(iterator, 0) not in self.signaled

    def style_icon(self, _column, renderer, model, iterator, _data=None):
        renderer.set_property("sensitive", self.is_active(model, iterator))

    def format_cell(self, _column, renderer, model, iterator, data):
        number, kind = data
        value = model.get_value(iterator, number)
        # Paused: gray and italic. Asked to end and still running: crossed out. Applications: bold
        renderer.set_property("sensitive", self.is_active(model, iterator))
        renderer.set_property("style", Pango.Style.ITALIC if self.is_paused(model, iterator) else Pango.Style.NORMAL)
        renderer.set_property("strikethrough", model.get_value(iterator, 0) in self.signaled)
        renderer.set_property("weight", Pango.Weight.NORMAL)
        # A negative value means that the resources of this window can't be told apart from another one's
        renderer.set_property("text", "" if kind != "text" and value < 0 else format_value(kind, value))

    def sort_name(self, model, first, second, _data=None):
        """Sorts by the application name, without counting the number of windows as part of it."""
        first_name = WINDOW_COUNT.sub("", model[first][2])
        second_name = WINDOW_COUNT.sub("", model[second][2])
        return GLib.utf8_collate(first_name, second_name) or GLib.utf8_collate(model[first][2], model[second][2])

    def matches_search(self, model, iterator, _data=None):
        """Returns True if the row or one of its windows matches the search text (or if nothing is searched)."""
        if not self.search_text:
            return True
        if self.search_text in model[iterator][2].casefold():
            return True
        parent = model.iter_parent(iterator)
        if parent is not None and self.search_text in model[parent][2].casefold():
            return True
        child = model.iter_children(iterator)
        while child is not None:
            if self.search_text in model[child][2].casefold():
                return True
            child = model.iter_next(child)
        return False

    def on_search_changed(self, entry):
        self.search_text = entry.get_text().strip().casefold()
        self.filter.refilter()
        if self.search_text:
            self.view.expand_all()

    def on_selected(self, selection):
        selected = selection.get_selected()[1] is not None
        self.end_button.set_sensitive(selected)
        self.more_button.set_sensitive(selected)

    def features(self):
        """Returns what the scan has to read: the unit and command line to find the application of each process,
        and what the visible columns need."""
        wanted = {"unit", "command"}
        if self.columns["swap"].get_visible():
            wanted.add("swap")
        if any(self.columns[key].get_visible() for key in IO_KEYS):
            wanted.add("io")
        if any(self.columns[key].get_visible() for key in GPU_KEYS):
            wanted.add("gpu")
        return wanted

    def refresh(self):
        """Reads the windows of the desktop and their processes, or the running applications when no provider is
        available."""
        if self.reading:
            return
        self.reading = True
        if self.provider is not None:
            self.provider.read_windows_async(self.on_windows)
        else:
            self.scanner.request(self.features(), self.on_scanned)

    def on_windows(self, windows):
        self.windows = windows
        self.scanner.request(self.features(), self.on_scanned)

    def on_scanned(self, processes):
        self.reading = False
        if self.provider is not None:
            self.update(group_windows(processes, self.windows, self.user))
        else:
            self.update_processes(processes)

    def window_icon(self, window, members):
        """Returns the icon of a window, from its application, its class or instance, or from the program that
        owns it."""
        app = catalog().from_window(window, members)
        icon = app.icon if app is not None else None
        # A theme icon can have a name that this theme doesn't have, like a desktop entry of another desktop
        if isinstance(icon, Gio.ThemedIcon) and not any(self.icon_theme.has_icon(name) for name in icon.get_names()):
            icon = None
        if icon is not None:
            return icon
        names = [window.wm_class, window.instance]
        if members:
            names.extend((members[0].name, members[0].executable))
        for name in names:
            if not name:
                continue
            for icon_name in (name, name.lower()):
                if self.icon_theme.has_icon(icon_name):
                    return Gio.ThemedIcon.new(icon_name)
        return Gio.ThemedIcon.new("application-x-executable")

    @staticmethod
    def application_icon(app):
        """Returns the icon of an application, or a generic one if the desktop entry has none."""
        return app.icon or Gio.ThemedIcon.new("application-x-executable")

    @staticmethod
    def row_values(identifier, icon, name, members):
        """Returns the values of a row. A negative value means that it is not known for this row."""
        if not members:
            return (identifier, icon, name, -1, -1.0, -1, -1.0, -1.0, -1.0, -1, -1.0, -1, -1, -1, -1.0, -1.0,
                    -1, -1)
        return (identifier, icon, name, len(members),
                sum(process.cpu for process in members), sum(process.memory for process in members),
                total(process.disk_read for process in members), total(process.disk_write for process in members),
                min(100.0, total(process.gpu for process in members)), sum(process.swap for process in members),
                sum(process.cpu_time for process in members), total(process.disk_read_total for process in members),
                total(process.disk_write_total for process in members),
                total(process.video_memory for process in members),
                min(100.0, total(process.video_encoder for process in members)),
                min(100.0, total(process.video_decoder for process in members)),
                min(process.started for process in members),
                sum(1 for process in members if process.state in ("T", "t")))

    def update(self, groups):
        """Updates the rows of the tree in place, so that the selection and expanded applications stay."""
        rows = {}
        parents = {}
        group_children = {}
        self.members = {}
        self.counts = {}
        self.window_ids = {}
        for identifier, (name, members, windows) in groups.items():
            if len(windows) == 1:
                # A single window is just an item, not a group with one child
                window, window_members = windows[0]
                rows[identifier] = self.row_values(identifier, self.window_icon(window, members), name, members)
                parents[identifier] = None
                group_children[identifier] = []
                self.members[identifier] = [(process.pid, process.start) for process in members]
                self.counts[identifier] = (len(members), sum(1 for process in members if process.state in ("T", "t")))
                self.window_ids[identifier] = window.id
                continue
            # Windows that share the same process share its resources, and these can't be separated. For those
            # windows the columns stay empty instead of showing the whole application repeated.
            shares = {}
            for _window, window_members in windows:
                root = window_members[0].key if window_members else None
                shares[root] = shares.get(root, 0) + 1
            children = []
            for window, window_members in windows:
                key = "window:%s" % window.id
                root = window_members[0].key if window_members else None
                unknown = root is None or shares[root] > 1
                rows[key] = self.row_values(key, self.window_icon(window, window_members),
                                            window.title or window.wm_class or window.instance,
                                            [] if unknown else window_members)
                parents[key] = identifier
                children.append(key)
                self.members[key] = [(process.pid, process.start) for process in window_members]
                self.counts[key] = (len(window_members), sum(1 for process in window_members
                                                             if process.state in ("T", "t")))
                self.window_ids[key] = window.id
            rows[identifier] = self.row_values(identifier, self.window_icon(windows[0][0], members),
                                                "(%d) %s" % (len(windows), name), members)
            parents[identifier] = None
            group_children[identifier] = children
            self.members[identifier] = [(process.pid, process.start) for process in members]
            self.counts[identifier] = (len(members), sum(1 for process in members if process.state in ("T", "t")))

        self.apply_rows(rows, parents, group_children)

    def update_processes(self, processes):
        """Updates the rows from the running applications, when the desktop can't report its windows."""
        groups = group_apps(processes, self.user)
        rows = {}
        parents = {}
        group_children = {}
        self.members = {}
        self.counts = {}
        self.window_ids = {}
        for identifier, (app, members) in groups.items():
            rows[identifier] = self.row_values(identifier, self.application_icon(app), app.name, members)
            parents[identifier] = None
            group_children[identifier] = []
            self.members[identifier] = [(process.pid, process.start) for process in members]
            self.counts[identifier] = (len(members), sum(1 for process in members if process.state in ("T", "t")))
        self.apply_rows(rows, parents, group_children)

    def apply_rows(self, rows, parents, group_children):
        """Updates the rows of the tree in place, so that the selection and expanded applications stay."""
        old_children = self.group_children
        self.group_children = group_children
        self.signaled &= set(rows)   # forget the rows that are gone

        def forget(key):
            for child in old_children.get(key, ()):
                forget(child)
            self.iters.pop(key, None)
            self.parents.pop(key, None)

        # Remove the rows that are gone, or that moved to another application
        for key in [key for key in self.iters if key not in rows or self.parents[key] != parents[key]]:
            if key in self.iters:
                self.store.remove(self.iters[key])
                forget(key)
        for key, iterator in self.iters.items():
            self.store.set(iterator, list(range(18)), rows[key])
        # Add the applications before their windows
        for key in sorted((key for key in rows if key not in self.iters),
                          key=lambda key: 0 if parents[key] is None else 1):
            parent_iterator = self.iters.get(parents[key])
            self.iters[key] = self.store.append(parent_iterator, rows[key])
            self.parents[key] = parents[key] if parent_iterator is not None else None

    def update_actions(self, items):
        """Enables the actions that make sense: a running window can be stopped, a stopped one can continue."""
        model, iterator = self.selection.get_selected()
        if iterator is None:
            return
        count, stopped = self.counts.get(model[iterator][0], (0, 0))
        for action, item in items.items():
            if action == "continue":
                item.set_sensitive(stopped > 0)
            elif action == "stop":
                item.set_sensitive(stopped < count)

    def signal_selected(self, action):
        """Applies an action to the selected window, or to all its processes if an application is selected."""
        model, iterator = self.selection.get_selected()
        if iterator is None:
            return
        _signal, _title, question, warning, button, _error = ACTIONS[action]
        key = model[iterator][0]
        if action == "end" and self.can_close_window and model.iter_parent(iterator) is not None:
            self.confirm_close(key, model[iterator][2])
            return
        if action == "kill" and model.iter_parent(iterator) is not None:
            shared = self.shared_group(key)
            if shared is not None:
                self.confirm_kill_all(*shared)
                return
        if question is None:
            self.send_signal(action, list(self.members.get(key, ())), key)
            return
        confirmation = Gtk.MessageDialog(transient_for=self.window, modal=True,
                                         message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.NONE,
                                         text=question % model[iterator][2])
        confirmation.format_secondary_text(warning)
        confirmation.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
        confirm = confirmation.add_button(button, Gtk.ResponseType.ACCEPT)
        confirm.get_style_context().add_class("destructive-action")
        confirmation.set_default_response(Gtk.ResponseType.ACCEPT)
        confirmation.get_widget_for_response(Gtk.ResponseType.ACCEPT).grab_focus()
        confirmation.connect("response", self.on_signal_response, action, list(self.members.get(key, ())), key)
        confirmation.present()

    def confirm_close(self, key, title):
        """Asks before closing a single window, without touching the other windows of its application."""
        _signal, _title, question, _warning, button, _error = ACTIONS["end"]
        confirmation = Gtk.MessageDialog(transient_for=self.window, modal=True,
                                         message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.NONE,
                                         text=question % title)
        confirmation.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
        confirm = confirmation.add_button(button, Gtk.ResponseType.ACCEPT)
        confirm.get_style_context().add_class("destructive-action")
        confirmation.set_default_response(Gtk.ResponseType.ACCEPT)
        confirmation.get_widget_for_response(Gtk.ResponseType.ACCEPT).grab_focus()
        confirmation.connect("response", self.on_close_response, key)
        confirmation.present()

    def on_close_response(self, dialog, response, key):
        dialog.destroy()
        if response == Gtk.ResponseType.ACCEPT and self.provider is not None:
            self.provider.close_window(self.window_ids.get(key, -1))
            self.refresh()

    def shared_group(self, key):
        """Returns the application of a window when all its windows use the same processes, and how many there are."""
        group = self.parents.get(key)
        if group is None:
            return None
        children = self.group_children.get(group, ())
        members = set(self.members.get(key, ()))
        if len(children) < 2 or not members:
            return None
        if not all(set(self.members.get(child, ())) == members for child in children):
            return None
        return group, len(children)

    def confirm_kill_all(self, group, count):
        """Asks before killing the processes that all the windows of an application share."""
        iterator = self.iters.get(group)
        if iterator is None:
            return
        group_name = WINDOW_COUNT.sub("", self.store[iterator][2])
        confirmation = Gtk.MessageDialog(transient_for=self.window, modal=True,
                                         message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.NONE,
                                         text=_('Kill "%s"?') % group_name)
        confirmation.format_secondary_text(
            _("All %d windows of this application will be closed immediately. Unsaved work may be lost.") % count)
        confirmation.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
        confirm = confirmation.add_button(ACTIONS["kill"][4], Gtk.ResponseType.ACCEPT)
        confirm.get_style_context().add_class("destructive-action")
        confirmation.set_default_response(Gtk.ResponseType.ACCEPT)
        confirmation.get_widget_for_response(Gtk.ResponseType.ACCEPT).grab_focus()
        confirmation.connect("response", self.on_signal_response, "kill", list(self.members.get(group, ())), group)
        confirmation.present()

    def on_signal_response(self, dialog, response, action, members, key):
        dialog.destroy()
        if response == Gtk.ResponseType.ACCEPT:
            self.send_signal(action, members, key)

    def send_signal(self, action, members, key):
        """Sends the signal of an action to each process of a window."""
        failure = None
        sent = False
        for pid, start in members:
            descriptor = None
            try:
                descriptor = os.pidfd_open(pid)
                # Skip it if the PID now belongs to another process
                if process_stat(pid)[2] == start:
                    signal.pidfd_send_signal(descriptor, ACTIONS[action][0])
                    sent = True
            except ProcessLookupError:
                continue
            except (OSError, ValueError) as error:
                failure = failure or error
            finally:
                if descriptor is not None:
                    os.close(descriptor)
        if sent and action in ("end", "kill"):
            self.signaled.add(key)
            self.signaled.update(self.group_children.get(key, ()))
            self.view.queue_draw()
        if failure is not None:
            error_dialog = Gtk.MessageDialog(transient_for=self.window, modal=True,
                                             message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.CLOSE,
                                             text=ACTIONS[action][5])
            error_dialog.format_secondary_text(str(failure))
            error_dialog.connect("response", lambda dialog, _response: dialog.destroy())
            error_dialog.present()
        self.refresh()
