import os
import re
from collections import namedtuple

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gio


# Programs that only start other programs. Their name tells nothing about which application a process belongs to
GENERIC_PROGRAMS = {"env", "sh", "bash", "dash", "zsh", "fish", "python", "python3", "perl", "ruby", "node", "java",
                    "flatpak", "snap", "gtk-launch", "gio", "xdg-open", "sudo", "pkexec", "wine", "electron"}
# The names of systemd units for applications: app-<launcher>-<id>-<number>.scope, or for an application that
# starts at login: app-<id>@autostart.service
UNIT = re.compile(r"^app-(?P<stem>.+?)(?:@[^.]*\.service|-\d+\.(?:scope|service))$")

# A window as reported by a window provider. The id is opaque: it can be an X11 window id, a Wayland handle or
# anything else the provider uses to close the window.
Window = namedtuple("Window", ("id", "title", "wm_class", "instance", "pid"))
DesktopApp = namedtuple("DesktopApp", ("id", "name", "icon"))


def normalize(text):
    """Returns the text without anything that is not a letter or a digit, to compare window classes and programs."""
    return re.sub(r"[^a-z0-9]", "", (text or "").casefold())


def application_name(window):
    """Returns a readable name for the application that owns a window, from its class or instance."""
    name = window.wm_class or window.instance
    if not name:
        return window.title
    # A class like com.microsoft.VSCode has a reverse-domain prefix. Keep only the last part.
    name = name.split(".")[-1] or name
    name = re.sub(r"[_-]+", " ", name)
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)
    return " ".join(word.capitalize() if word.islower() else word for word in name.split())


class Catalog:
    """The installed applications, to name windows and to find the processes of an application."""

    def __init__(self):
        self.by_id = {}
        self.by_program = {}
        self.by_key = {}
        self.units = {}
        for info in Gio.AppInfo.get_all():
            if not isinstance(info, Gio.DesktopAppInfo):
                continue
            identifier = os.path.basename(info.get_id() or "").removesuffix(".desktop")
            if not identifier or not info.should_show():
                continue
            app = DesktopApp(identifier, info.get_display_name() or identifier, info.get_icon())
            self.by_id[identifier.lower()] = app
            for key in (info.get_startup_wm_class(), identifier):
                if key:
                    self.by_key.setdefault(normalize(key), app)
            executable = info.get_executable()
            program = os.path.basename(executable).lower() if executable else ""
            if program:
                self.by_key.setdefault(normalize(program), app)
                if program not in GENERIC_PROGRAMS:
                    self.by_program.setdefault(program, app)

    def from_window(self, window, members):
        """Returns the application of a window, by its class, instance or program."""
        candidates = [window.wm_class, window.instance]
        if members:
            # The program name is usually the script or executable of the application, and the executable can be
            # a generic interpreter like python3.
            candidates.extend((members[0].name, members[0].executable))
        for candidate in candidates:
            if not candidate:
                continue
            variants = [candidate]
            if candidate.casefold().endswith((".py", ".pyw")):
                variants.append(candidate.rsplit(".", 1)[0])
            for variant in variants:
                app = self.by_key.get(normalize(variant))
                if app is not None:
                    return app
        return None

    def from_unit(self, unit):
        """Returns the application that was started in this systemd unit, or None."""
        if unit not in self.units:
            app = None
            match = UNIT.match(re.sub(r"\\x([0-9a-f]{2})", lambda m: chr(int(m.group(1), 16)), unit))
            if match:
                stem = match.group("stem").lower()
                app = self.by_id.get(stem)
                if app is None:   # the unit name can have a launcher name before the id
                    app = next((app for identifier, app in self.by_id.items() if stem.endswith("-" + identifier)), None)
            self.units[unit] = app
        return self.units[unit]

    def from_process(self, process):
        """Returns the application that this process is the program of, or None."""
        command = process.command.split(" ", 1)[0] if process.command else ""
        for program in (os.path.basename(command), process.executable, process.name):
            app = self.by_program.get(program.lower())
            if app is not None:
                return app
        return None


_catalog = None


def catalog():
    global _catalog
    if _catalog is None:
        _catalog = Catalog()
    return _catalog


