"""scrcpy-server connection management: one long-lived attachment per device.

Pushes a bundled scrcpy-server jar to the device, spawns it via `app_process`,
then talks to it over two adb-transported sockets. The runtime model is
ADR-0001 (``docs/adr/0001-scrcpy-connection-runtime-model.md``); the shape:

- **Split by channel, not by thread.** Each channel is a socket owned by one
  thread, which runs a terminal handshake and then a loop, dispatches inbound
  data to the active task, and is the only code that closes its socket.
- **Video channel** (bulk, self-paced H.264 stream): ``_VideoChannel``, pure
  stdlib (it must never import anyio). One blocking thread performs the
  video-side handshake and the receive/decode loop; a slow decoder reads
  slower and the server is backpressured by TCP. It keeps the last few
  decoded frames so a task can replay what arrived before it was submitted.
- **Control channel** (discrete, latency-sensitive, bidirectional):
  ``_ControlChannel``. One thread receives device messages (clipboard
  replies); sends are written directly under one lock shared by every sender.

Everything before a socket is handed to its channel is provisioning
(``_ensure_server_jar``, ``_spawn_server``, ``_open_channels``) and belongs to
:meth:`ScrcpyConnection.start`, run via ``anyio.to_thread`` (adbutils has no
async API). Only the handshake has a deadline: the receive loops run for the
life of the connection.

Tasks are the unit of work on a connection (``core.scrcpy_tasks``); the
single entry point is :meth:`ScrcpyConnection.run_task`.

The binary encoders are pure functions mirroring the wire format of
scrcpy-server v3.1 exactly (see ``tests/unit/test_scrcpy_packets.py``).
"""

from __future__ import annotations

import random
import socket
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from importlib import resources
from typing import TYPE_CHECKING

import adbutils
import anyio
from anyio import Lock, to_thread

from .. import version
from .scrcpy_tasks import DEVICE_MESSAGE_ACK_CLIPBOARD, DEVICE_MESSAGE_CLIPBOARD, DEVICE_MESSAGE_UHID_OUTPUT, DeviceMessage

if TYPE_CHECKING:
    from collections.abc import Callable

    import av
    import numpy as np  # runtime dep of the optional `vision` extra

    from .scrcpy_tasks import ScrcpyTask, TaskResult

__all__ = (
    "REPLAY_BUFFER_FRAMES",
    "SCRCPY_SERVER_VERSION",
    "ScrcpyConnection",
    "ScrcpyError",
    "close_all_connections",
    "close_scrcpy_connection",
    "get_scrcpy_connection",
)

# --- wire format constants (scrcpy-server v3.1) -------------------------------

SCRCPY_SERVER_VERSION = "3.1"
SERVER_ASSET_NAME = f"scrcpy-server-v{SCRCPY_SERVER_VERSION}"

# Control message types
TYPE_INJECT_KEYCODE = 0
TYPE_INJECT_TOUCH_EVENT = 2
TYPE_GET_CLIPBOARD = 8
TYPE_SET_CLIPBOARD = 9
TYPE_SET_DISPLAY_POWER = 10

# Motion/key actions
ACTION_DOWN = 0
ACTION_UP = 1

# Well-known Android keycodes
KEYCODE_BACK = 4
KEYCODE_HOME = 3
KEYCODE_POWER = 26
KEYCODE_VOLUME_UP = 24
KEYCODE_VOLUME_DOWN = 25
KEYCODE_ENTER = 66
KEYCODE_TAB = 61
KEYCODE_ESC = 111
KEYCODE_DPAD_UP = 19
KEYCODE_DPAD_DOWN = 20
KEYCODE_DPAD_LEFT = 21
KEYCODE_DPAD_RIGHT = 22
KEYCODE_MENU = 82

# Frame meta flags (64-bit pts field, high bits)
PACKET_FLAG_CONFIG = 1 << 63
PACKET_FLAG_KEY_FRAME = 1 << 62

DEVICE_NAME_LENGTH = 64
VIDEO_CODEC_META_SIZE = 12  # codec id (u32) + width (i32) + height (i32)
FRAME_META_SIZE = 12  # pts_and_flags (i64) + packet size (u32)

# how many decoded frames the video channel keeps for replay
REPLAY_BUFFER_FRAMES = 16

# recv is done in short slices so ``stop()`` takes effect on Windows, where
# ``shutdown()`` does not interrupt a pending select-based ``recv``
RECV_SLICE = 0.1

# abstract socket base name on the device. Each session passes a random
# ``scid`` (see DesktopConnection.getSocketName in scrcpy-server), so the
# server binds ``scrcpy_{scid:08x}`` instead of the plain ``scrcpy`` name —
# sessions never collide with a leftover server from a previous run, another
# MCP process, or the desktop scrcpy client, and can never attach to one.
_LOCAL_SOCKET_BASE = "scrcpy"


