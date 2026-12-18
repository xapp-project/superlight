import glob
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk

from superlight import _, common_graphs
from superlight.common_proc import gpu_name
from superlight.page_resources import ResourcesPage


class FakeSettings:
    def __init__(self, expanded=None):
        self._expanded = list(expanded) if expanded is not None else ["overall"]

    def get_strv(self, key):
        if key == "expanded-graphs":
            return list(self._expanded)
        return []

    def set_strv(self, key, value):
        if key == "expanded-graphs":
            self._expanded = list(value)


def create_drm_card(root, card, driver, device_name=None):
    drm_dir = root / "drm"
    drm_dir.mkdir(exist_ok=True)
    device_dir = root / "devices" / (device_name or card)
    device_dir.mkdir(parents=True, exist_ok=True)
    card_dir = drm_dir / card
    card_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(device_dir, card_dir / "device")
    if driver is not None:
        driver_dir = root / "drivers" / driver
        driver_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(driver_dir, device_dir / "driver")
    return card_dir, device_dir


def write_text(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def find_real_supported_gpu_names():
    drm_root = "/sys/class/drm"
    if not os.path.isdir(drm_root):
        return False, set()
    has_xe = False
    names = set()
    for card in os.listdir(drm_root):
        if not card.startswith("card") or not card[4:].isdigit():
            continue
        device_path = os.path.realpath(f"{drm_root}/{card}/device")
        driver = os.path.basename(os.path.realpath(f"{device_path}/driver"))
        if driver == "amdgpu" and os.path.exists(f"{device_path}/gpu_busy_percent"):
            names.add(gpu_name(device_path))
        elif driver == "i915" and os.path.exists(f"{drm_root}/{card}/power/rc6_residency_ms"):
            names.add(gpu_name(device_path))
        elif driver == "xe" and glob.glob(f"{glob.escape(device_path)}/tile*/gt*/gtidle/idle_residency_ms"):
            has_xe = True
            names.add(gpu_name(device_path))
    return has_xe, names


class CpuGraphGpuUsageTest(unittest.TestCase):
    def create_graph(self):
        with (
            mock.patch.object(common_graphs.Graph, "__init__", return_value=None) as init_mock,
            mock.patch.object(common_graphs, "read_memory_usage", return_value=(250, 1000, 10, 100)),
            mock.patch.object(common_graphs, "read_cpu_times", return_value=(100, 200)),
        ):
            graph = common_graphs.CpuGraph()
        init_mock.assert_called_once_with(common_graphs.SERIES)
        add_sample = mock.MagicMock()
        graph.add_sample = add_sample
        return graph, add_sample

    def refresh_with_mocks(
        self,
        graph,
        drm_dir,
        monotonic_values=None,
        gpu_name_side_effect=None,
        cpu_times=(150, 300),
        memory_usage=(250, 1000, 10, 100),
    ):
        gpu_name_mock = mock.MagicMock(side_effect=gpu_name_side_effect)
        monotonic_kwargs = {}
        if monotonic_values is not None:
            monotonic_kwargs["side_effect"] = monotonic_values
        else:
            monotonic_kwargs["return_value"] = 10.0
        with (
            mock.patch.object(common_graphs, "DRM_PATH", str(drm_dir)),
            mock.patch.object(common_graphs, "read_cpu_times", return_value=cpu_times),
            mock.patch.object(common_graphs, "read_memory_usage", return_value=memory_usage),
            mock.patch.object(common_graphs, "gpu_name", gpu_name_mock),
            mock.patch.object(common_graphs.time, "monotonic", **monotonic_kwargs),
        ):
            graph.refresh()
        return gpu_name_mock

    def test_initial_state(self):
        graph, _add_sample = self.create_graph()

        self.assertEqual(graph.memory_usage, (250, 1000, 10, 100))
        self.assertEqual(graph.gpu_usage, (None, None))
        self.assertEqual(graph.current_usage, (0, None, 0, 0))
        self.assertEqual(graph.previous, (100, 200))
        self.assertEqual(graph.previous_gpu_idle, {})

    def test_handles_missing_drm_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / "does-not-exist"
            graph, add_sample = self.create_graph()

            gpu_name_mock = self.refresh_with_mocks(graph, missing_dir)

            self.assertEqual(graph.gpu_usage, (None, None))
            gpu_name_mock.assert_not_called()
            add_sample.assert_called_once_with((50.0, None, 25.0, 10.0))

    def test_ignores_non_card_entries_and_unsupported_drivers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            drm_dir.mkdir()
            write_text(drm_dir / "version", "drm 1.1.0\n")
            (drm_dir / "renderD128").mkdir()
            (drm_dir / "card1-DP-1").mkdir()
            create_drm_card(root, "card0", "nouveau")
            create_drm_card(root, "card2", None)

            graph, add_sample = self.create_graph()
            gpu_name_mock = self.refresh_with_mocks(graph, drm_dir)

            self.assertEqual(graph.gpu_usage, (None, None))
            gpu_name_mock.assert_not_called()
            add_sample.assert_called_once_with((50.0, None, 25.0, 10.0))

    def test_amdgpu_reads_valid_busy_percentage_and_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            _card_dir, device_dir = create_drm_card(root, "card0", "amdgpu")
            busy_file = device_dir / "gpu_busy_percent"
            graph, add_sample = self.create_graph()

            for index, (raw_value, expected) in enumerate((("42.5\n", 42.5), ("0\n", 0.0), ("100\n", 100.0))):
                write_text(busy_file, raw_value)
                add_sample.reset_mock()
                gpu_name_mock = self.refresh_with_mocks(
                    graph,
                    drm_dir,
                    gpu_name_side_effect=lambda _path: "AMD Radeon RX",
                    cpu_times=(150 + index * 50, 300 + index * 100),
                )
                self.assertEqual(graph.gpu_usage, (expected, "AMD Radeon RX"))
                gpu_name_mock.assert_called_once_with(os.path.realpath(str(device_dir)))
                add_sample.assert_called_once_with((50.0, expected, 25.0, 10.0))

    def test_amdgpu_rejects_out_of_range_missing_invalid_and_unreadable_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            _card_dir, device_dir = create_drm_card(root, "card0", "amdgpu")
            busy_file = device_dir / "gpu_busy_percent"
            graph, _add_sample = self.create_graph()

            gpu_name_mock = self.refresh_with_mocks(graph, drm_dir)
            self.assertEqual(graph.gpu_usage, (None, None))
            gpu_name_mock.assert_not_called()

            for raw_value in ("-0.1\n", "100.1\n", "nan\n", "not-a-number\n"):
                write_text(busy_file, raw_value)
                gpu_name_mock = self.refresh_with_mocks(graph, drm_dir)
                self.assertEqual(graph.gpu_usage, (None, None))
                gpu_name_mock.assert_not_called()

            busy_file.unlink()
            busy_file.mkdir()
            gpu_name_mock = self.refresh_with_mocks(graph, drm_dir)
            self.assertEqual(graph.gpu_usage, (None, None))
            gpu_name_mock.assert_not_called()

    def test_i915_computes_usage_from_rc6_residency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            card_dir, device_dir = create_drm_card(root, "card0", "i915")
            rc6_file = card_dir / "power" / "rc6_residency_ms"
            graph, add_sample = self.create_graph()

            write_text(rc6_file, "1000\n")
            first_name_mock = self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[10.0],
                gpu_name_side_effect=lambda _path: "Intel UHD Graphics",
                cpu_times=(150, 300),
            )
            self.assertEqual(graph.gpu_usage, (None, None))
            first_name_mock.assert_not_called()

            write_text(rc6_file, "1400\n")
            add_sample.reset_mock()
            second_name_mock = self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[11.0],
                gpu_name_side_effect=lambda _path: "Intel UHD Graphics",
                cpu_times=(200, 400),
            )
            self.assertEqual(graph.gpu_usage[1], "Intel UHD Graphics")
            self.assertAlmostEqual(graph.gpu_usage[0], 60.0)
            second_name_mock.assert_called_once_with(os.path.realpath(str(device_dir)))
            self.assertEqual(add_sample.call_count, 1)
            cpu_val, gpu_val, mem_val, swap_val = add_sample.call_args.args[0]
            self.assertEqual(cpu_val, 50.0)
            self.assertAlmostEqual(gpu_val, 60.0)
            self.assertEqual(mem_val, 25.0)
            self.assertEqual(swap_val, 10.0)

    def test_i915_includes_rc6p_residency_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            card_dir, _device_dir = create_drm_card(root, "card0", "i915")
            rc6_file = card_dir / "power" / "rc6_residency_ms"
            rc6p_file = card_dir / "power" / "rc6p_residency_ms"
            graph, _add_sample = self.create_graph()

            write_text(rc6_file, "1000\n")
            write_text(rc6p_file, "2000\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[20.0])

            write_text(rc6_file, "1200\n")
            write_text(rc6p_file, "2500\n")
            self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[21.0],
                gpu_name_side_effect=lambda _path: "Intel Ivy Bridge",
            )
            self.assertEqual(graph.gpu_usage[1], "Intel Ivy Bridge")
            self.assertAlmostEqual(graph.gpu_usage[0], 30.0)

    def test_i915_handles_boundary_and_quantization_overshoot_deltas(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            card_dir, _device_dir = create_drm_card(root, "card0", "i915")
            rc6_file = card_dir / "power" / "rc6_residency_ms"
            graph, _add_sample = self.create_graph()

            write_text(rc6_file, "1000\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])

            steps = (
                ("1000\n", 11.0, 100.0),
                ("2000\n", 12.0, 0.0),
                ("3001\n", 13.0, 0.0),
                ("4003\n", 14.0, 0.0),
                ("5006\n", 15.0, None),
                ("5406\n", 16.0, 60.0),
            )
            for raw_value, timestamp, expected in steps:
                write_text(rc6_file, raw_value)
                self.refresh_with_mocks(
                    graph,
                    drm_dir,
                    monotonic_values=[timestamp],
                    gpu_name_side_effect=lambda _path: "Intel UHD Graphics",
                )
                if expected is None:
                    self.assertEqual(graph.gpu_usage, (None, None))
                else:
                    self.assertEqual(graph.gpu_usage[1], "Intel UHD Graphics")
                    self.assertAlmostEqual(graph.gpu_usage[0], expected)

    def test_i915_handles_missing_files_errors_and_invalid_deltas(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            card_dir, _device_dir = create_drm_card(root, "card0", "i915")
            rc6_file = card_dir / "power" / "rc6_residency_ms"
            rc6p_file = card_dir / "power" / "rc6p_residency_ms"
            graph, _add_sample = self.create_graph()

            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            write_text(rc6_file, "bad\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            rc6_file.unlink()
            rc6_file.mkdir()
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            rc6_file.rmdir()
            write_text(rc6_file, "1000\n")
            write_text(rc6p_file, "bad\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            rc6p_file.unlink()
            rc6p_file.mkdir()
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            rc6p_file.rmdir()
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            write_text(rc6_file, "1000\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            write_text(rc6_file, "900\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[11.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            write_text(rc6_file, "2500\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[12.0])
            self.assertEqual(graph.gpu_usage, (None, None))

    def test_i915_tracks_multiple_cards_independently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            card0_dir, device0 = create_drm_card(root, "card0", "i915")
            card1_dir, device1 = create_drm_card(root, "card1", "i915")
            rc6_0 = card0_dir / "power" / "rc6_residency_ms"
            rc6_1 = card1_dir / "power" / "rc6_residency_ms"
            names = {
                os.path.realpath(str(device0)): "Intel iGPU",
                os.path.realpath(str(device1)): "Intel dGPU",
            }
            graph, _add_sample = self.create_graph()

            write_text(rc6_0, "1000\n")
            write_text(rc6_1, "5000\n")
            self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[10.0, 10.0],
                gpu_name_side_effect=lambda path: names[path],
            )
            self.assertEqual(graph.gpu_usage, (None, None))

            write_text(rc6_0, "1800\n")
            write_text(rc6_1, "5300\n")
            self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[11.0, 11.0],
                gpu_name_side_effect=lambda path: names[path],
            )
            self.assertEqual(graph.gpu_usage[1], "Intel dGPU")
            self.assertAlmostEqual(graph.gpu_usage[0], 70.0)

    def test_xe_single_gt_computes_usage_from_idle_residency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            _card_dir, device_dir = create_drm_card(root, "card1", "xe")
            gt0_idle = device_dir / "tile0" / "gt0" / "gtidle" / "idle_residency_ms"
            graph, add_sample = self.create_graph()

            write_text(gt0_idle, "5000\n")
            first_name_mock = self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[100.0],
                gpu_name_side_effect=lambda _path: "Panther Lake [Intel Graphics]",
                cpu_times=(150, 300),
            )
            self.assertEqual(graph.gpu_usage, (None, None))
            first_name_mock.assert_not_called()

            write_text(gt0_idle, "5250\n")
            add_sample.reset_mock()
            second_name_mock = self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[101.0],
                gpu_name_side_effect=lambda _path: "Panther Lake [Intel Graphics]",
                cpu_times=(200, 400),
            )
            self.assertEqual(graph.gpu_usage[1], "Panther Lake [Intel Graphics]")
            self.assertAlmostEqual(graph.gpu_usage[0], 75.0)
            second_name_mock.assert_called_once_with(os.path.realpath(str(device_dir)))
            self.assertEqual(add_sample.call_count, 1)
            cpu_val, gpu_val, mem_val, swap_val = add_sample.call_args.args[0]
            self.assertEqual(cpu_val, 50.0)
            self.assertAlmostEqual(gpu_val, 75.0)
            self.assertEqual(mem_val, 25.0)
            self.assertEqual(swap_val, 10.0)

    def test_xe_multiple_tiles_and_gts_reports_busiest_gt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            _card_dir, device_dir = create_drm_card(root, "card1", "xe")
            gt0_idle = device_dir / "tile0" / "gt0" / "gtidle" / "idle_residency_ms"
            gt1_idle = device_dir / "tile0" / "gt1" / "gtidle" / "idle_residency_ms"
            tile1_gt0_idle = device_dir / "tile1" / "gt0" / "gtidle" / "idle_residency_ms"
            graph, _add_sample = self.create_graph()

            write_text(gt0_idle, "1000\n")
            write_text(gt1_idle, "2000\n")
            write_text(tile1_gt0_idle, "3000\n")
            self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[10.0, 10.0, 10.0],
                gpu_name_side_effect=lambda _path: "Panther Lake [Intel Graphics]",
            )
            self.assertEqual(graph.gpu_usage, (None, None))

            write_text(gt0_idle, "1700\n")
            write_text(gt1_idle, "2150\n")
            write_text(tile1_gt0_idle, "3400\n")
            gpu_name_mock = self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[11.0, 11.0, 11.0],
                gpu_name_side_effect=lambda _path: "Panther Lake [Intel Graphics]",
            )
            self.assertEqual(graph.gpu_usage[1], "Panther Lake [Intel Graphics]")
            self.assertAlmostEqual(graph.gpu_usage[0], 85.0)
            gpu_name_mock.assert_called_once_with(os.path.realpath(str(device_dir)))

    def test_xe_uses_valid_gt_when_other_gts_fail_or_have_invalid_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            _card_dir, device_dir = create_drm_card(root, "card1", "xe")
            gt0_idle = device_dir / "tile0" / "gt0" / "gtidle" / "idle_residency_ms"
            gt1_idle = device_dir / "tile0" / "gt1" / "gtidle" / "idle_residency_ms"
            tile1_gt0_idle = device_dir / "tile1" / "gt0" / "gtidle" / "idle_residency_ms"
            tile1_gt1_idle = device_dir / "tile1" / "gt1" / "gtidle" / "idle_residency_ms"
            graph, _add_sample = self.create_graph()

            write_text(gt0_idle, "4000\n")
            write_text(gt1_idle, "invalid\n")
            tile1_gt0_idle.mkdir(parents=True)
            write_text(tile1_gt1_idle, "9000\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[50.0, 50.0])

            write_text(gt0_idle, "4300\n")
            write_text(tile1_gt1_idle, "100\n")
            gpu_name_mock = self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[51.0, 51.0],
                gpu_name_side_effect=lambda _path: "Panther Lake [Intel Graphics]",
            )
            self.assertEqual(graph.gpu_usage[1], "Panther Lake [Intel Graphics]")
            self.assertAlmostEqual(graph.gpu_usage[0], 70.0)
            gpu_name_mock.assert_called_once_with(os.path.realpath(str(device_dir)))

    def test_xe_handles_boundary_quantization_overshoot_and_zero_percent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            _card_dir, device_dir = create_drm_card(root, "card1", "xe")
            gt0_idle = device_dir / "tile0" / "gt0" / "gtidle" / "idle_residency_ms"
            gt1_idle = device_dir / "tile0" / "gt1" / "gtidle" / "idle_residency_ms"
            graph, _add_sample = self.create_graph()

            write_text(gt0_idle, "1000\n")
            write_text(gt1_idle, "2000\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0, 10.0])

            steps = (
                ("1000\n", "3000\n", 11.0, 100.0),
                ("2000\n", "4000\n", 12.0, 0.0),
                ("3001\n", "5002\n", 13.0, 0.0),
                ("4004\n", "6005\n", 14.0, None),
                ("4604\n", "6905\n", 15.0, 40.0),
            )
            for gt0_val, gt1_val, timestamp, expected in steps:
                write_text(gt0_idle, gt0_val)
                write_text(gt1_idle, gt1_val)
                self.refresh_with_mocks(
                    graph,
                    drm_dir,
                    monotonic_values=[timestamp, timestamp],
                    gpu_name_side_effect=lambda _path: "Panther Lake [Intel Graphics]",
                )
                if expected is None:
                    self.assertEqual(graph.gpu_usage, (None, None))
                else:
                    self.assertEqual(graph.gpu_usage[1], "Panther Lake [Intel Graphics]")
                    self.assertAlmostEqual(graph.gpu_usage[0], expected)

    def test_xe_escapes_glob_metacharacters_in_device_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            _card_dir, device_dir = create_drm_card(root, "card1", "xe", device_name="pci[0]")
            gt0_idle = device_dir / "tile0" / "gt0" / "gtidle" / "idle_residency_ms"
            graph, _add_sample = self.create_graph()

            write_text(gt0_idle, "1000\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])

            write_text(gt0_idle, "1200\n")
            gpu_name_mock = self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[11.0],
                gpu_name_side_effect=lambda _path: "Panther Lake [Intel Graphics]",
            )
            self.assertEqual(graph.gpu_usage[1], "Panther Lake [Intel Graphics]")
            self.assertAlmostEqual(graph.gpu_usage[0], 80.0)
            gpu_name_mock.assert_called_once_with(os.path.realpath(str(device_dir)))

    def test_xe_handles_missing_gtidle_and_invalid_deltas_and_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            _card_dir, device_dir = create_drm_card(root, "card1", "xe")
            graph, _add_sample = self.create_graph()

            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            gt0_idle = device_dir / "tile0" / "gt0" / "gtidle" / "idle_residency_ms"
            write_text(gt0_idle, "1000\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            write_text(gt0_idle, "1000\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[10.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            write_text(gt0_idle, "500\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[11.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            write_text(gt0_idle, "2500\n")
            self.refresh_with_mocks(graph, drm_dir, monotonic_values=[12.0])
            self.assertEqual(graph.gpu_usage, (None, None))

            write_text(gt0_idle, "2900\n")
            self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[13.0],
                gpu_name_side_effect=lambda _path: "Panther Lake [Intel Graphics]",
            )
            self.assertEqual(graph.gpu_usage[1], "Panther Lake [Intel Graphics]")
            self.assertAlmostEqual(graph.gpu_usage[0], 60.0)

    def test_selects_busiest_gpu_across_mixed_drivers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            _card0_dir, amd_device = create_drm_card(root, "card0", "amdgpu")
            _card1_dir, xe_device = create_drm_card(root, "card1", "xe")
            amd_busy = amd_device / "gpu_busy_percent"
            xe_gt0 = xe_device / "tile0" / "gt0" / "gtidle" / "idle_residency_ms"
            xe_gt1 = xe_device / "tile0" / "gt1" / "gtidle" / "idle_residency_ms"
            names = {
                os.path.realpath(str(amd_device)): "AMD GPU",
                os.path.realpath(str(xe_device)): "Intel Xe",
            }
            graph, _add_sample = self.create_graph()

            write_text(amd_busy, "40\n")
            write_text(xe_gt0, "1000\n")
            write_text(xe_gt1, "2000\n")
            self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[10.0, 10.0],
                gpu_name_side_effect=lambda path: names[path],
            )
            self.assertEqual(graph.gpu_usage, (40.0, "AMD GPU"))

            write_text(xe_gt0, "1800\n")
            write_text(xe_gt1, "2350\n")
            self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[11.0, 11.0],
                gpu_name_side_effect=lambda path: names[path],
            )
            self.assertEqual(graph.gpu_usage[1], "Intel Xe")
            self.assertAlmostEqual(graph.gpu_usage[0], 65.0)

            write_text(amd_busy, "90\n")
            write_text(xe_gt0, "2700\n")
            write_text(xe_gt1, "3250\n")
            self.refresh_with_mocks(
                graph,
                drm_dir,
                monotonic_values=[12.0, 12.0],
                gpu_name_side_effect=lambda path: names[path],
            )
            self.assertEqual(graph.gpu_usage, (90.0, "AMD GPU"))

    def test_handles_zero_totals_and_clamps_cpu_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            drm_dir.mkdir()
            graph, add_sample = self.create_graph()

            self.refresh_with_mocks(
                graph,
                drm_dir,
                cpu_times=(100, 200),
                memory_usage=(0, 0, 0, 0),
            )
            add_sample.assert_called_once_with((0, None, 0, 0))

            add_sample.reset_mock()
            self.refresh_with_mocks(
                graph,
                drm_dir,
                cpu_times=(250, 300),
                memory_usage=(0, 0, 0, 0),
            )
            add_sample.assert_called_once_with((0, None, 0, 0))

            add_sample.reset_mock()
            self.refresh_with_mocks(
                graph,
                drm_dir,
                cpu_times=(200, 400),
                memory_usage=(0, 0, 0, 0),
            )
            add_sample.assert_called_once_with((100, None, 0, 0))


@unittest.skipIf(Gdk.Display.get_default() is None, "GTK display is required")
class ResourcesPageGpuIntegrationTest(unittest.TestCase):
    def test_legend_transitions_from_unavailable_to_xe_gpu_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drm_dir = root / "drm"
            _card_dir, device_dir = create_drm_card(root, "card1", "xe")
            gt0_idle = device_dir / "tile0" / "gt0" / "gtidle" / "idle_residency_ms"
            gt1_idle = device_dir / "tile0" / "gt1" / "gtidle" / "idle_residency_ms"
            write_text(gt0_idle, "1000\n")
            write_text(gt1_idle, "2000\n")
            gpu_label = _("GPU")
            unavailable_label = _("Usage unavailable from driver")

            page = ResourcesPage(FakeSettings())
            with (
                mock.patch.object(common_graphs, "DRM_PATH", str(drm_dir)),
                mock.patch.object(common_graphs, "gpu_name", return_value="Panther Lake [Intel Graphics]"),
                mock.patch.object(common_graphs.time, "monotonic", side_effect=[10.0, 10.0]),
            ):
                page.cpu_graph.refresh()
            page.update_legends()

            self.assertEqual(page.cpu_graph.gpu_usage, (None, None))
            self.assertEqual(page.legend_labels[1].get_text(), f"{gpu_label}\n{unavailable_label}")
            self.assertIsNone(page.legend_markers[1].fraction)

            write_text(gt0_idle, "1750\n")
            write_text(gt1_idle, "2200\n")
            with (
                mock.patch.object(common_graphs, "DRM_PATH", str(drm_dir)),
                mock.patch.object(common_graphs, "gpu_name", return_value="Panther Lake [Intel Graphics]"),
                mock.patch.object(common_graphs.time, "monotonic", side_effect=[11.0, 11.0]),
            ):
                page.cpu_graph.refresh()
            page.update_legends()

            self.assertEqual(page.cpu_graph.gpu_usage[1], "Panther Lake [Intel Graphics]")
            self.assertAlmostEqual(page.cpu_graph.gpu_usage[0], 80.0)
            self.assertEqual(page.legend_labels[1].get_text(), f"{gpu_label}\n80% (Panther Lake [Intel Graphics])")
            self.assertEqual(
                page.legend_labels[1].get_label(),
                f"<b>{gpu_label}</b>\n80% (Panther Lake [Intel Graphics])",
            )
            self.assertAlmostEqual(page.legend_markers[1].fraction, 0.8)

    def test_real_xe_hardware_updates_resources_page_legend(self):
        has_xe, expected_names = find_real_supported_gpu_names()
        if not has_xe:
            self.skipTest("No real Intel xe GPU with gtidle counters present")

        gpu_label = _("GPU")
        page = ResourcesPage(FakeSettings())
        page.cpu_graph.refresh()
        time.sleep(0.15)
        page.cpu_graph.refresh()
        page.update_legends()

        usage, detected_name = page.cpu_graph.gpu_usage
        self.assertIsNotNone(usage)
        self.assertGreaterEqual(usage, 0.0)
        self.assertLessEqual(usage, 100.0)
        self.assertIn(detected_name, expected_names)
        self.assertEqual(page.legend_labels[1].get_text(), f"{gpu_label}\n{usage:.0f}% ({detected_name})")
        self.assertAlmostEqual(page.legend_markers[1].fraction, usage / 100)


if __name__ == "__main__":
    unittest.main()
