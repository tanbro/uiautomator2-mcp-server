"""Device tests for the scrcpy connection (ADR-0001).

These prove the wire, which unit tests written from the same assumption
cannot. They need a real device or emulator and never run in CI: set
``U2MCP_TEST_SERIAL`` or let them use the first device adb reports.

    uv run pytest tests/integration -m device
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

import adbutils
import pytest

from u2mcp.core.scrcpy_connection import KEYCODE_HOME, close_all_connections, get_scrcpy_connection
from u2mcp.core.scrcpy_tasks import ReadClipboardTask, TaskContext, WriteClipboardTask
from u2mcp.core.video_tasks import FrameStore, ObserveTask, ScreenshotTask

pytestmark = [pytest.mark.device, pytest.mark.integration]

CONNECT_TIMEOUT = 3.0  # short on purpose: a connection must outlive its handshake deadline


def _serial() -> str | None:
    serial = os.environ.get("U2MCP_TEST_SERIAL")
    if serial:
        return serial
    devices = [d.serial for d in adbutils.adb.device_list() if d.get_state() == "device"]
    return devices[0] if devices else None


@pytest.fixture(scope="module")
def serial() -> str:
    found = _serial()
    if found is None:
        pytest.skip("no Android device or emulator connected")
    return found


@pytest.fixture(scope="module", autouse=True)
def close_connections():
    yield
    asyncio.run(close_all_connections())


class KeyThenObserve(ObserveTask):
    """Press a key over the control channel and observe the window that follows."""

    def __init__(self, keycode: int, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._keycode = keycode

    def run(self, ctx: TaskContext) -> None:
        self.observe_from(ctx.baseline())  # sampled before the key goes out
        ctx.press_key(self._keycode)


def adb_shell(serial: str, *args: str) -> str:
    return subprocess.run(
        [adbutils.adb_path(), "-s", serial, "shell", *args], check=True, capture_output=True, text=True, timeout=30
    ).stdout


SETTINGS = "com.android.settings"
FOREGROUND_TIMEOUT = 20.0  # a loaded device can take seconds to bring an activity up


async def wait_until(serial: str, in_front: bool) -> None:
    """Wait until Settings is (not) the focused window: a fixed sleep races a slow device."""
    deadline = time.monotonic() + FOREGROUND_TIMEOUT
    while True:
        focused = any(
            line.lstrip().startswith("mCurrentFocus=") and SETTINGS in line
            for line in adb_shell(serial, "dumpsys", "window", "displays").splitlines()
        )
        if focused == in_front:
            return
        assert time.monotonic() < deadline, f"{SETTINGS} did not come {'to' if in_front else 'out of'} the front"
        await asyncio.sleep(0.2)


async def go_home(serial: str) -> None:
    adb_shell(serial, "input", "keyevent", "KEYCODE_HOME")
    await wait_until(serial, in_front=False)


async def bring_settings_to_front(serial: str) -> None:
    adb_shell(serial, "am", "start", "-a", "android.settings.SETTINGS")
    await wait_until(serial, in_front=True)


async def test_connects_and_reuses_one_long_lived_connection(serial: str, tmp_path: Path) -> None:
    first = await get_scrcpy_connection(serial, connect_timeout=CONNECT_TIMEOUT)
    assert first.is_alive() and first.video_size()[0] > 0
    result = await first.run_task(ScreenshotTask(FrameStore(serial, root=tmp_path)))
    assert (result.status, result.outcome) == ("completed", "captured")
    assert Path(result.events[0].path or "").is_file()  # type: ignore[arg-type]

    # the connection outlives its handshake deadline: a quiet stream is not a timeout
    await asyncio.sleep(CONNECT_TIMEOUT + 2.0)
    assert first.is_alive(), first.dead_reason
    again = await get_scrcpy_connection(serial)
    assert again is first
    result = await again.run_task(ScreenshotTask(FrameStore(serial, root=tmp_path)))
    assert result.outcome == "captured"


async def test_a_key_over_control_is_observed_as_a_change(serial: str, tmp_path: Path) -> None:
    await go_home(serial)
    await bring_settings_to_front(serial)  # HOME will visibly replace it
    connection = await get_scrcpy_connection(serial, connect_timeout=CONNECT_TIMEOUT)
    channel = connection._video_channel
    assert channel is not None
    started = time.monotonic()
    baseline = channel.seq()
    store = FrameStore(serial, root=tmp_path)
    result = await connection.run_task(KeyThenObserve(KEYCODE_HOME, store=store, window=1.5))
    assert time.monotonic() - started < 4.0  # one window ran on the clock
    for _ in range(8):  # a slow device may draw the launcher seconds after the key: keep watching, without pressing again
        if result.outcome == "changed":
            break
        result = await connection.run_task(ObserveTask(store, window=1.5, after_seq=baseline))
    assert (result.status, result.outcome) == ("completed", "changed"), result.detail
    assert [e.tag for e in result.events][:1] == ["baseline"]
    assert any(e.tag == "changed" for e in result.events)


async def test_an_external_action_is_observed_from_its_baseline(serial: str, tmp_path: Path) -> None:
    await go_home(serial)
    connection = await get_scrcpy_connection(serial, connect_timeout=CONNECT_TIMEOUT)
    channel = connection._video_channel
    assert channel is not None
    baseline = channel.seq()
    adb_shell(serial, "am", "start", "-a", "android.settings.SETTINGS")  # an action outside the connection
    result = await connection.run_task(ObserveTask(FrameStore(serial, root=tmp_path), window=1.5, after_seq=baseline))
    for _ in range(5):  # a window that ends before the new activity is drawn truthfully reports no_change
        if result.outcome == "changed":
            break
        result = await connection.run_task(ObserveTask(FrameStore(serial, root=tmp_path), window=1.5, after_seq=baseline))
    assert (result.status, result.outcome) == ("completed", "changed"), result.detail
    assert result.events[0].seq >= baseline  # never a frame from before the baseline
    await go_home(serial)


async def test_clipboard_round_trip_over_the_bidirectional_control_channel(serial: str) -> None:
    connection = await get_scrcpy_connection(serial, connect_timeout=CONNECT_TIMEOUT)
    text = f"u2mcp-{uuid.uuid4().hex[:12]}"
    written = await connection.run_task(WriteClipboardTask(text))
    assert (written.status, written.outcome) == ("completed", "done"), written.detail
    read = await connection.run_task(ReadClipboardTask(window=5.0))
    assert (read.status, read.outcome) == ("completed", "done"), read.detail
    assert read.text == text