def socket_name(scid: int) -> str:
    """Abstract-namespace socket name for a session identified by ``scid``."""
    return f"{_LOCAL_SOCKET_BASE}_{scid:08x}"


# remote path of the pushed server jar on the device
REMOTE_JAR_PATH = f"/data/local/tmp/u2mcp/{SERVER_ASSET_NAME}"


class ScrcpyError(RuntimeError):
    """Raised when a scrcpy-server session cannot be established or used."""


# --- provisioning (adb transport; no async counterpart → to_thread) -------------


def _ensure_server_jar(adb: adbutils.AdbDevice) -> None:
    """Push the server jar to the device.

    Always pushed: with ``cleanup=true`` the server deletes its own jar on
    exit (verified on an Android 16 emulator), so nothing can be cached on
    the device side. The push is ~90 KB over USB/adb transport.
    """
    # as_file yields the real path for filesystem layouts and cleans up any temp extraction (zipped resources) on exit;
    # the push must therefore happen inside the context.
    package = version.__package__
    if package is None:
        raise RuntimeError("package is None")
    with resources.as_file(resources.files(package).joinpath("assets", SERVER_ASSET_NAME)) as jar:
        adb.sync.push(str(jar), REMOTE_JAR_PATH)


# --- control message encoders (pure functions, byte-exact) ---------------------


def encode_inject_keycode(action: int, keycode: int, repeat: int = 0, meta_state: int = 0) -> bytes:
    """Encode TYPE_INJECT_KEYCODE (14 bytes, big-endian)."""
    return struct.pack(">BBiii", TYPE_INJECT_KEYCODE, action, keycode, repeat, meta_state)


def encode_inject_touch(
    action: int,
    pointer_id: int,
    x: int,
    y: int,
    screen_width: int,
    screen_height: int,
    pressure: float = 1.0,
    action_button: int = 0,
    buttons: int = 0,
) -> bytes:
    """Encode TYPE_INJECT_TOUCH_EVENT (32 bytes, big-endian).

    Coordinates are pixels in the current video frame (the server maps them
    to the display); pressure is u16 fixed-point following scrcpy's
    ``sc_float_to_u16fp``: ``f * 2^16`` truncated, clamped to 0xFFFF.
    """
    pressure_u16 = min(int(pressure * 65536), 0xFFFF)
    return struct.pack(
        ">BBqiiHHHii",
        TYPE_INJECT_TOUCH_EVENT,
        action,
        pointer_id,
        x,
        y,
        screen_width,
        screen_height,
        pressure_u16,
        action_button,
        buttons,
    )


def encode_set_display_power(on: bool) -> bytes:
    """Encode TYPE_SET_DISPLAY_POWER (2 bytes)."""
    return struct.pack(">BB", TYPE_SET_DISPLAY_POWER, 1 if on else 0)


def encode_get_clipboard(copy_key: int = 0) -> bytes:
    """Encode TYPE_GET_CLIPBOARD (2 bytes). ``copy_key`` 1 copies, 2 cuts."""
    return struct.pack(">BB", TYPE_GET_CLIPBOARD, copy_key)


def encode_set_clipboard(text: str, paste: bool = False, sequence: int = 0) -> bytes:
    """Encode TYPE_SET_CLIPBOARD: i64 sequence, u8 paste, u32 length + UTF-8 text."""
    data = text.encode("utf-8")
    return struct.pack(">BqBI", TYPE_SET_CLIPBOARD, sequence, 1 if paste else 0, len(data)) + data


def parse_frame_meta(meta: bytes) -> tuple[int, int, bool, bool]:
    """Parse a 12-byte frame header into ``(pts, size, is_config, is_key_frame)``."""
    if len(meta) != FRAME_META_SIZE:
        raise ScrcpyError(f"frame meta must be {FRAME_META_SIZE} bytes, got {len(meta)}")
    pts_and_flags, size = struct.unpack(">qI", meta)
    is_config = bool(pts_and_flags & PACKET_FLAG_CONFIG)
    is_key_frame = bool(pts_and_flags & PACKET_FLAG_KEY_FRAME)
    return pts_and_flags, size, is_config, is_key_frame


