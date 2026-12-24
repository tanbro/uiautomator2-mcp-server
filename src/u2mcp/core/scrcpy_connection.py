"""scrcpy-server connection management: one attachment per device.

Pushes a bundled scrcpy-server jar to the device, spawns it via `app_process`,
then talks to it over two adb-transported sockets. The split is **by channel,
not by thread** (ADR-0001):

- video channel (bulk, self-paced H.264 stream): owned WHOLESALE by one
  dedicated blocking thread per connection (`_VideoChannel`, pure stdlib — it
  must never import anyio). The channel owns the video socket lifecycle from
  handoff to death, including the video-side handshake and PyAV decoding.
  Pacing needs no queue: a slow decoder simply reads slower and the server
  is backpressured by TCP.
- control channel (discrete, latency-sensitive): one blocking socket behind
  a thread-safe ``_ControlSender`` — the async facade hops to a channel
  thread for sends, tasks use the same sender synchronously via
  :class:`~u2mcp.core.scrcpy_tasks.TaskContext`, and one ``threading.Lock``
  serializes both onto the wire. Its only async recv is the 1-byte
  handshake dummy via `recv_exact`.

Ownership boundary: everything BEFORE the video socket is handed to the
channel is provisioning (`_ensure_server_jar`, `_spawn_server`,
`_open_channels`) and belongs to `ScrcpyConnection.start()`, run via
`anyio.to_thread` (adbutils has no async API). The channel's ownership starts
at socket handoff and ends when the thread closes its own socket.

The binary encoders are pure functions mirroring the wire format of
scrcpy-server v3.1 exactly (see ``tests/unit/test_scrcpy_packets.py``).
"""

from __future__ import annotations

import random
import socket
import struct
import threading
import time
from dataclasses import dataclass
from importlib import resources
from typing import TYPE_CHECKING

import adbutils
import anyio
from anyio import Lock, to_thread

from .. import version
from .scrcpy_tasks import TaskContext

if TYPE_CHECKING:
    import av
    import numpy as np  # runtime dep of the optional `vision` extra

    from .scrcpy_tasks import ScrcpyTask, TaskResult

