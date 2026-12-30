"""Reads information from NVIDIA GPUs through NVML, using the python3-pynvml package.

Unlike the other drivers, the NVIDIA driver doesn't provide the percentage of time the GPU is busy in /sys, it has
no hwmon sensors and it doesn't report the engines used by each client in /proc/<pid>/fdinfo. NVML provides all of
that instead.

Everything here returns None or empty results when python3-pynvml is not installed, when the driver is not loaded
(for example when the card uses nouveau) or when a card doesn't support a query. Call get() to read the GPUs once."""

import importlib.util
import os
import threading
import time

from superlight import _


# Samples older than this, in microseconds, belong to a process that is not using the GPU any more. NVML keeps a
# history of them, which would otherwise show work that stopped a while ago.
SAMPLE_AGE = 3_000_000
# NVML uses this value to say that it can't tell how much video memory a process uses
UNKNOWN_MEMORY = 0xFFFFFFFFFFFFFFFF


def package_installed():
    """Returns True if the python3-pynvml module is installed."""
    try:
        return importlib.util.find_spec("pynvml") is not None
    except (ImportError, ValueError):
        return False


def nvidia_driver_active():
    """Returns True if the NVIDIA driver is loaded."""
    gpus = "/proc/driver/nvidia/gpus"
    if os.path.isdir(gpus):
        try:
            return bool(os.listdir(gpus))
        except OSError:
            pass
    try:
        for card in os.listdir("/sys/class/drm"):
            if card.startswith("card") and card[4:].isdigit():
                path = f"/sys/class/drm/{card}/device/driver"
                if os.path.basename(os.path.realpath(path)) == "nvidia":
                    return True
    except OSError:
        pass
    return os.path.exists("/proc/driver/nvidia/version")


class Device:
    """One NVIDIA GPU."""

    def __init__(self, pynvml, handle, name):
        self.pynvml = pynvml
        self.handle = handle
        self.name = name
        # The fan speed query is only wrapped by pynvml 13 or newer. Older versions leave the graphic without
        # NVIDIA fans, so the feature appears by itself when the package is updated.
        self.fan_count = 0
        if hasattr(pynvml, "nvmlDeviceGetFanSpeedRPM"):
            try:
                if pynvml.nvmlDeviceGetNumFans(handle) > 0:
                    self.fan_count = 1
            except Exception:
                pass

    def usage(self):
        """Returns the percentage of time the GPU was busy during the last second, or None if it can't be read."""
        try:
            utilization = self.pynvml.nvmlDeviceGetUtilizationRates(self.handle)
        except Exception:
            return None
        return max(0.0, min(100.0, float(utilization.gpu)))

    def temperature(self):
        """Returns the temperature of the GPU in degrees Celsius, or None if it can't be read."""
        try:
            value = self.pynvml.nvmlDeviceGetTemperature(self.handle, self.pynvml.NVML_TEMPERATURE_GPU)
        except Exception:
            return None
        return float(value)

    def fan_speeds(self):
        """Returns the speed of each fan in revolutions per minute, or None for a fan that can't be read."""
        if not self.fan_count:
            return []
        try:
            # pynvml 13 takes no fan index: it reads the first fan of the device
            return [self.pynvml.nvmlDeviceGetFanSpeedRPM(self.handle)]
        except Exception:
            return [None]

    def processes(self):
        """Returns the percentage of the GPU, of the encoder and of the decoder used by each process, from its
        latest sample, as (gpu, encoder, decoder) by PID."""
        try:
            samples = self.pynvml.nvmlDeviceGetProcessUtilization(self.handle, 0)
        except Exception:
            return {}
        # Keep the samples of the last seconds only, so that a process that stopped using the GPU disappears from
        # the list. The timestamps are in the same clock as time(), but the newest one is used instead if they
        # don't match, in case the driver uses another clock.
        newest = max((sample.timeStamp for sample in samples if sample.pid), default=0)
        now = int(time.time() * 1_000_000)
        reference = now if abs(now - newest) < SAMPLE_AGE else newest
        latest = {}
        for sample in samples:
            if not sample.pid or sample.timeStamp < reference - SAMPLE_AGE:
                continue
            if sample.pid not in latest or sample.timeStamp > latest[sample.pid].timeStamp:
                latest[sample.pid] = sample
        return {pid: (min(100.0, float(sample.smUtil)), min(100.0, float(sample.encUtil)),
                      min(100.0, float(sample.decUtil)))
                for pid, sample in latest.items()}

    def reports_memory(self):
        """Returns True if the driver can tell how much video memory each process uses."""
        return all(any(hasattr(self.pynvml, name) for name in (
            f"nvmlDeviceGet{prefix}RunningProcesses_v3",
            f"nvmlDeviceGet{prefix}RunningProcesses_v2",
            f"nvmlDeviceGet{prefix}RunningProcesses"))
            for prefix in ("Graphics", "Compute"))

    def process_memory(self):
        """Returns the bytes of video memory used by each process, or nothing if it can't be read.

        A process can appear as both a graphics and a compute client, so the highest value of each one is kept."""
        memory = {}
        for prefix in ("Graphics", "Compute"):
            for name in (f"nvmlDeviceGet{prefix}RunningProcesses_v3",
                         f"nvmlDeviceGet{prefix}RunningProcesses_v2",
                         f"nvmlDeviceGet{prefix}RunningProcesses"):
                function = getattr(self.pynvml, name, None)
                if function is None:
                    continue
                try:
                    processes = function(self.handle)
                except Exception:
                    continue
                for process in processes:
                    used = process.usedGpuMemory
                    if not process.pid or used is None or used >= UNKNOWN_MEMORY:
                        continue
                    memory[process.pid] = max(memory.get(process.pid, 0), int(used))
                break
        return memory