def parse_device_messages(buffer: bytes) -> tuple[list[DeviceMessage], bytes]:
    """Parse complete device messages from ``buffer``; return ``(messages, unconsumed tail)``.

    Layout (scrcpy-server v3.1 DeviceMessageWriter): u8 type, then
    CLIPBOARD: i32 length + UTF-8; ACK_CLIPBOARD: i64 sequence;
    UHID_OUTPUT: u16 id, u16 length, data.
    """
    messages: list[DeviceMessage] = []
    pos = 0
    size = len(buffer)
    while pos < size:
        kind = buffer[pos]
        if kind == DEVICE_MESSAGE_CLIPBOARD or kind == DEVICE_MESSAGE_UHID_OUTPUT:
            head = 5
            if size - pos < head:
                break
            (length,) = struct.unpack_from(">i", buffer, pos + 1)
            if length < 0:
                raise ScrcpyError(f"negative length in device message: {length}")
            end = pos + head + length
            if size < end:
                break
            body = buffer[pos + head : end]
            if kind == DEVICE_MESSAGE_CLIPBOARD:
                messages.append(DeviceMessage(type=kind, text=body.decode("utf-8", "replace")))
            else:
                (uhid_id,) = struct.unpack_from(">H", buffer, pos + 1)
                messages.append(DeviceMessage(type=kind, sequence=uhid_id, data=body[2:]))
            pos = end
        elif kind == DEVICE_MESSAGE_ACK_CLIPBOARD:
            if size - pos < 9:
                break
            (sequence,) = struct.unpack_from(">q", buffer, pos + 1)
            messages.append(DeviceMessage(type=kind, sequence=sequence))
            pos += 9
        else:
            raise ScrcpyError(f"unknown device message type: {kind}")
    return messages, buffer[pos:]


# --- dispatcher: the connection's single active task ---------------------------


class _Dispatcher:
    """Holds the one active task; both channel threads dispatch through it.

    A task that is already done is skipped, so once the facade ends a task
    (window over, hard cap, connection closing) the channel threads stop
    touching it without any coordination beyond this lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._task: ScrcpyTask | None = None

    def attach(self, task: ScrcpyTask) -> None:
        with self._lock:
            if self._task is not None:
                raise ScrcpyError("a task is already active on this connection")
            self._task = task

    def clear(self) -> None:
        with self._lock:
            self._task = None

    def dispatch_frame(self, seq: int, frame: np.ndarray) -> None:
        with self._lock:
            task = self._task
        if task is None or task.done():
            return
        try:
            task.on_frame(seq, frame)
        except Exception as e:  # noqa: BLE001 - a task failure must not kill the stream
            task.fail(e)

    def dispatch_message(self, message: DeviceMessage) -> None:
        with self._lock:
            task = self._task
        if task is None or task.done():
            return  # no task: dropped (clipboard autosync is off, so this is unexpected)
        try:
            task.on_message(message)
        except Exception as e:  # noqa: BLE001
            task.fail(e)


# --- channel threads -------------------------------------------------------------


def _recv_slices(sock: socket.socket, size: int, stop_flag: Callable[[], bool], deadline: float | None, what: str) -> bytes:
    """Blocking recv of exactly ``size`` bytes, checked against ``stop_flag`` between short slices.

    ``deadline`` bounds the whole read (the handshake); None means the read
    is bounded only by the stop flag (the receive loop).
    """
    chunks: list[bytes] = []
    received = 0
    while received < size:
        if stop_flag():
            raise ScrcpyError(f"{what} stopped")
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise TimeoutError(f"{what} handshake timed out")
        sock.settimeout(RECV_SLICE if remaining is None else min(remaining, RECV_SLICE))
        try:
            chunk = sock.recv(size - received)
        except TimeoutError:  # slice elapsed; re-check stop flag and deadline
            continue
        if not chunk:
            raise ScrcpyError(f"{what} socket closed by peer")
        chunks.append(chunk)
        received += len(chunk)
    return b"".join(chunks)


class _ControlChannel:
    """The control channel: a thread owning the socket's receive side, plus a lock-serialized sender.

    The receive loop parses device messages and dispatches them to the active
    task. Sends come from any thread (the facade's workers, a task's action
    phase) and are written directly under one lock, so messages can never
    interleave on the wire. The socket is full-duplex; a thread blocked in
    ``recv`` does not block a concurrent ``sendall``.
    """

    def __init__(self, serial: str, dispatcher: _Dispatcher, sock: socket.socket, io_timeout: float = 0.5) -> None:
        self._serial = serial
        self._dispatcher = dispatcher
        self._sock: socket.socket | None = sock
        self._thread: threading.Thread | None = None
        self._send_lock = threading.Lock()
        self._stop_flag = False
        self._error: str | None = None
        sock.setblocking(True)
        sock.settimeout(io_timeout)  # bounds both a stalled send and one recv slice

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"scrcpy-control-{self._serial}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Signal the thread to exit; the thread itself closes the fd."""
        self._stop_flag = True
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def error(self) -> str | None:
        """Why the thread stopped, or None while it is running clean."""
        return self._error

    def send(self, payload: bytes) -> None:
        sock = self._sock
        if sock is None or self._stop_flag:
            raise ScrcpyError("control channel is not running")
        with self._send_lock:
            try:
                sock.sendall(payload)
            except OSError as e:
                raise ScrcpyError(f"control socket send failed: {e}") from e

    def _run(self) -> None:
        sock = self._sock
        buffer = b""
        try:
            if sock is None:
                return
            while not self._stop_flag:
                try:
                    data = sock.recv(4096)
                except TimeoutError:
                    continue
                if not data:
                    raise ScrcpyError("control socket closed by peer")
                buffer += data
                messages, buffer = parse_device_messages(buffer)
                for message in messages:
                    self._dispatcher.dispatch_message(message)
        except Exception as e:  # noqa: BLE001 - must not crash the process; recorded for the facade
            if not self._stop_flag:
                self._error = f"{type(e).__name__}: {e}"
        finally:
            self._stop_flag = True
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None


