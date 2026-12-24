from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import adbutils
import uiautomator2 as u2
from adbutils import AdbError
from anyio import Lock, to_thread
from fastmcp.exceptions import ToolError

from .mcp import get_xpath_timeout

__all__ = ("DeviceEntry", "clear_devices", "get_adb_device", "pop_device", "try_connect", "use_device")


@dataclass
class DeviceEntry:
    lock: Lock
    device: u2.Device
    counter: int = 0


_devices: dict[str, DeviceEntry] = {}
_devices_lock = Lock()


async def pop_device(serial: str):
    async with _devices_lock:
        _devices.pop(serial)


async def clear_devices():
    async with _devices_lock:
        _devices.clear()


def get_adb_device(serial: str) -> adbutils.AdbDevice:
    """Return an ``AdbDevice`` for a serial.

    Reuses the cached uiautomator2 device's adb transport when one is
    connected, so callers share a single adb connection; otherwise creates
    a standalone connection without initializing uiautomator2.
    """
    entry = _devices.get(serial)
    if entry is not None:
        return entry.device.adb_device
    return adbutils.adb.device(serial)


def try_connect(serial: str) -> u2.Device:
    device = u2.connect(serial)
    # call `device.info` to fire a RPC call to make sure the device is ready
    _ = device.info
    return device


@asynccontextmanager
async def use_device(serial: str) -> AsyncGenerator[u2.Device]:
    connect_failed = False

    async with _devices_lock:
        # Only try-connect when create a new device entry
        if (entry := _devices.get(serial)) is None:
            try:
                device = await to_thread.run_sync(try_connect, serial)
            except (u2.DeviceError, AdbError) as e:
                raise ToolError(
                    f"Failed to connect to device {serial!r}: {e}. "
                    "Check the serial with the device_list tool, verify USB debugging is enabled and the device is authorized, then retry."
                ) from e
            entry = DeviceEntry(lock=Lock(), device=device)
            _devices[serial] = entry
        entry.counter += 1

    try:
        async with entry.lock:
            entry.device.settings["wait_timeout"] = get_xpath_timeout()
            yield entry.device
    except (u2.DeviceError, AdbError):
        connect_failed = True
        raise
    finally:
        async with _devices_lock:
            entry.counter -= 1
            if entry.counter < 0:
                raise RuntimeError(f"Device {serial!r} reference counter is negative ({entry.counter})")
            if entry.counter == 0 and connect_failed and _devices.get(serial) is entry:
                del _devices[serial]