def group_apps(processes, user):
    """Returns the running applications of a user, with their processes, as {id: (app, [process, ..])}.

    A process belongs to an application if it runs in the unit of the application, if it is the program of the
    application, or if its parent process belongs to the application. A process of another user, like an
    application that asked for administrator rights, only counts if it was started from a process of the user, and
    is never matched by its program."""
    apps = catalog()
    by_pid = {process.pid: process for process in processes}
    known = {}

    def started_by_user(process):
        seen = set()
        while process is not None and process.key not in seen:
            if process.user == user:
                return True
            seen.add(process.key)
            process = by_pid.get(process.parent)
        return False

    def app_of(process):
        if process.key in known:
            return known[process.key]
        known[process.key] = None   # stops the search from going around in circles
        if process.user != user and not started_by_user(process):
            return None
        app = apps.from_unit(process.unit) if process.unit else None
        if process.user == user:
            app = app or apps.from_process(process)
        if app is None:
            parent = by_pid.get(process.parent)
            if parent is not None and parent is not process:
                app = app_of(parent)
        known[process.key] = app
        return app

    groups = {}
    for process in processes:
        app = app_of(process)
        if app is not None:
            groups.setdefault(app.id, (app, []))[1].append(process)
    return groups


def group_windows(processes, windows, user=None):
    """Returns the windows grouped by application, as {id: (name, [process, ..], [(window, [process, ..]), ..])}.

    The processes of a window are the process that owns it and all its children. The processes of an application
    are all the processes that systemd and the program names assign to it, so they can include processes that were
    started by the application and later reparented. When the provider doesn't know which process owns a window, its
    class (or its instance) is matched to the name of a program instead."""
    apps = catalog()
    app_groups = group_apps(processes, user) if user else {}
    by_pid = {process.pid: process for process in processes}
    children = {}
    for process in processes:
        children.setdefault(process.parent, []).append(process)
    trees = {}

    def tree(pid):
        if pid not in trees:
            members = []
            pending = [pid]
            seen = set()
            while pending:
                current = pending.pop()
                if current in seen:
                    continue
                seen.add(current)
                process = by_pid.get(current)
                if process is None:
                    continue
                members.append(process)
                pending.extend(child.pid for child in children.get(current, ()))
            trees[pid] = members
        return trees[pid]

    def window_root(window):
        """Returns the process that owns a window, or None if the provider reported a kernel thread."""
        process = by_pid.get(window.pid)
        if process is None:
            return None
        seen = set()
        ancestor = process
        while ancestor is not None and ancestor.pid not in seen:
            # Some providers report PID 2 when they don't know the process of a window
            if ancestor.pid == 2 or ancestor.name == "kthreadd":
                return None
            seen.add(ancestor.pid)
            if ancestor.parent == 0:
                break
            ancestor = by_pid.get(ancestor.parent)
        return process

    def fallback_root(window):
        """Finds the program of a window whose process the provider doesn't know, by its class or instance."""
        classes = [name for name in (normalize(window.wm_class), normalize(window.instance)) if len(name) >= 3]
        matches = []
        for process in processes:
            for candidate in (process.name, process.executable):
                program = normalize(candidate)
                if len(program) >= 3 and any(program in name for name in classes):
                    matches.append((program, process))
                    break
        if not matches:
            return None
        # Start at the oldest process of the program, not at one of its children
        roots = []
        for program, process in matches:
            parent = by_pid.get(process.parent)
            if parent is None or program not in (normalize(parent.name), normalize(parent.executable)):
                roots.append((program, process))
        _program, process = min(roots or matches, key=lambda match: match[1].pid)
        return process

    grouped = {}
    for window in windows:
        root = window_root(window) or fallback_root(window)
        members = tree(root.pid) if root is not None else []
        app = apps.from_window(window, members)
        name = app.name if app is not None else application_name(window)
        key = normalize(window.wm_class or window.instance)
        if not key:
            key = "window-%s" % window.id
        group = grouped.setdefault(key, (app, name, []))
        group[2].append((window, members))

    groups = {}
    for key, (app, name, window_groups) in grouped.items():
        members = app_groups.get(app.id, (None, []))[1] if app is not None else []
        if not members:
            # No application group: use the processes of the windows, without repeating any
            members = []
            seen = set()
            for _window, window_members in window_groups:
                for process in window_members:
                    if process.key not in seen:
                        seen.add(process.key)
                        members.append(process)
        groups[key] = (name, members, window_groups)
    return groups