@dataclass
class _VideoMeta:
    codec_id: int
    width: int
    height: int


class _VideoChannel:
    """The video channel: one blocking thread owning the video socket from handoff to death.

    Pure stdlib by contract (``threading`` + blocking sockets): never import
    anyio here. The thread performs the video-side handshake (the only part
    with a deadline), then runs a self-pacing receive/decode loop for the
    life of the connection — decode speed backpressures the stream via TCP,
    so there is no queue or drop policy. Every decoded frame is published
    (latest frame + monotonic sequence number), appended to a small replay
    buffer, and dispatched to the active task. ``stop()`` only flags and
    ``shutdown()``s the socket; the thread itself closes the fd (closing a
    socket another thread is blocked receiving on is undefined behavior on
    Windows). This class is an internal seam: tests drive it synchronously
    through a socketpair; callers only ever see the ``ScrcpyConnection`` facade.
    """

    def __init__(
        self, serial: str, dispatcher: _Dispatcher, handshake_deadline: float = 0.0, replay_frames: int = REPLAY_BUFFER_FRAMES
    ) -> None:
        self._serial = serial
        self._handshake_deadline = handshake_deadline
        self._dispatcher = dispatcher
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._frame_seq = 0
        self._latest_bgr: np.ndarray | None = None
        self._video_meta: _VideoMeta | None = None
        self._ring: deque[tuple[int, np.ndarray]] = deque(maxlen=replay_frames)
        self._replaying = False  # a replay is dispatching: live frames wait so they cannot overtake it
        self._error: str | None = None  # why the thread stopped, None while running
        self._ready = False  # handshake completed
        self._stop_flag = False  # intentional stop; suppresses error recording

    # -- control surface (sync, called from the facade) -------------------------

    def start(self, video_sock: socket.socket) -> None:
        """Spawn the channel thread; it takes ownership of ``video_sock``."""
        self._sock = video_sock
        video_sock.setblocking(True)
        self._thread = threading.Thread(target=self._run, name=f"scrcpy-video-{self._serial}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Signal the thread to exit and unblock its ``recv`` via shutdown. Never closes the fd."""
        self._stop_flag = True
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def is_ready(self) -> bool:
        return self._ready

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def error(self) -> str | None:
        """Why the thread stopped, or None while it is running clean."""
        return self._error

    def seq(self) -> int:
        """Current frame sequence number (no frame copy — cheap to poll)."""
        with self._lock:
            return self._frame_seq

    def size(self) -> tuple[int, int] | None:
        """``(width, height)`` of the latest frame, or None before the first one. Copies nothing."""
        with self._lock:
            if self._latest_bgr is None:
                return None
            height, width = self._latest_bgr.shape[:2]
            return width, height

    def snapshot(self) -> tuple[int, np.ndarray | None]:
        """Return ``(frame_seq, copy of latest BGR frame or None)``."""
        with self._lock:
            if self._latest_bgr is None:
                return self._frame_seq, None
            return self._frame_seq, self._latest_bgr.copy()

    def snapshot_meta(self) -> _VideoMeta | None:
        """Return the codec/dimensions metadata, or None before the handshake."""
        with self._lock:
            return self._video_meta

    def attach(self, task: ScrcpyTask) -> None:
        """Make ``task`` the active one and replay the frames it asked for.

        Frames at or after ``task.after_seq`` that are still in the replay
        buffer are dispatched first, oldest to newest, so a task submitted
        after an external action still sees everything since its baseline.
        A frame decoded while the replay runs is dispatched after it, never
        before a frame that is older.
        """
        if not self.is_running() or self._stop_flag:
            raise ScrcpyError(f"scrcpy connection for {self._serial!r} is not running")
        self._dispatcher.attach(task)
        after = task.after_seq
        if after is None:
            return
        with self._lock:
            self._replaying = True
            ring = self._ring
            full = len(ring) == ring.maxlen
            oldest = ring[0][0] if ring else None
            replay = [item for item in ring if item[0] >= after]
        try:
            if full and oldest is not None and oldest > after:  # the baseline frame itself is gone
                task._note_replay_truncated()
            for seq, frame in replay:
                self._dispatcher.dispatch_frame(seq, frame)
            with self._lock:
                self._replaying = False
                last = replay[-1][0] if replay else after
                caught = [item for item in self._ring if item[0] > last]
            for seq, frame in caught:
                self._dispatcher.dispatch_frame(seq, frame)
        finally:
            self._replaying = False

    # -- thread body -------------------------------------------------------------

    def _stopped(self) -> bool:
        return self._stop_flag

    def _run(self) -> None:
        sock = self._sock
        try:
            if sock is None:
                return  # not started; nothing to own
            codec = self._handshake(sock, self._handshake_deadline)
            self._ready = True
            self._loop(sock, codec)
        except Exception as e:  # noqa: BLE001 - must not crash the process; recorded for the facade
            if not self._stop_flag:
                with self._lock:
                    self._error = f"{type(e).__name__}: {e}"
            self._ready = False
        finally:
            # the thread owns the fd end-to-end: only it may close the socket
            self._stop_flag = True  # a dead thread must not be "stopped again" into an error
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None

    def _handshake(self, sock: socket.socket, deadline: float) -> av.CodecContext:
        """Consume the dummy byte, device and codec metadata, then build the H.264 context."""
        import av

        stopped = self._stopped
        dummy = _recv_slices(sock, 1, stopped, deadline, "video")[0]
        if dummy != 0:
            raise ScrcpyError(f"scrcpy handshake failed on device {self._serial!r}: bad dummy byte")
        _recv_slices(sock, DEVICE_NAME_LENGTH, stopped, deadline, "video")  # device meta; content unused
        codec_meta = _recv_slices(sock, VIDEO_CODEC_META_SIZE, stopped, deadline, "video")
        codec_id, width, height = struct.unpack(">iii", codec_meta)
        if codec_id < 0:
            # see Streamer.writeDisableStream: the device disabled the stream
            raise ScrcpyError(f"scrcpy-server disabled the video stream on device {self._serial!r} (error code {codec_id})")
        with self._lock:
            self._video_meta = _VideoMeta(codec_id=codec_id, width=width, height=height)
        codec = av.CodecContext.create("h264", "r")
        codec.thread_count = 1  # immutable after open; one decoder thread per device, cross-device parallelism instead
        return codec

    def _loop(self, sock: socket.socket, codec: av.CodecContext) -> None:
        stopped = self._stopped
        while not self._stop_flag:
            meta = _recv_slices(sock, FRAME_META_SIZE, stopped, None, "video")
            _, size, _, _ = parse_frame_meta(meta)
            payload = _recv_slices(sock, size, stopped, None, "video")
            if self._stop_flag:
                break
            bgr = self._decode_payload(codec, payload)
            if bgr is None:
                continue
            with self._lock:
                self._latest_bgr = bgr
                self._frame_seq += 1
                seq = self._frame_seq
                self._ring.append((seq, bgr))
                during_replay = self._replaying
            if not during_replay:  # a replay in progress dispatches this frame itself, in order
                self._dispatcher.dispatch_frame(seq, bgr)

    def _decode_payload(self, codec: av.CodecContext, payload: bytes) -> np.ndarray | None:
        """Decode one H.264 payload; returns the last frame, or None."""
        last: np.ndarray | None = None
        for packet in codec.parse(payload):
            # av's stubs omit CodecContext.decode, though it exists at runtime
            for frame in codec.decode(packet):  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[missing-attribute]
                last = frame.to_ndarray(format="bgr24")
        return last


def _join_details(*parts: str) -> str:
    """Join the non-empty ``parts`` with a space: how notes accumulate in ``TaskResult.detail``."""
    return " ".join(filter(None, parts))


# --- connection -----------------------------------------------------------------


class ScrcpyConnection:
    """Single-device scrcpy-server attachment: one long-lived connection, tasks run on it.

    One live attachment of this process to the scrcpy-server on a device
    (device-scoped, never request-scoped; nothing to do with MCP client
    sessions). It is created on first use and closed only by an explicit
    close, a device disconnect, or process exit. The connection is fixed
    around physics — channels, decode, dispatch, the task clock; every
    unit of work is a :class:`~u2mcp.core.scrcpy_tasks.ScrcpyTask` run
    through :meth:`run_task`. Callers obtain instances only through
    :func:`get_scrcpy_connection` and never construct one directly.
    """

    def __init__(
        self,
        serial: str,
        adb_device: adbutils.AdbDevice,
        max_size: int = 0,
        max_fps: int = 30,
        video_bit_rate: int = 8_000_000,
        connect_timeout: float = 15.0,
    ) -> None:
        self._serial = serial
        self._adb = adb_device
        self._scid: int | None = None  # random per-start; identifies our server instance
        self._max_size = max_size
        self._max_fps = max_fps
        self._video_bit_rate = video_bit_rate
        self._connect_timeout = connect_timeout

        self._task_lock = Lock()  # one task at a time per connection; callers queue here
        self._dispatcher = _Dispatcher()
        self._video_channel: _VideoChannel | None = None
        self._control: _ControlChannel | None = None
        self._server_proc_conn: adbutils.AdbConnection | None = None  # adb shell running app_process
        self._closed = False

    # -- lifecycle ---------------------------------------------------------

    @property
    def serial(self) -> str:
        return self._serial

    @property
    def video_meta(self) -> _VideoMeta | None:
        """Codec id and stream dimensions, available once the handshake is done."""
        if self._video_channel is None:
            return None
        return self._video_channel.snapshot_meta()

    def is_alive(self) -> bool:
        return (
            not self._closed
            and self._video_channel is not None
            and self._video_channel.is_running()
            and self._control is not None
            and self._control.is_running()
        )

    def video_size(self) -> tuple[int, int]:
        """``(width, height)`` of the current video frame: the coordinate space for touch.

        Taken from the latest decoded frame so it always matches what a
        caller saw; falls back to the codec meta before the first frame.
        """
        channel = self._video_channel
        if channel is not None:
            size = channel.size()
            if size is not None:
                return size
            meta = channel.snapshot_meta()
            if meta is not None:
                return meta.width, meta.height
        raise ScrcpyError(f"scrcpy connection for {self._serial!r} has no video size yet")

    @property
    def dead_reason(self) -> str | None:
        """Why a channel stopped, or None while both are running."""
        for channel in (self._video_channel, self._control):
            if channel is not None and channel.error() is not None:
                return channel.error()
        return None

    # -- running a task ------------------------------------------------------

    async def run_task(self, task: ScrcpyTask, timeout: float | None = None) -> TaskResult:
        """Run one task on the connection and return its outcome.

        The action phase ``task.run(ctx)`` runs first on a worker thread. If
        the task is not done after it, the connection dispatches frames and
        device messages to it for ``task.window`` seconds — replaying the
        frames since ``task.after_seq`` first — then ends the window. A task
        that must receive a reply sends its request in ``on_attached``, which
        runs once the task is attached. Tasks on one device are serialized; a
        concurrent caller waits here. ``timeout`` is a hard cap on the whole
        call and produces a ``cancelled`` result; by default it is the window
        plus a margin.

        If the connection dies while the task is running, the call raises
        ``ScrcpyError``: an action the task sent may have taken effect, and
        nothing is retried automatically. The next call rebuilds the
        connection.
        """
        async with self._task_lock:
            if not self.is_alive():
                raise ScrcpyError(f"scrcpy connection for {self._serial!r} is not running")
            now = time.monotonic()
            task._begin(now)
            cap = now + (timeout if timeout is not None else max(task.window + 5.0, 5.0))
            try:
                await to_thread.run_sync(self._action_phase, task)
                self._refuse_if_dead(task)
                if not task.done():
                    channel = self._video_channel
                    if channel is None:
                        raise ScrcpyError(f"scrcpy connection for {self._serial!r} has no video channel")
                    await to_thread.run_sync(channel.attach, task)
                    if not task.done():
                        await to_thread.run_sync(self._guarded, task, task.on_attached, _JobPort(self))
                        self._refuse_if_dead(task)
                    await self._await_window(task, cap)
            finally:
                self._dispatcher.clear()
                if not task.done():  # the caller was cancelled, or the connection died
                    task.cancel("abandoned before it finished")
            return await to_thread.run_sync(self._finalize, task)

    def _action_phase(self, task: ScrcpyTask) -> None:
        try:
            task.run(_JobPort(self))
        except Exception as e:  # noqa: BLE001 - a failed action phase is a task failure, not a crash
            task.fail(e)

    def _refuse_if_dead(self, task: ScrcpyTask) -> None:
        """A connection lost while a task runs makes the task's result unknown: raise, never report it."""
        reason = self.dead_reason
        if reason is None and self.is_alive():
            return
        task.cancel(f"the connection was lost: {reason}")
        raise ScrcpyError(
            f"scrcpy connection for {self._serial!r} died while running a task; "
            f"any action it sent has an unknown result: {reason}"
        )

    async def _await_window(self, task: ScrcpyTask, cap: float) -> None:
        while True:
            if task.done():
                return
            self._refuse_if_dead(task)
            now = time.monotonic()
            self._guarded(task, task.on_poll, now)
            wait = min(task.remaining(now), cap - now)
            if wait <= 0:
                if task.remaining(now) <= 0:
                    self._guarded(task, task.on_window_end)
                else:
                    task.cancel("hard timeout")
                return
            await anyio.sleep(min(wait, 0.02))

    @staticmethod
    def _guarded(task: ScrcpyTask, hook: Callable[..., object], *args: object) -> None:
        try:
            hook(*args)
        except Exception as e:  # noqa: BLE001 - a task bug must not kill the connection
            task.fail(e)

    @staticmethod
    def _finalize(task: ScrcpyTask) -> TaskResult:
        try:
            extra = task.finalize()
        except Exception as e:  # noqa: BLE001 - the task is already done; report the loss instead
            extra = {"detail": _join_details(task.result().detail, f"finalize failed: {type(e).__name__}: {e}")}
        if task.replay_truncated:
            extra = {**extra, "detail": _join_details(extra.get("detail", task.result().detail), "replay_truncated")}
        return replace(task.result(), **extra) if extra else task.result()

    # -- provisioning --------------------------------------------------------

    async def start(self) -> None:
        """Provision the server, connect both channels and start their threads."""
        try:
            import av  # noqa: F401  (heavy import; only needed to decode)
        except ImportError as e:
            raise ScrcpyError("PyAV is required for the scrcpy video channel.") from e

        # --- provisioning: one-shot, bounded adb transport ops (to_thread) ---
        # the server parses scid with signed Integer.parseInt(…, 16): hex, and < 2^31
        self._scid = random.getrandbits(31)
        await to_thread.run_sync(_ensure_server_jar, self._adb)
        try:
            await to_thread.run_sync(self._spawn_server)
            await self._connect_channels(deadline_offset=self._connect_timeout)
        except BaseException:
            self.close()  # the server was spawned: never leave it running behind a failed start
            raise

    async def _connect_channels(self, deadline_offset: float) -> None:
        deadline = time.monotonic() + deadline_offset
        last_error: Exception | None = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ScrcpyError(f"timed out connecting to scrcpy-server on device {self._serial!r}: {last_error}")
            try:
                video_sock, control_sock = await to_thread.run_sync(self._open_channels)
            except (adbutils.AdbError, OSError) as e:
                if await self._server_died():
                    raise ScrcpyError(f"scrcpy-server exited prematurely on device {self._serial!r}") from e
                last_error = e
                await anyio.sleep(0.2)
                continue
            break

        # --- streams: hand each socket to its channel thread ------------------
        # the video handshake inside the thread is terminal: the server has
        # already paired this video/control connection pair, so a failed or
        # timed-out handshake leaves the wire desynced — never retry it
        channel = _VideoChannel(self._serial, self._dispatcher, handshake_deadline=deadline)
        # send_dummy_byte applies to the video socket only (server→client,
        # consumed by the channel handshake); the control socket carries no
        # dummy in either direction (verified against scrcpy-server v3.1)
        control = _ControlChannel(self._serial, self._dispatcher, control_sock)
        self._video_channel = channel
        self._control = control
        control.start()
        channel.start(video_sock)
        try:
            with anyio.move_on_after(max(0.0, deadline - time.monotonic())) as scope:
                while not channel.is_ready():
                    for name, failure in (
                        ("video channel", channel.error()),
                        ("control channel", control.error()),
                    ):
                        if failure is not None:
                            raise ScrcpyError(f"{name} stopped during the handshake: {failure}")
                    if not control.is_running():
                        raise ScrcpyError("scrcpy control channel stopped during the handshake")
                    await anyio.sleep(0.005)
            if scope.cancelled_caught:
                raise TimeoutError("scrcpy handshake timed out")
        except (ScrcpyError, TimeoutError) as e:
            self.close()
            raise ScrcpyError(f"scrcpy handshake failed on device {self._serial!r}: {e}") from e

    def _kill_server(self) -> None:
        conn = self._server_proc_conn
        if conn is not None:
            try:
                conn.close()  # closing the adb shell kills app_process
            except OSError:
                pass
            self._server_proc_conn = None

    def _open_channels(self) -> tuple[socket.socket, socket.socket]:
        name = socket_name(self._scid)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        network = adbutils.Network.LOCAL_ABSTRACT
        video_sock = self._adb.create_connection(network, name)
        try:
            control_sock = self._adb.create_connection(network, name)
        except BaseException:
            video_sock.close()
            raise
        return video_sock, control_sock

    def _spawn_server(self) -> None:
        options = [
            "log_level=warn",
            f"scid={self._scid:x}",  # the server parses scid as hex
            f"max_size={self._max_size}",
            f"max_fps={self._max_fps}",
            f"video_bit_rate={self._video_bit_rate}",
            "video=true",
            "audio=false",
            "control=true",
            # the server only answers explicit clipboard requests, so a
            # device message never arrives outside a task's window
            "clipboard_autosync=false",
            "tunnel_forward=true",
            "send_dummy_byte=true",
            "send_device_meta=true",
            "send_frame_meta=true",
            "send_codec_meta=true",
            "cleanup=true",
        ]
        command = f"CLASSPATH={REMOTE_JAR_PATH} app_process / com.genymobile.scrcpy.Server {SCRCPY_SERVER_VERSION} " + " ".join(
            options
        )
        self._server_proc_conn = self._adb.open_shell(command)

    async def _server_died(self) -> bool:
        conn = self._server_proc_conn
        if conn is None:
            return True
        sock = conn.conn
        sock.setblocking(False)
        # nonblocking drain-peek on the adb shell stream: EOF means the
        # spawned server is gone; pending output is server diagnostics, so
        # drain it (it is never read elsewhere) to keep EOF detectable on
        # later probes; an idle output-free stream means the server is alive.
        # Nonblocking syscalls never stall the event loop, so no checkpoint.
        try:
            return sock.recv(4096) == b""
        except BlockingIOError:
            return False
        except OSError:
            return True

    # -- teardown --------------------------------------------------------------

    def close(self) -> None:
        """Tear down both channels and the on-device server. Idempotent."""
        self._closed = True
        for channel in (self._video_channel, self._control):
            if channel is not None:
                # flags + shutdown only; each channel thread closes its own fd
                channel.stop()
        self._video_channel = None
        self._control = None
        self._kill_server()


class _JobPort:
    """What the connection grants a task's action phase (the ``TaskContext``)."""

    def __init__(self, connection: ScrcpyConnection) -> None:
        self._connection = connection

    def send(self, payload: bytes) -> None:
        connection = self._connection
        control = connection._control
        if control is None or connection._closed:
            raise ScrcpyError(f"scrcpy connection for {connection._serial!r} is not running")
        try:
            control.send(payload)
        except ScrcpyError as e:
            # a dead control channel invalidates the whole connection; tear
            # it down so the next get_scrcpy_connection() call rebuilds cleanly
            connection.close()
            raise ScrcpyError(f"control socket send failed on device {connection._serial!r}: {e}") from e

    def tap(self, x: int, y: int) -> None:
        width, height = self._connection.video_size()
        self.send(
            encode_inject_touch(ACTION_DOWN, pointer_id=-1, x=x, y=y, screen_width=width, screen_height=height)
            + encode_inject_touch(ACTION_UP, pointer_id=-1, x=x, y=y, screen_width=width, screen_height=height)
        )

    def press_key(self, keycode: int, meta_state: int = 0) -> None:
        self.send(
            encode_inject_keycode(ACTION_DOWN, keycode, meta_state=meta_state)
            + encode_inject_keycode(ACTION_UP, keycode, meta_state=meta_state)
        )

    def set_screen_power(self, on: bool) -> None:
        self.send(encode_set_display_power(on))

    def get_clipboard(self) -> None:
        self.send(encode_get_clipboard())

    def set_clipboard(self, text: str, paste: bool = False) -> None:
        self.send(encode_set_clipboard(text, paste=paste))

    def baseline(self) -> int:
        channel = self._connection._video_channel
        if channel is None:
            raise ScrcpyError(f"scrcpy connection for {self._connection._serial!r} has no video channel")
        return channel.seq()

    def video_size(self) -> tuple[int, int]:
        return self._connection.video_size()

    def latest_frame(self) -> tuple[int, np.ndarray] | None:
        channel = self._connection._video_channel
        if channel is None:
            return None
        seq, frame = channel.snapshot()
        return (seq, frame) if frame is not None else None


# --- per-serial registry ---------------------------------------------------------


@dataclass
class _ConnectionEntry:
    """Per-serial slot so concurrent device access never serializes globally."""

    lock: Lock  # async; held across start(), which may take up to connect_timeout
    connection: ScrcpyConnection | None = None


_entries: dict[str, _ConnectionEntry] = {}
_entries_lock = threading.Lock()  # guards the registry dict only; never spans an await


async def get_scrcpy_connection(
    serial: str,
    adb_device: adbutils.AdbDevice | None = None,
    max_size: int = 0,
    max_fps: int = 30,
    video_bit_rate: int = 8_000_000,
    connect_timeout: float = 15.0,
) -> ScrcpyConnection:
    """Get or create the long-lived scrcpy connection for a serial; reconnects dead ones.

    Contract for callers: this call already retries internally until
    ``connect_timeout`` elapses, so callers MUST NOT retry on ``ScrcpyError``
    (an outer retry would multiply the wait). Every outcome is raised as
    ``ScrcpyError`` within at most ``connect_timeout`` seconds.
    """
    with _entries_lock:
        entry = _entries.get(serial)
        if entry is None:
            entry = _ConnectionEntry(lock=Lock())
            _entries[serial] = entry
    async with entry.lock:
        if entry.connection is not None and entry.connection.is_alive():
            return entry.connection
        if entry.connection is not None:
            entry.connection.close()
        if adb_device is None:
            adb_device = adbutils.adb.device(serial)
        connection = ScrcpyConnection(
            serial,
            adb_device,
            max_size=max_size,
            max_fps=max_fps,
            video_bit_rate=video_bit_rate,
            connect_timeout=connect_timeout,
        )
        await connection.start()
        entry.connection = connection
        return connection


async def close_scrcpy_connection(serial: str) -> bool:
    """Close the connection for a serial. Returns True if one existed."""
    with _entries_lock:
        entry = _entries.pop(serial, None)
    if entry is None:
        return False
    async with entry.lock:
        if entry.connection is not None:
            entry.connection.close()
        entry.connection = None
    return True


async def close_all_connections() -> None:
    """Close every active connection (used on server shutdown)."""
    with _entries_lock:
        entries = list(_entries.values())
        _entries.clear()
    for entry in entries:
        async with entry.lock:
            if entry.connection is not None:
                entry.connection.close()
            entry.connection = None
