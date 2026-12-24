"""scrcpy-server session management: dual-channel (video/control) per device.

Pushes a bundled scrcpy-server jar to the device, spawns it via `app_process`,
then talks to it over two adb-transported sockets:

- video socket: H.264 packets, decoded in a background thread into BGR frames
  tracked by a monotonic ``frame_seq``.
- control socket: binary control messages (tap, key, screen power, ...).

The binary encoders in this module are pure functions mirroring the wire
format of scrcpy-server v3.1 exactly (see ``tests/unit/test_scrcpy_packets.py``).
"""

from __future__ import annotations

import socket
import struct
import threading
import time
from dataclasses import dataclass
from importlib import resources
from typing import TYPE_CHECKING

import adbutils

from .. import version

if TYPE_CHECKING:
    import numpy as np  # runtime dep of the optional `vision` extra

__all__ = (
    "SCRCPY_SERVER_VERSION",
    "ScrcpyError",
    "ScrcpySession",
    "close_all_sessions",
    "close_scrcpy_session",
    "encode_back_or_screen_on",
    "encode_inject_keycode",
    "encode_inject_text",
    "encode_inject_touch",
    "encode_set_display_power",
    "get_scrcpy_session",
    "parse_frame_meta",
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

# abstract socket name on the device; no ``scid`` is passed, so the server
# listens on the plain ``scrcpy`` name (see DesktopConnection.getSocketName)
LOCAL_SOCKET_NAME = "scrcpy"

# remote path of the pushed server jar on the device
REMOTE_JAR_PATH = f"/data/local/tmp/u2mcp/{SERVER_ASSET_NAME}"


class ScrcpyError(RuntimeError):
    """Raised when a scrcpy-server session cannot be established or used."""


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


# --- session -------------------------------------------------------------------


@dataclass
class _VideoMeta:
    codec_id: int
    width: int
    height: int


class ScrcpySession:
    """Single-device scrcpy-server session with video decode and control send."""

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
        self._max_size = max_size
        self._max_fps = max_fps
        self._video_bit_rate = video_bit_rate
        self._connect_timeout = connect_timeout

        self._lock = threading.Lock()
        self._control_lock = threading.Lock()
        self._frame_seq = 0
        self._latest_bgr: np.ndarray | None = None  # ndarray (bgr24), or None
        self._video_meta: _VideoMeta | None = None
        self._video_sock: socket.socket | None = None
        self._control_sock: socket.socket | None = None
        self._server_proc_conn: adbutils.AdbConnection | None = None  # adb shell running app_process
        self._reader_thread: threading.Thread | None = None
        self._closed = False
        self._dead_reason: str | None = None  # why the reader loop stopped, if it did

    # -- lifecycle ---------------------------------------------------------

    @property
    def serial(self) -> str:
        return self._serial

    @property
    def frame_seq(self) -> int:
        """Monotonic sequence number of the latest decoded frame."""
        with self._lock:
            return self._frame_seq

    @property
    def video_meta(self) -> _VideoMeta | None:
        return self._video_meta

    def get_latest_bgr(self) -> np.ndarray | None:
        """Return a copy of the latest decoded BGR frame, or None before the first frame."""
        with self._lock:
            if self._latest_bgr is None:
                return None
            return self._latest_bgr.copy()

    def is_alive(self) -> bool:
        return (
            not self._closed
            and self._reader_thread is not None
            and self._reader_thread.is_alive()
            and self._control_sock is not None
        )

    @property
    def dead_reason(self) -> str | None:
        """Why the video reader loop stopped, or None if it is running."""
        return self._dead_reason

    def start(self) -> None:
        """Push the server jar, spawn it, connect both sockets and start decoding."""
        try:
            import av  # noqa: F401  (heavy import; only needed to decode)
        except ImportError as e:
            raise ScrcpyError("PyAV is required for the scrcpy video channel.") from e

        # as_file yields the real path for filesystem layouts and cleans up any temp extraction (zipped resources) on exit;
        # the push must therefore happen inside the context.
        package = version.__package__
        if package is None:
            raise RuntimeError("package is None")
        with resources.as_file(resources.files(package).joinpath("assets", SERVER_ASSET_NAME)) as jar:
            self._adb.sync.push(str(jar), REMOTE_JAR_PATH)
        self._spawn_server()

        deadline = time.monotonic() + self._connect_timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                network = adbutils.Network.LOCAL_ABSTRACT
                video_sock = self._adb.create_connection(network, LOCAL_SOCKET_NAME)
                control_sock = self._adb.create_connection(network, LOCAL_SOCKET_NAME)
                break
            except (adbutils.AdbError, OSError) as e:
                last_error = e
                if self._server_died():
                    raise ScrcpyError(f"scrcpy-server exited prematurely on device {self._serial!r}") from e
                time.sleep(0.2)
        else:
            raise ScrcpyError(f"timed out connecting to scrcpy-server on device {self._serial!r}: {last_error}")

        self._video_sock = video_sock
        self._control_sock = control_sock
        self._handshake(video_sock, control_sock)
        self._reader_thread = threading.Thread(target=self._read_video_loop, name=f"u2mcp-scrcpy-{self._serial}", daemon=True)
        self._reader_thread.start()

    def _spawn_server(self) -> None:
        options = [
            "log_level=warn",
            f"max_size={self._max_size}",
            f"max_fps={self._max_fps}",
            f"video_bit_rate={self._video_bit_rate}",
            "video=true",
            "audio=false",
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

    def _server_died(self) -> bool:
        conn = self._server_proc_conn
        if conn is None:
            return True
        try:
            # A zero-byte, non-blocking peek means the adb shell stream is gone.
            conn.conn.setblocking(False)
            try:
                data = conn.conn.recv(1)
            finally:
                conn.conn.setblocking(True)
            return data == b""
        except BlockingIOError:
            return False
        except OSError:
            return True

    def _handshake(self, video_sock: socket.socket, control_sock: socket.socket) -> None:
        """Consume dummy bytes and read device/codec metadata from the video socket."""
        dummy = video_sock.recv(1)
        if dummy != b"\x00":
            raise ScrcpyError(f"scrcpy handshake failed on device {self._serial!r}: bad dummy byte")
        device_name = video_sock.recv(DEVICE_NAME_LENGTH)
        if len(device_name) != DEVICE_NAME_LENGTH:
            raise ScrcpyError(f"scrcpy handshake failed on device {self._serial!r}: short device meta")
        codec_meta = self._recv_exact(video_sock, VIDEO_CODEC_META_SIZE)
        codec_id, width, height = struct.unpack(">iii", codec_meta)
        if codec_id < 0:
            # see Streamer.writeDisableStream: the device disabled the stream
            raise ScrcpyError(f"scrcpy-server disabled the video stream on device {self._serial!r} (error code {codec_id})")
        self._video_meta = _VideoMeta(codec_id=codec_id, width=width, height=height)
        # control socket also sends a dummy byte under tunnel_forward + send_dummy_byte
        if control_sock.recv(1) != b"\x00":
            raise ScrcpyError(f"scrcpy control handshake failed on device {self._serial!r}")

    def _recv_exact(self, sock: socket.socket, size: int) -> bytes:
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = sock.recv(remaining)
            if not chunk:
                raise ScrcpyError(f"video socket closed on device {self._serial!r}")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    # -- video reader --------------------------------------------------------

    def _read_video_loop(self) -> None:
        sock = self._video_sock
        if sock is None:
            return  # not started; nothing to read
        try:
            import av

            codec = av.CodecContext.create("h264", "r")
            while True:
                meta = self._recv_exact(sock, FRAME_META_SIZE)
                _, size, _, _ = parse_frame_meta(meta)
                payload = self._recv_exact(sock, size)
                for packet in codec.parse(payload):
                    for frame in codec.decode(packet):
                        bgr = frame.to_ndarray(format="bgr24")
                        with self._lock:
                            self._latest_bgr = bgr
                            self._frame_seq += 1
        except (OSError, ScrcpyError, MemoryError) as e:
            # socket closed or session torn down; session is dead now
            self._dead_reason = f"{type(e).__name__}: {e}"
        except Exception as e:  # noqa: BLE001 - decode failures must not crash the process; reason is recorded
            self._dead_reason = f"{type(e).__name__}: {e}"

    # -- control -------------------------------------------------------------

    def send_control(self, payload: bytes) -> None:
        """Send a pre-encoded control message; raises ScrcpyError if dead."""
        sock = self._control_sock
        if sock is None or self._closed:
            raise ScrcpyError(f"scrcpy session for {self._serial!r} is not running")
        try:
            with self._control_lock:
                sock.sendall(payload)
        except OSError as e:
            # a dead control channel invalidates the whole session; tear it
            # down so the next get_scrcpy_session() call rebuilds cleanly
            self.close()
            raise ScrcpyError(f"control socket send failed on device {self._serial!r}: {e}") from e

    def tap(self, x: int, y: int, screen_width: int, screen_height: int) -> None:
        """Inject a tap (ACTION_DOWN then ACTION_UP with pointer id -1)."""
        self.send_control(
            encode_inject_touch(ACTION_DOWN, pointer_id=-1, x=x, y=y, screen_width=screen_width, screen_height=screen_height)
        )
        self.send_control(
            encode_inject_touch(ACTION_UP, pointer_id=-1, x=x, y=y, screen_width=screen_width, screen_height=screen_height)
        )

    def press_key(self, keycode: int, meta_state: int = 0) -> None:
        """Inject a key press (ACTION_DOWN then ACTION_UP)."""
        self.send_control(encode_inject_keycode(ACTION_DOWN, keycode, meta_state=meta_state))
        self.send_control(encode_inject_keycode(ACTION_UP, keycode, meta_state=meta_state))

    def set_screen_power(self, on: bool) -> None:
        """Turn the device screen on or off via the control channel."""
        self.send_control(encode_set_display_power(on))

    # -- teardown --------------------------------------------------------------

    def close(self) -> None:
        """Tear down sockets and the on-device server process."""
        with self._lock:
            self._closed = True
        for sock in (self._video_sock, self._control_sock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self._video_sock = None
        self._control_sock = None
        if self._server_proc_conn is not None:
            try:
                self._server_proc_conn.close()  # closing the adb shell kills app_process
            except OSError:
                pass
            self._server_proc_conn = None


# --- per-serial registry ---------------------------------------------------------


@dataclass
class _SessionEntry:
    """Per-serial slot so concurrent device access never serializes globally."""

    lock: threading.Lock  # held across start(), which may take up to connect_timeout
    session: ScrcpySession | None = None


_entries: dict[str, _SessionEntry] = {}
_entries_lock = threading.Lock()  # guards the registry dict only


def get_scrcpy_session(
    serial: str,
    adb_device: adbutils.AdbDevice | None = None,
    max_size: int = 0,
    max_fps: int = 30,
    video_bit_rate: int = 8_000_000,
    connect_timeout: float = 15.0,
) -> ScrcpySession:
    """Get or create the scrcpy session for a serial; reconnects dead sessions."""
    with _entries_lock:
        entry = _entries.get(serial)
        if entry is None:
            entry = _SessionEntry(lock=threading.Lock())
            _entries[serial] = entry
    with entry.lock:
        if entry.session is not None and entry.session.is_alive():
            return entry.session
        if entry.session is not None:
            entry.session.close()
        if adb_device is None:
            adb_device = adbutils.adb.device(serial)
        entry.session = ScrcpySession(
            serial,
            adb_device,
            max_size=max_size,
            max_fps=max_fps,
            video_bit_rate=video_bit_rate,
            connect_timeout=connect_timeout,
        )
        entry.session.start()
        return entry.session


def close_scrcpy_session(serial: str) -> bool:
    """Close the session for a serial. Returns True if a session existed."""
    with _entries_lock:
        entry = _entries.pop(serial, None)
    if entry is None:
        return False
    with entry.lock:
        if entry.session is not None:
            entry.session.close()
        entry.session = None
    return True


def close_all_sessions() -> None:
    """Close every active session (used on server shutdown)."""
    with _entries_lock:
        entries = list(_entries.values())
        _entries.clear()
    for entry in entries:
        with entry.lock:
            if entry.session is not None:
                entry.session.close()
            entry.session = None
