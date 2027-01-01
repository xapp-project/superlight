import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Pango

from superlight import MARGIN, _, format_size
from superlight.common_graphs import (DISK_SERIES, NETWORK_SERIES, SERIES, Alignment, CoreGraph, CpuGraph, DiskGraph,
                                      FanGraph, NetworkGraph, TemperatureGraph, build_legend, draw_swatch,
                                      format_bit_rate, format_legend_name, format_rate, is_showing, set_legend,
                                      set_named_legend)


class ResourcesPage(Gtk.ScrolledWindow):
    def __init__(self, settings):
        super().__init__()
        self.settings = settings
        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.cpu_graph = CpuGraph()
        self.core_graph = CoreGraph()
        self.network_graph = NetworkGraph()
        self.network_graph.in_bits = settings.get_boolean("network-speed-in-bits")
        settings.connect("changed::network-speed-in-bits", self.on_network_unit_changed)
        self.disk_graph = DiskGraph()
        self.temperature_graph = TemperatureGraph()
        self.graphs = [self.cpu_graph, self.core_graph, self.network_graph, self.disk_graph]
        if self.temperature_graph.available():
            self.graphs.append(self.temperature_graph)
        self.fan_graph = FanGraph()
        if self.fan_graph.available():
            self.graphs.append(self.fan_graph)
        alignment = Alignment()
        for graph in self.graphs:
            graph.alignment = alignment
            alignment.graphs.append(graph)
        for graph in self.graphs[1:]:
            graph.record_after = self.cpu_graph.record_after

        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=MARGIN)
        page.set_vexpand(True)
        self.legend_labels = []
        self.legend_markers = []
        legend = build_legend(2, 24, [(rgb, _("Collecting data…")) for _name, rgb in SERIES],
                             self.legend_labels, self.legend_markers)
        page.pack_start(self.section("overall", _("Overall usage"), self.cpu_graph, legend), False, True, 0)
        self.core_labels = []
        self.core_markers = []
        legend = build_legend(8, 16, [(rgb, f"{name} —") for name, rgb in self.core_graph.series],
                             self.core_labels, self.core_markers)
        page.pack_start(self.section("cores", _("CPU cores"), self.core_graph, legend), False, True, 0)
        self.network_labels = []
        legend = self.rate_legend(NETWORK_SERIES, ((_("Receiving"), _("Total Received")),
                                                   (_("Sending"), _("Total Sent"))), self.network_labels)
        page.pack_start(self.section("network", _("Network"), self.network_graph, legend), False, True, 0)
        self.disk_labels = []
        legend = self.rate_legend(DISK_SERIES, ((_("Reading"), _("Total Read")),
                                                (_("Writing"), _("Total Written"))), self.disk_labels)
        page.pack_start(self.section("disk", _("Disk"), self.disk_graph, legend), False, True, 0)
        self.temperature_labels = []
        if self.temperature_graph.available():
            legend = build_legend(len(self.temperature_graph.series), 24,
                                  [(rgb, _("Collecting data…")) for _name, rgb in self.temperature_graph.series],
                                 self.temperature_labels)
            page.pack_start(self.section("temperature", _("Temperature"), self.temperature_graph, legend),
                            False, True, 0)
        self.fan_labels = []
        if self.fan_graph.available():
            legend = build_legend(3, 24, [(rgb, _("Collecting data…")) for _name, rgb in self.fan_graph.series],
                                 self.fan_labels)
            page.pack_start(self.section("fans", _("Fan Speed"), self.fan_graph, legend), False, True, 0)
        self.add(page)
        self.has_readings = False   # True once the graphs have been read, so that the legends have something to show
        self.connect("map", self.on_mapped)
        self.connect("unmap", self.update_ticks)
        self.connect("realize", self.on_realized)
        self.ticks = []   # (graph, tick callback) for each graph. Empty while the graphs can't be seen.

    def on_realized(self, _widget):
        """Follows the window, to know when it is minimized."""
        self.get_toplevel().connect("window-state-event", self.update_ticks)

    def update_ticks(self, *_arguments):
        """Redraws the graphs at every frame only while they can be seen. A tick callback keeps the frame clock
        running, which wakes the program about 60 times a second even if nothing needs drawing."""
        if is_showing(self):
            if not self.ticks:
                self.ticks = [(graph, graph.add_tick_callback(graph.animate)) for graph in self.graphs]
        else:
            self.stop()

    def stop(self):
        for graph, tick in self.ticks:
            graph.remove_tick_callback(tick)
        self.ticks = []

    def section(self, key, title, graph, legend):
        """Returns an expander with a title, which hides or shows a graph and its legend. The state is saved."""
        label = Gtk.Label(label=title, xalign=0)
        label.set_attributes(Pango.AttrList.from_string("0 -1 weight bold"))
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        content.pack_start(graph, True, True, 0)
        content.pack_start(legend, False, False, 0)
        expander = Gtk.Expander(label_widget=label, expanded=key in self.settings.get_strv("expanded-graphs"))
        expander.add(content)
        expander.set_vexpand(expander.get_expanded())
        expander.connect("notify::expanded", self.on_expanded, key)
        return expander

    def on_expanded(self, expander, _param, key):
        expanded = expander.get_expanded()
        # A collapsed section must not keep the space that the others could use
        expander.set_vexpand(expanded)
        # GtkExpander only unmaps the content when collapsing. A widget that is unmapped keeps its last
        # allocation, and that stale area can cover the titles of the sections below and swallow their
        # clicks. Hide the content so that it does not take part in hit testing.
        content = expander.get_child()
        content.set_visible(expanded)
        names = [name for name in self.settings.get_strv("expanded-graphs") if name != key]
        if expanded:
            names.append(key)
        self.settings.set_strv("expanded-graphs", names)

    def on_network_unit_changed(self, settings, key):
        self.network_graph.in_bits = settings.get_boolean(key)
        self.network_graph.queue_draw()
        if self.has_readings:
            self.update_legends()

    def rate_legend(self, series, names, labels):
        """Returns a legend with two lines for each series: its rate and its total, with the values on the right.
        The labels of the values are added to labels, as a pair for each series."""
        legend = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, max_children_per_line=2,
                             column_spacing=24)
        for (_name, rgb), (rate_name, total_name) in zip(series, names):
            grid = Gtk.Grid(column_spacing=12, row_spacing=2)
            swatch = Gtk.DrawingArea(valign=Gtk.Align.CENTER)
            swatch.set_size_request(20, 12)
            swatch.connect("draw", draw_swatch, rgb)
            grid.attach(swatch, 0, 0, 1, 2)
            rate = Gtk.Label(label="", xalign=1)
            total = Gtk.Label(label="", xalign=1)
            for row, (name, value) in enumerate(((rate_name, rate), (total_name, total))):
                name_label = Gtk.Label(xalign=0)
                if row == 0:
                    name_label.set_markup(format_legend_name(name, rgb))
                else:
                    name_label.set_markup(format_legend_name(name))
                    name_label.get_style_context().add_class("dim-label")
                    value.get_style_context().add_class("dim-label")
                grid.attach(name_label, 1, row, 1, 1)
                grid.attach(value, 2, row, 1, 1)
            legend.add(grid)
            labels.append((rate, total))
        return legend

    def refresh(self):
        """Reads the new values into the graphs, and shows them in the legends if the page can be seen."""
        for graph in self.graphs:
            graph.refresh()
        self.has_readings = True
        if is_showing(self):
            self.update_legends()

    def on_mapped(self, _widget):
        """The legends are not updated while the page is hidden, so show the latest readings as it appears."""
        self.update_ticks()
        if self.has_readings:
            self.update_legends()

    def update_legends(self):
        for (name, _rgb), label, marker, value in zip(
                self.core_graph.series, self.core_labels, self.core_markers, self.core_graph.current_usage):
            text = _("Offline") if value is None else "%.0f%%" % value
            set_named_legend(label, name, text, "100%")
            marker.set_fraction(None if value is None else value / 100)
        cpu, gpu, memory, swap = self.cpu_graph.current_usage
        used, total, swap_used, swap_total = self.cpu_graph.memory_usage
        labels = self.legend_labels
        markers = self.legend_markers
        set_named_legend(labels[0], _("CPU"), "%.0f%%" % cpu, "100%")
        markers[0].set_fraction(cpu / 100)
        if gpu is not None:
            gpu_name = self.cpu_graph.gpu_usage[1]
            set_named_legend(labels[1], _("GPU"), "%.0f%% (%s)" % (gpu, gpu_name), "100%% (%s)" % gpu_name)
            markers[1].set_fraction(gpu / 100)
        else:
            set_named_legend(labels[1], _("GPU"), _("Usage unavailable from driver"))
            markers[1].set_fraction(None)
        set_named_legend(labels[2], _("Memory"), "%.0f%% (%s / %s)" % (memory, format_size(used), format_size(total)),
                         "100%% (%s / %s)" % (format_size(total), format_size(total)))
        markers[2].set_fraction(memory / 100)
        if swap_total:
            set_named_legend(labels[3], _("Swap"), "%.0f%% (%s / %s)" % (swap, format_size(swap_used),
                                                                        format_size(swap_total)),
                             "100%% (%s / %s)" % (format_size(swap_total), format_size(swap_total)))
            markers[3].set_fraction(swap / 100)
        else:
            set_named_legend(labels[3], _("Swap"), _("Not configured"))
            markers[3].set_fraction(None)
        for index, label in enumerate(self.temperature_labels):
            name, _rgb = self.temperature_graph.series[index]
            name = _(name)
            value = self.temperature_graph.current_usage[index]
            text = _("Unavailable") if value is None else _("%d °C") % round(value)
            set_named_legend(label, name, text, _("%d °C") % 100)
        if self.fan_labels:
            for (name, _rgb), label, speed in zip(self.fan_graph.series, self.fan_labels,
                                                  self.fan_graph.current_usage):
                text = _("Unavailable") if speed is None else _("%d RPM") % speed
                set_named_legend(label, name, text, _("%d RPM") % 9999)
        if self.network_graph.in_bits:
            self.show_rates(self.network_graph, self.network_labels, format_bit_rate, 999_900_000 / 8)
        else:
            self.show_rates(self.network_graph, self.network_labels)
        self.show_rates(self.disk_graph, self.disk_labels)

    def show_rates(self, graph, labels, format_value=format_rate, widest=999_900_000):
        """Shows the rates and the totals of a graph. widest is a rate whose text is as wide as they get."""
        for (rate_label, total_label), rate, total in zip(labels, graph.current_usage, graph.totals):
            set_legend(rate_label, format_value(rate), format_value(widest))
            set_legend(total_label, format_size(total), format_size(999_900_000_000))