class Nvml:
    """The NVIDIA GPUs of the machine."""

    def __init__(self, pynvml):
        self.pynvml = pynvml
        self.devices = []

    def usage(self):
        """Returns a list of (percentage of use, name) for the GPUs that can be read."""
        readings = []
        for device in self.devices:
            value = device.usage()
            if value is not None:
                readings.append((value, device.name))
        return readings

    def temperature(self):
        """Returns the highest temperature of the GPUs in degrees Celsius, or None if it can't be read."""
        values = [value for device in self.devices if (value := device.temperature()) is not None]
        return max(values) if values else None

    def fans(self):
        """Returns a list of (name, speed) for each fan of the GPUs, in revolutions per minute."""
        speeds = self.fan_speeds()
        if len(speeds) == 1:
            return [(_("GPU"), speeds[0])]
        return [("%s %d" % (_("GPU"), index + 1), speed) for index, speed in enumerate(speeds)]

    def fan_speeds(self):
        """Returns the speed of each fan of the GPUs in revolutions per minute, or None for a fan that can't be
        read."""
        return [speed for device in self.devices for speed in device.fan_speeds()]

    def reports_memory(self):
        """Returns True if the driver can tell how much video memory each process uses on every GPU."""
        return bool(self.devices) and all(device.reports_memory() for device in self.devices)

    def processes(self):
        """Returns the percentage of the GPU, of the encoder and of the decoder used by each process, and the bytes
        of video memory, as (gpu, video_memory, encoder, decoder) by PID.

        The busiest value of each kind is used when a process uses more than one GPU. A process that only holds
        video memory is included, with no usage."""
        usage = {}
        memory = {}
        for device in self.devices:
            for pid, values in device.processes().items():
                old = usage.get(pid)
                usage[pid] = values if old is None else tuple(max(a, b) for a, b in zip(old, values))
            for pid, used in device.process_memory().items():
                memory[pid] = memory.get(pid, 0) + used
        found = {}
        for pid in set(usage) | set(memory):
            gpu, encoder, decoder = usage.get(pid, (0.0, 0.0, 0.0))
            found[pid] = (gpu, memory.get(pid, 0), encoder, decoder)
        return found


def load():
    """Returns the NVIDIA GPUs, or None if python3-pynvml is not installed or if the driver is not in use."""
    try:
        import pynvml
    except ImportError:
        return None
    try:
        pynvml.nvmlInit()
        count = pynvml.nvmlDeviceGetCount()
    except Exception:
        return None
    nvml = Nvml(pynvml)
    for index in range(count):
        try:
            handle = pynvml.nvmlDeviceGetHandleByIndex(index)
        except Exception:
            continue
        name = ""
        try:
            name = pynvml.nvmlDeviceGetName(handle)
            if isinstance(name, bytes):
                name = name.decode("utf-8", "replace")
        except Exception:
            pass
        nvml.devices.append(Device(pynvml, handle, name or _("Unknown GPU")))
    return nvml if nvml.devices else None


_lock = threading.Lock()
_read = False
_nvml = None


def get():
    """Returns the NVIDIA GPUs, or None if NVML is not available. It is loaded once, when first needed."""
    global _read, _nvml
    with _lock:
        if not _read:
            _nvml = load()
            _read = True
    return _nvml


def reload():
    """Forgets the loaded GPUs so that the next get() tries again, for example after installing python3-pynvml."""
    global _read, _nvml
    with _lock:
        _read = False
        _nvml = None
    return get()