__all__ = (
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
TYPE_INJECT_TEXT = 1
TYPE_INJECT_TOUCH_EVENT = 2
TYPE_BACK_OR_SCREEN_ON = 4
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
    """Push the server jar only if the device doesn't already have it.

    Existence on the device is trusted because (a) ``REMOTE_JAR_PATH`` embeds
    the version, (b) the jar content is pinned by the fetch script's sha256,
    and (c) the ``u2mcp/`` namespace never collides with desktop scrcpy.
    Do NOT replace the on-device stat with a process-local "already pushed"
    flag: it lies after a device reboot/swap or manual cleanup.
    """
    if adb.sync.exists(REMOTE_JAR_PATH):
        return
    # as_file yields the real path for filesystem layouts and cleans up any temp extraction (zipped resources) on exit;
    # the push must therefore happen inside the context.
    package = version.__package__
    if package is None:
        raise RuntimeError("package is None")
    with resources.as_file(resources.files(package).joinpath("assets", SERVER_ASSET_NAME)) as jar:
        adb.sync.push(str(jar), REMOTE_JAR_PATH)


# --- fine-grained async socket IO over nonblocking sockets (control channel) ----


async def recv_exact(sock: socket.socket, size: int) -> bytes:
    """Receive exactly ``size`` bytes from a nonblocking socket.

    Yields to the event loop via ``anyio.wait_readable`` while the
    peer has nothing to deliver. Raises ``ScrcpyError`` when the peer closes.
    """
    chunks: list[bytes] = []
    received = 0
    while received < size:
        await anyio.wait_readable(sock)
        try:
            chunk = sock.recv(size - received)
        except BlockingIOError:
            continue  # readiness race; wait again
        if not chunk:
            raise ScrcpyError(f"socket closed by peer while receiving ({received}/{size} bytes read)")
        chunks.append(chunk)
        received += len(chunk)
    return b"".join(chunks)


# --- control message encoders (pure functions, byte-exact) ---------------------


def encode_inject_keycode(action: int, keycode: int, repeat: int = 0, meta_state: int = 0) -> bytes:
    """Encode TYPE_INJECT_KEYCODE (14 bytes, big-endian)."""
    return struct.pack(">BBiii", TYPE_INJECT_KEYCODE, action, keycode, repeat, meta_state)


def encode_inject_text(text: str) -> bytes:
    """Encode TYPE_INJECT_TEXT (4-byte big-endian length + UTF-8, max 300 bytes)."""
    data = text.encode("utf-8")
    if len(data) > 300:
        raise ValueError(f"text too long for TYPE_INJECT_TEXT: {len(data)} > 300 bytes")
    return struct.pack(">BI", TYPE_INJECT_TEXT, len(data)) + data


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

    Coordinates are plain pixel ints; pressure is u16 fixed-point following
    scrcpy's ``sc_float_to_u16fp``: ``f * 2^16`` truncated, clamped to 0xFFFF.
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


def encode_back_or_screen_on(action: int = ACTION_DOWN) -> bytes:
    """Encode TYPE_BACK_OR_SCREEN_ON (2 bytes)."""
    return struct.pack(">BB", TYPE_BACK_OR_SCREEN_ON, action)


def encode_set_display_power(on: bool) -> bytes:
    """Encode TYPE_SET_DISPLAY_POWER (2 bytes)."""
    return struct.pack(">BB", TYPE_SET_DISPLAY_POWER, 1 if on else 0)


def parse_frame_meta(meta: bytes) -> tuple[int, int, bool, bool]:
    """Parse a 12-byte frame header into ``(pts, size, is_config, is_key_frame)``."""
    if len(meta) != FRAME_META_SIZE:
        raise ScrcpyError(f"frame meta must be {FRAME_META_SIZE} bytes, got {len(meta)}")
    pts_and_flags, size = struct.unpack(">qI", meta)
    is_config = bool(pts_and_flags & PACKET_FLAG_CONFIG)
    is_key_frame = bool(pts_and_flags & PACKET_FLAG_KEY_FRAME)
    return pts_and_flags, size, is_config, is_key_frame


# --- control sender (blocking socket + one lock shared by async and tasks) -------


class _ControlSender:
    """Thread-safe sender serializing the control channel onto one wire.

    The control socket runs in bounded-blocking mode (a stall is an error,
    not a way of life): ``sendall`` on a timeout socket raises instead of
    hanging. The async facade hops to a channel thread for its sends; tasks
    call the same object synchronously from ``run(ctx)`` — the lock makes
    both paths wire-sequential, so messages can never interleave.
    """

    def __init__(self, sock: socket.socket, send_timeout: float = 5.0) -> None:
        self._sock = sock
        self._lock = threading.Lock()
        sock.settimeout(send_timeout)

    def send(self, payload: bytes) -> None:
        with self._lock:
            try:
                self._sock.sendall(payload)
            except OSError as e:
                raise ScrcpyError(f"control socket send failed: {e}") from e


# --- video channel (pure stdlib; owns the video socket from handoff to death) ----


@dataclass
class _VideoMeta:
    codec_id: int
    width: int
    height: int


class _VideoChannel:
    """The Connection's video channel, implemented as one blocking thread.

    Sibling of ``_ControlSender`` (the control channel): ``ScrcpyConnection``
    owns channels; this class IS the video one. Future bulk-stream channels
    (e.g. ``_AudioChannel``) follow the same template — socket-owning thread,
    terminal handshake, self-pacing loop, dispatch to the matching task hook,
    same close/shutdown discipline.

    Pure stdlib by contract (``threading`` + blocking sockets): never import
    anyio here. The thread performs the video-side handshake, then runs a
    self-pacing recv/decode loop — decode speed backpressures the stream via
    TCP, so no queue or drop policy exists. ``stop()`` only flags and
    ``shutdown()``s the socket; the thread itself closes the fd (closing a
    socket another thread is blocked receiving on is undefined behavior on
    Windows). This class is an internal seam: tests drive it synchronously
    through a socketpair; callers only ever see the ``ScrcpyConnection`` façade.
    """

    def __init__(self, serial: str) -> None:
        self._serial = serial
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None
        self._deadline = 0.0
        self._lock = threading.Lock()
        self._frame_seq = 0
        self._latest_bgr: np.ndarray | None = None
        self._video_meta: _VideoMeta | None = None
        self._error: str | None = None  # why the thread stopped, None while running
        self._ready = False  # handshake completed
        self._stop_flag = False  # intentional stop; suppresses error recording
        self._task_guard = threading.Lock()
        self._active_task: ScrcpyTask | None = None  # single active task; facade serializes

    # -- control surface (sync, called from the façade) -------------------------

    def start(self, video_sock: socket.socket, deadline: float) -> None:
        """Spawn the channel thread; it takes ownership of ``video_sock``."""
        self._sock = video_sock
        self._deadline = deadline
        self._thread = threading.Thread(target=self._run, name=f"scrcpy-video-{self._serial}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Signal the thread to exit and unblock its ``recv`` via shutdown.

        Never closes the fd here: the thread closes its own socket.
        """
        self._stop_flag = True
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def join(self, timeout: float) -> None:
        """Block until the thread exits (caller decides whether to hop threads)."""
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)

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

    # -- task surface (sync, called from the façade) ------------------------------

    def submit_task(self, task: ScrcpyTask, deadline: float) -> None:
        """Activate a task; decoded frames are dispatched to it until done."""
        with self._task_guard:
            if self._stop_flag or not self.is_running():
                raise ScrcpyError(f"scrcpy video channel for {self._serial!r} is not running")
            if self._active_task is not None:
                raise ScrcpyError(f"a video task is already active on {self._serial!r}")
            task.start(deadline)
            self._active_task = task

    def cancel_task(self) -> None:
        """Deactivate the active task, finishing it as ``expired`` if needed."""
        with self._task_guard:
            task = self._active_task
            if task is None:
                return
            if not task.done():
                task.expire()
            self._active_task = None

    def _dispatch(self, seq: int, frame: np.ndarray) -> None:
        """Hand one decoded frame to the active task (zero copy) and retire it."""
        with self._task_guard:
            task = self._active_task
        if task is None or task.done():
            return
        try:
            task.on_frame(seq, frame)
        except Exception as e:  # noqa: BLE001 - a task failure must not kill the stream
            task.fail(e)
        if task.finished() or task.expired(time.monotonic()):
            if not task.done():
                task.expire()
            with self._task_guard:
                if self._active_task is task:
                    self._active_task = None

    # -- thread body -------------------------------------------------------------

    def _run(self) -> None:
        sock = self._sock
        try:
            if sock is None:
                return  # not started; nothing to own
            codec = self._handshake(sock)
            self._ready = True
            self._loop(sock, codec)
        except Exception as e:  # noqa: BLE001 - must not crash the process; recorded for the façade
            if not self._stop_flag:
                with self._lock:
                    self._error = f"{type(e).__name__}: {e}"
        finally:
            # the thread owns the fd end-to-end: only it may close the socket
            self._stop_flag = True  # a dead thread must not be "stopped again" into an error
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None

    def _recv_exact(self, sock: socket.socket, size: int) -> bytes:
        """Blocking recv of exactly ``size`` bytes, bounded by the deadline.

        The deadline is applied in ~0.1s slices with a stop-flag check between
        slices: on Windows, Python's socket timeout mode is select-based, so
        ``shutdown()`` does NOT interrupt a pending recv — slicing is what
        makes ``stop()`` take effect within ~0.1s instead of at the deadline.
        """
        chunks: list[bytes] = []
        received = 0
        while received < size:
            if self._stop_flag:
                raise ScrcpyError("video channel stopped")
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("video handshake timed out")
            sock.settimeout(min(remaining, 0.1))
            try:
                chunk = sock.recv(size - received)
            except TimeoutError:  # slice elapsed; re-check stop flag and deadline
                continue
            if not chunk:
                raise ScrcpyError("video socket closed by peer")
            chunks.append(chunk)
            received += len(chunk)
        return b"".join(chunks)

    def _handshake(self, sock: socket.socket) -> av.CodecContext:
        """Consume dummy/device/codec metadata, then build the H.264 context."""
        import av

        dummy = self._recv_exact(sock, 1)
        if dummy != b"\x00":
            raise ScrcpyError(f"scrcpy handshake failed on device {self._serial!r}: bad dummy byte")
        self._recv_exact(sock, DEVICE_NAME_LENGTH)  # device meta; content unused
        codec_meta = self._recv_exact(sock, VIDEO_CODEC_META_SIZE)
        codec_id, width, height = struct.unpack(">iii", codec_meta)
        if codec_id < 0:
            # see Streamer.writeDisableStream: the device disabled the stream
            raise ScrcpyError(f"scrcpy-server disabled the video stream on device {self._serial!r} (error code {codec_id})")
        with self._lock:
            self._video_meta = _VideoMeta(codec_id=codec_id, width=width, height=height)
        return av.CodecContext.create("h264", "r")

    def _loop(self, sock: socket.socket, codec: av.CodecContext) -> None:
        while not self._stop_flag:
            meta = self._recv_exact(sock, FRAME_META_SIZE)
            if self._stop_flag:
                break
            _, size, _, _ = parse_frame_meta(meta)
            payload = self._recv_exact(sock, size)
            if self._stop_flag:
                break
            bgr = self._decode_payload(codec, payload)
            if bgr is not None:
                with self._lock:
                    self._latest_bgr = bgr
                    self._frame_seq += 1
                    seq = self._frame_seq
                self._dispatch(seq, bgr)

    def _decode_payload(self, codec: av.CodecContext, payload: bytes) -> np.ndarray | None:
        """Decode one H.264 payload; returns the last frame, or None."""
        last: np.ndarray | None = None
        for packet in codec.parse(payload):
            # av's stubs omit CodecContext.decode, though it exists at runtime
            for frame in codec.decode(packet):  # type: ignore[attr-defined]  # pyright: ignore[reportAttributeAccessIssue]  # ty: ignore[missing-attribute]
                last = frame.to_ndarray(format="bgr24")
        return last


# --- connection -----------------------------------------------------------------


class ScrcpyConnection:
    """Single-device scrcpy-server attachment with video decode and control send.

    One live attachment of this process to the scrcpy-server on a device
    (device-scoped, never request-scoped); nothing to do with MCP client
    sessions. It is the solidified Connection manager of the design (see
    the spec): fixed around physics only, with per-action work expressed as
    :class:`~u2mcp.core.scrcpy_tasks.ScrcpyTask` subclasses run through
    :meth:`run_task`. Callers obtain instances only through
    :func:`get_scrcpy_connection` and never construct or close one directly
    (except an explicit ``vision_session_close``).
    """

    def __init__(
        self,
        serial: str,
        adb_device: adbutils.AdbDevice,
        max_size: int = 0,
        max_fps: int = 30,
        video_bit_rate: int = 8_000_000,
        audio: bool = False,
        connect_timeout: float = 15.0,
    ) -> None:
        self._serial = serial
        self._adb = adb_device
        self._scid: int | None = None  # random per-start; identifies our server instance
        self._max_size = max_size
        self._max_fps = max_fps
        self._video_bit_rate = video_bit_rate
        # reserved for the future audio channel; no audio decode pipeline
        # exists yet — enabling it only lets the server emit the stream
        self._audio = audio
        self._connect_timeout = connect_timeout

        self._task_lock = Lock()  # single active task per connection; callers queue here
        self._video_channel: _VideoChannel | None = None
        self._control_sock: socket.socket | None = None
        self._control_sender: _ControlSender | None = None
        self._server_proc_conn: adbutils.AdbConnection | None = None  # adb shell running app_process
        self._closed = False

    # -- lifecycle ---------------------------------------------------------

    @property
    def serial(self) -> str:
        return self._serial

    def _baseline(self) -> int:
        """Current frame seq, sampled internally before a control send."""
        if self._video_channel is None:
            return 0
        return self._video_channel.seq()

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
            and self._control_sock is not None
        )

    @property
    def dead_reason(self) -> str | None:
        """Why the video channel stopped, or None if it is running."""
        if self._video_channel is None:
            return None
        return self._video_channel.error()

    async def wait_for_frame(self, after_seq: int, timeout: float) -> tuple[int, np.ndarray]:
        """Wait for a frame newer than ``after_seq``; return ``(seq, BGR frame)``.

        The single video bridge the sampler needs: the action methods hand
        back a baseline seq, and repeated ``wait_for_frame`` calls walk the
        window frame by frame (``seq`` advances only on successful decode, so
        a returned frame always exists). Polling reads the channel's cheap
        ``seq()``; the frame copy happens once, on a hit.
        """
        deadline = time.monotonic() + timeout
        while True:
            channel = self._video_channel
            if channel is None:
                # not started / already closed: a quiet stream, fall to timeout
                pass
            else:
                if channel.error() is not None:
                    raise ScrcpyError(
                        f"scrcpy connection for {self._serial!r} died while waiting for a frame: {channel.error()}"
                    )
                seq = channel.seq()
                if seq > after_seq:
                    got, frame = channel.snapshot()
                    assert got >= seq and frame is not None  # seq only advances on a decoded frame
                    return got, frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no frame newer than {after_seq} within {timeout}s on device {self._serial!r}")
            await anyio.sleep(min(0.005, remaining))

    async def run_task(self, task: ScrcpyTask, timeout: float) -> TaskResult:
        """Run one task on the Connection; return its outcome.

        First the task's ``run(ctx)`` control phase executes (off the event
        loop, via the shared control sender); then decoded frames are
        dispatched to ``on_frame`` until the task finishes, expires at its
        deadline, or fails — then its ``result()`` is returned. ``timeout``
        is the wall-clock ceiling (the task's own window may end sooner).
        Exactly one task runs at a time: concurrent callers serialize on the
        per-connection task lock.
        """
        async with self._task_lock:
            channel = self._video_channel
            if channel is None or not self.is_alive():
                raise ScrcpyError(f"scrcpy connection for {self._serial!r} is not running")
            deadline = time.monotonic() + timeout
            channel.submit_task(task, deadline)
            try:
                try:
                    # control phase off the event loop: it shares the
                    # blocking control socket with the facade's own sends
                    await to_thread.run_sync(task.run, self._task_context())
                except Exception as e:  # noqa: BLE001 - a failed control phase is a task failure, not a crash
                    task.fail(e)
                while True:
                    if channel.error() is not None:
                        raise ScrcpyError(
                            f"scrcpy connection for {self._serial!r} died while running a task: {channel.error()}"
                        )
                    if task.done():
                        return task.result()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        channel.cancel_task()
                        raise TimeoutError(f"scrcpy task did not finish within {timeout}s on device {self._serial!r}")
                    await anyio.sleep(min(0.005, remaining))
            finally:
                # never leave a stale task blocking the next submit
                channel.cancel_task()

    def _task_context(self) -> TaskContext:
        """Build the TaskContext for the task being run (caller holds ``_task_lock``)."""
        sender = self._control_sender
        if sender is None:
            raise ScrcpyError(f"scrcpy connection for {self._serial!r} has no control channel")
        channel = self._video_channel
        return TaskContext(
            control=sender,
            baseline_fn=lambda: channel.seq() if channel is not None else 0,
            video_size_fn=self._video_size,
        )

    def _video_size(self) -> tuple[int, int] | None:
        meta = self.video_meta
        if meta is None:
            return None
        return meta.width, meta.height

    async def start(self) -> None:
        """Provision the server, connect both channels and start decoding."""
        try:
            import av  # noqa: F401  (heavy import; only needed to decode)
        except ImportError as e:
            raise ScrcpyError("PyAV is required for the scrcpy video channel.") from e

        # --- provisioning: one-shot, bounded adb transport ops (to_thread) ---
        self._scid = random.getrandbits(32)
        await to_thread.run_sync(_ensure_server_jar, self._adb)
        await to_thread.run_sync(self._spawn_server)

        deadline = time.monotonic() + self._connect_timeout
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

        # --- stream: hand the video socket to the channel thread --------------
        # the video handshake inside the thread is terminal: the server has
        # already paired this video/control connection pair and consumed its
        # dummy bytes, so a failed or timed-out handshake leaves the wire
        # desynced — never retry it
        channel = _VideoChannel(self._serial)
        self._video_channel = channel
        channel.start(video_sock, deadline)
        try:
            with anyio.move_on_after(max(0.0, deadline - time.monotonic())) as scope:
                while not channel.is_ready():
                    error = channel.error()
                    if error is not None:
                        raise ScrcpyError(error)
                    await anyio.sleep(0.005)
                # control socket also sends a dummy byte under tunnel_forward + send_dummy_byte
                control_sock.setblocking(False)
                if await recv_exact(control_sock, 1) != b"\x00":
                    raise ScrcpyError(f"scrcpy control handshake failed on device {self._serial!r}")
            if scope.cancelled_caught:
                raise TimeoutError("scrcpy handshake timed out")
        except (ScrcpyError, TimeoutError) as e:
            channel.stop()
            control_sock.close()
            self._kill_server()
            self._video_channel = None
            raise ScrcpyError(f"scrcpy handshake failed on device {self._serial!r}: {e}") from e

        self._control_sock = control_sock
        # after the handshake the control socket becomes bounded-blocking:
        # all later sends go through the shared _ControlSender
        self._control_sender = _ControlSender(control_sock)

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
        # nonblocking from birth: the channel re-enables bounded blocking on
        # the video socket; recv_exact/sendall need the control one nonblocking
        video_sock.setblocking(False)
        control_sock.setblocking(False)
        return video_sock, control_sock

    def _spawn_server(self) -> None:
        options = [
            "log_level=warn",
            f"scid={self._scid}",
            f"max_size={self._max_size}",
            f"max_fps={self._max_fps}",
            f"video_bit_rate={self._video_bit_rate}",
            "video=true",
            f"audio={str(self._audio).lower()}",
            "control=true",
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

    # -- control -------------------------------------------------------------

    async def send_control(self, payload: bytes) -> None:
        """Send a pre-encoded control message; raises ScrcpyError if dead."""
        sender = self._control_sender
        if sender is None or self._closed:
            raise ScrcpyError(f"scrcpy connection for {self._serial!r} is not running")
        try:
            # the blocking control socket must not stall the event loop
            await to_thread.run_sync(sender.send, payload)
        except ScrcpyError as e:
            # a dead control channel invalidates the whole connection; tear
            # it down so the next get_scrcpy_connection() call rebuilds cleanly
            self.close()
            raise ScrcpyError(f"control socket send failed on device {self._serial!r}: {e}") from e

    async def tap(self, x: int, y: int, screen_width: int, screen_height: int) -> int:
        """Inject a tap (ACTION_DOWN then ACTION_UP with pointer id -1).

        Both messages are written in a single socket send: the server parses
        the control stream sequentially, so pipelining is wire-safe and saves
        one thread hop plus one lock acquisition per tap.

        Returns the frame baseline: the sequence number sampled immediately
        before the send, so callers observe frames newer than it as effects
        of this tap (the pre/post ordering is the method's contract, not the
        caller's responsibility).
        """
        baseline = self._baseline()
        down = encode_inject_touch(ACTION_DOWN, pointer_id=-1, x=x, y=y, screen_width=screen_width, screen_height=screen_height)
        up = encode_inject_touch(ACTION_UP, pointer_id=-1, x=x, y=y, screen_width=screen_width, screen_height=screen_height)
        await self.send_control(down + up)
        return baseline

    async def press_key(self, keycode: int, meta_state: int = 0) -> int:
        """Inject a key press (ACTION_DOWN then ACTION_UP), pipelined like tap.

        Returns the frame baseline sampled before the send (see :meth:`tap`).
        """
        baseline = self._baseline()
        down = encode_inject_keycode(ACTION_DOWN, keycode, meta_state=meta_state)
        up = encode_inject_keycode(ACTION_UP, keycode, meta_state=meta_state)
        await self.send_control(down + up)
        return baseline

    async def set_screen_power(self, on: bool) -> int:
        """Turn the device screen on or off via the control channel.

        Returns the frame baseline sampled before the send (see :meth:`tap`).
        """
        baseline = self._baseline()
        await self.send_control(encode_set_display_power(on))
        return baseline

    # -- teardown --------------------------------------------------------------

    def close(self) -> None:
        """Tear down the control socket, the channel thread and the on-device server."""
        self._closed = True
        self._control_sock = None
        self._control_sender = None
        if self._video_channel is not None:
            # flags + shutdown only; the channel thread closes its own fd
            self._video_channel.stop()
            self._video_channel = None
        self._kill_server()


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
    """Get or create the scrcpy connection for a serial; reconnects dead ones.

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
