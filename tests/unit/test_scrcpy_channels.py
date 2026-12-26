"""The scrcpy connection runtime model (ADR-0001): channels, dispatch, facade.

Every piece is synchronously testable without a device: channel threads are
driven through a socketpair, the facade through fake channels. The wire
itself is only proven by the ``device``-marked integration tests.
"""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
import time
from types import SimpleNamespace
from typing import Any, cast

import numpy as np
import pytest

from u2mcp.core.scrcpy_connection import (
    ACTION_DOWN,
    ACTION_UP,
    REPLAY_BUFFER_FRAMES,
    ScrcpyConnection,
    ScrcpyError,
    _Dispatcher,
    _VideoChannel,
    encode_get_clipboard,
    encode_inject_keycode,
    encode_inject_touch,
    encode_set_clipboard,
    encode_set_display_power,
    parse_device_messages,
)
from u2mcp.core.scrcpy_tasks import (
    DEVICE_MESSAGE_ACK_CLIPBOARD,
    DEVICE_MESSAGE_CLIPBOARD,
    DeviceMessage,
    ReadClipboardTask,
    ScrcpyTask,
    TaskContext,
    TaskResult,
)

pytestmark = pytest.mark.unit


class Rec(ScrcpyTask):
    """A task that records what the connection dispatches to it."""

    def __init__(self, window: float = 0.0, after_seq: int | None = None) -> None:
        super().__init__(window=window, after_seq=after_seq)
        self.seqs: list[int] = []
        self.texts: list[str] = []
        self.polls = 0

    def on_frame(self, seq: int, frame: np.ndarray) -> None:
        self.seqs.append(seq)

    def on_message(self, message: Any) -> None:
        self.texts.append(message.text)

    def on_poll(self, now: float) -> None:
        self.polls += 1


def wait_for(cond: Any, timeout: float = 2.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return cond()


def pair() -> tuple[socket.socket, socket.socket]:
    recv_sock, feed_sock = socket.socketpair()
    recv_sock.setblocking(True)
    return recv_sock, feed_sock


def feed(sock: socket.socket, chunks: list[bytes]) -> None:
    threading.Thread(target=lambda: [sock.sendall(c) for c in chunks], daemon=True).start()


HANDSHAKE_OK = b"\x00" + b"\x00" * 64 + struct.pack(">iii", 0x6879_6432, 1080, 2400)
FRAME = struct.pack(">qI", 1, 8) + b"\x00" * 8  # one 8-byte payload, decoded into a 2x2 frame by the patch

FRAME_IMG = np.zeros((2, 2, 3), dtype=np.uint8)  # what the patched decoder returns per FRAME


@pytest.fixture
def video_channel(mocker: Any) -> Any:
    """A _VideoChannel whose decoder returns a 2x2 frame per payload; caller feeds a socketpair."""
    made: list[Any] = []

    def start(sock: socket.socket, handshake_timeout: float = 5.0) -> Any:
        channel = _VideoChannel("serial", _Dispatcher(), handshake_deadline=time.monotonic() + handshake_timeout)
        mocker.patch.object(channel, "_decode_payload", side_effect=lambda codec, payload: np.zeros((2, 2, 3), dtype=np.uint8))
        channel.start(sock)
        made.append(channel)
        return channel

    yield start
    for channel in made:
        channel.stop()


# --- wire encoders and parsers --------------------------------------------------------


class TestClipboardMessages:
    def test_get_clipboard_is_type_and_copy_key(self):
        assert encode_get_clipboard() == b"\x08\x00"
        assert encode_get_clipboard(copy_key=2) == b"\x08\x02"

    def test_set_clipboard_is_sequence_paste_length_utf8(self):
        buf = encode_set_clipboard("hi", paste=True, sequence=7)
        assert buf == b"\x09" + struct.pack(">q", 7) + b"\x01" + struct.pack(">I", 2) + b"hi"
        data = "中文".encode()
        buf = encode_set_clipboard("中文")
        assert buf[10:14] == struct.pack(">I", len(data)) and buf[14:] == data  # byte length, not char length


class TestDeviceMessages:
    def test_clipboard_is_type_i32_length_utf8(self):
        text = "中文 clipboard"
        raw = text.encode("utf-8")
        messages, rest = parse_device_messages(b"\x00" + struct.pack(">i", len(raw)) + raw)
        assert rest == b""
        assert len(messages) == 1 and messages[0].is_clipboard and messages[0].text == text

    def test_ack_clipboard_is_type_i64_sequence(self):
        messages, rest = parse_device_messages(b"\x01" + struct.pack(">q", 123456789))
        assert rest == b""
        assert messages[0].type == DEVICE_MESSAGE_ACK_CLIPBOARD and messages[0].sequence == 123456789

    def test_partial_reads_are_kept_until_complete(self):
        first = b"\x00" + struct.pack(">i", 2) + b"ab"
        second = b"\x01" + struct.pack(">q", 5)
        messages, rest = parse_device_messages(first[:4])
        assert messages == [] and rest == first[:4]
        messages, rest = parse_device_messages(first + second[:3])
        assert [m.text for m in messages] == ["ab"] and rest == second[:3]
        messages, rest = parse_device_messages(rest + second[3:])
        assert messages[0].sequence == 5 and rest == b""

    def test_unknown_type_and_negative_length_are_rejected(self):
        with pytest.raises(ScrcpyError, match="unknown device message type: 9"):
            parse_device_messages(b"\x09\x00")
        with pytest.raises(ScrcpyError, match="negative length"):
            parse_device_messages(b"\x00" + struct.pack(">i", -1))


# --- dispatcher -----------------------------------------------------------------------


class TestDispatcher:
    def test_dispatch_reaches_the_attached_task_only_while_not_done(self):
        dispatcher = _Dispatcher()
        task = Rec()
        dispatcher.dispatch_frame(1, FRAME_IMG)
        assert task.seqs == []  # nothing attached: dropped
        dispatcher.attach(task)
        dispatcher.dispatch_frame(2, FRAME_IMG)
        dispatcher.dispatch_message(DeviceMessage(type=DEVICE_MESSAGE_CLIPBOARD, text="t"))
        assert task.seqs == [2] and task.texts == ["t"]
        task.complete()
        dispatcher.dispatch_frame(3, FRAME_IMG)
        assert task.seqs == [2]
        dispatcher.clear()
        dispatcher.attach(Rec())

    def test_second_attach_is_rejected_and_a_failing_hook_fails_the_task(self):
        class Boom(ScrcpyTask):
            def on_frame(self, seq: int, frame: np.ndarray) -> None:
                raise RuntimeError("hook bug")

        dispatcher = _Dispatcher()
        task = Boom()
        dispatcher.attach(task)
        with pytest.raises(ScrcpyError, match="already active"):
            dispatcher.attach(Boom())
        dispatcher.dispatch_frame(1, FRAME_IMG)
        assert task.result().status == "failed" and "hook bug" in task.result().detail


# --- video channel --------------------------------------------------------------------


class TestVideoChannel:
    def test_handshake_success_publishes_meta(self, video_channel: Any) -> None:
        recv_sock, feed_sock = pair()
        try:
            channel = video_channel(recv_sock)
            feed(feed_sock, [HANDSHAKE_OK])
            assert wait_for(channel.is_ready)
            meta = channel.snapshot_meta()
            assert meta is not None
            assert (meta.codec_id, meta.width, meta.height) == (0x6879_6432, 1080, 2400)
            assert channel.error() is None
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_negative_codec_id_records_disabled_stream_error(self, video_channel: Any) -> None:
        recv_sock, feed_sock = pair()
        try:
            channel = video_channel(recv_sock)
            feed(feed_sock, [b"\x00" + b"\x00" * 64 + struct.pack(">iii", -1, 0, 0)])
            assert wait_for(lambda: channel.error() is not None)
            error = channel.error()
            assert error is not None and "disabled the video stream" in error
            assert not channel.is_running()
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_deadline_applies_to_the_handshake_only(self, video_channel: Any) -> None:
        recv_sock, feed_sock = pair()
        try:
            # a 0.3 s handshake deadline must not kill the receive loop afterwards
            channel = video_channel(recv_sock, handshake_timeout=0.3)
            feed(feed_sock, [HANDSHAKE_OK])
            assert wait_for(channel.is_ready)
            time.sleep(0.6)  # the deadline has passed; a quiet stream is not an error
            assert channel.is_running() and channel.error() is None
            feed(feed_sock, [FRAME])
            assert wait_for(lambda: channel.seq() == 1)
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_handshake_timeout_is_an_error(self, video_channel: Any) -> None:
        recv_sock, feed_sock = pair()
        try:
            channel = video_channel(recv_sock, handshake_timeout=0.2)
            feed(feed_sock, [HANDSHAKE_OK[:10]])  # the server stalls mid-handshake
            assert wait_for(lambda: channel.error() is not None)
            error = channel.error()
            assert error is not None and "handshake timed out" in error
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_bad_dummy_byte_and_eof_record_errors(self, video_channel: Any) -> None:
        recv_sock, feed_sock = pair()
        try:
            channel = video_channel(recv_sock)
            feed(feed_sock, [b"\xff"])
            assert wait_for(lambda: channel.error() is not None)
            error = channel.error()
            assert error is not None and "bad dummy byte" in error
        finally:
            recv_sock.close()
            feed_sock.close()
        recv_sock, feed_sock = pair()
        try:
            channel = video_channel(recv_sock)
            feed_sock.close()  # peer gone mid-handshake
            assert wait_for(lambda: channel.error() is not None)
            error = channel.error()
            assert error is not None and "closed by peer" in error
        finally:
            recv_sock.close()

    def test_frames_are_published_and_dispatched_to_the_attached_task(self, video_channel: Any) -> None:
        recv_sock, feed_sock = pair()
        try:
            channel = video_channel(recv_sock)
            feed(feed_sock, [HANDSHAKE_OK])
            assert wait_for(channel.is_ready)
            task = Rec()
            channel.attach(task)
            feed(feed_sock, [FRAME * 2])
            assert wait_for(lambda: channel.seq() >= 2)
            seq, frame = channel.snapshot()
            assert seq == 2 and frame is not None and frame.shape == (2, 2, 3)
            assert wait_for(lambda: task.seqs == [1, 2])
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_attach_replays_frames_since_after_seq_and_reports_truncation(self, video_channel: Any) -> None:
        recv_sock, feed_sock = pair()
        try:
            channel = video_channel(recv_sock)
            feed(feed_sock, [HANDSHAKE_OK])
            assert wait_for(channel.is_ready)
            total = REPLAY_BUFFER_FRAMES + 3
            feed(feed_sock, [FRAME * total])
            assert wait_for(lambda: channel.seq() == total)
            # frames 2 and 3 were evicted before 4 (the oldest kept); 4..total are replayed
            task = Rec(after_seq=1)
            channel.attach(task)
            assert task.seqs == list(range(4, total + 1))
            assert task.replay_truncated
            channel._dispatcher.clear()
            # nothing was evicted after this baseline: replayed in full, not truncated
            fresh = Rec(after_seq=total - 1)
            channel.attach(fresh)
            assert fresh.seqs == [total - 1, total] and not fresh.replay_truncated
            channel._dispatcher.clear()
            # the baseline frame itself is the one evicted: still a missing frame, so still truncated
            edge = Rec(after_seq=3)
            channel.attach(edge)
            assert edge.seqs == list(range(4, total + 1)) and edge.replay_truncated
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_a_frame_decoded_during_a_replay_is_dispatched_after_it_in_order(self, video_channel: Any) -> None:
        recv_sock, feed_sock = pair()
        try:
            channel = video_channel(recv_sock)
            feed(feed_sock, [HANDSHAKE_OK])
            assert wait_for(channel.is_ready)
            feed(feed_sock, [FRAME * 2])
            assert wait_for(lambda: channel.seq() == 2)

            class Slow(Rec):
                """Stalls inside the first replayed frame, as a slow hook would."""

                def __init__(self) -> None:
                    super().__init__(after_seq=1)
                    self.release = threading.Event()

                def on_frame(self, seq: int, frame: np.ndarray) -> None:
                    super().on_frame(seq, frame)
                    if seq == 1:
                        assert self.release.wait(2.0)

            task = Slow()
            attacher = threading.Thread(target=channel.attach, args=(task,))
            attacher.start()
            assert wait_for(lambda: task.seqs == [1])  # the replay is parked on frame 1
            feed(feed_sock, [FRAME])  # a live frame arrives meanwhile
            assert wait_for(lambda: channel.seq() == 3)
            time.sleep(0.05)
            assert task.seqs == [1]  # it did not jump the queue
            task.release.set()
            attacher.join(2.0)
            assert task.seqs == [1, 2, 3]
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_size_reads_the_latest_frame_dimensions_without_copying_it(self, video_channel: Any) -> None:
        recv_sock, feed_sock = pair()
        try:
            channel = video_channel(recv_sock)
            feed(feed_sock, [HANDSHAKE_OK])
            assert wait_for(channel.is_ready)
            assert channel.size() is None

            # only the shape is read: an array stand-in that has no copy at all
            with channel._lock:
                channel._latest_bgr = cast(np.ndarray, SimpleNamespace(shape=(7, 11, 3)))
            assert channel.size() == (11, 7)
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_attach_without_after_seq_replays_nothing(self, video_channel: Any) -> None:
        recv_sock, feed_sock = pair()
        try:
            channel = video_channel(recv_sock)
            feed(feed_sock, [HANDSHAKE_OK, FRAME])
            assert wait_for(lambda: channel.seq() == 1)
            task = Rec()
            channel.attach(task)
            time.sleep(0.05)
            assert task.seqs == [] and not task.replay_truncated
            with pytest.raises(ScrcpyError, match="already active"):
                channel.attach(Rec())
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_stop_unblocks_a_blocked_recv_without_recording_error(self, video_channel: Any) -> None:
        recv_sock, feed_sock = pair()
        try:
            channel = video_channel(recv_sock)
            feed(feed_sock, [HANDSHAKE_OK])
            assert wait_for(channel.is_ready)  # thread now blocked in recv on frame meta
            channel.stop()
            assert wait_for(lambda: not channel.is_running())
            assert channel.error() is None  # intentional stop is not an error
            with pytest.raises(ScrcpyError, match="not running"):
                channel.attach(Rec())
        finally:
            recv_sock.close()
            feed_sock.close()


# --- control channel ------------------------------------------------------------------


class TestControlChannel:
    def test_messages_split_across_reads_and_coalesced_are_dispatched(self) -> None:
        from u2mcp.core.scrcpy_connection import _ControlChannel

        recv_sock, feed_sock = pair()
        dispatcher = _Dispatcher()
        channel = _ControlChannel("serial", dispatcher, recv_sock)
        task = Rec(window=5.0)
        dispatcher.attach(task)
        channel.start()
        try:
            body = b"\x00" + struct.pack(">i", 5) + b"hello" + b"\x00" + struct.pack(">i", 2) + b"hi"
            # one message split over two sends, then another one following in the same read
            feed(feed_sock, [body[:3], body[3:]])
            assert wait_for(lambda: task.texts == ["hello", "hi"])
            assert channel.error() is None
        finally:
            channel.stop()
            recv_sock.close()
            feed_sock.close()

    def test_a_message_with_no_active_task_is_dropped(self) -> None:
        from u2mcp.core.scrcpy_connection import _ControlChannel

        recv_sock, feed_sock = pair()
        channel = _ControlChannel("serial", _Dispatcher(), recv_sock)
        channel.start()
        try:
            feed(feed_sock, [b"\x01" + struct.pack(">q", 1)])
            time.sleep(0.2)
            assert channel.is_running() and channel.error() is None
        finally:
            channel.stop()
            recv_sock.close()
            feed_sock.close()

    def test_send_reaches_the_peer(self) -> None:
        from u2mcp.core.scrcpy_connection import _ControlChannel

        recv_sock, feed_sock = pair()
        feed_sock.settimeout(2)
        channel = _ControlChannel("serial", _Dispatcher(), recv_sock)
        channel.start()
        try:
            channel.send(b"\x0a\x01")
            assert feed_sock.recv(2) == b"\x0a\x01"
        finally:
            channel.stop()
            recv_sock.close()
            feed_sock.close()

    def test_peer_eof_records_an_error_and_stop_does_not(self) -> None:
        from u2mcp.core.scrcpy_connection import _ControlChannel

        recv_sock, feed_sock = pair()
        channel = _ControlChannel("serial", _Dispatcher(), recv_sock)
        channel.start()
        feed_sock.close()
        assert wait_for(lambda: channel.error() is not None)
        error = channel.error()
        assert error is not None and "closed by peer" in error
        recv_sock.close()

        recv_sock, feed_sock = pair()
        channel = _ControlChannel("serial", _Dispatcher(), recv_sock)
        channel.start()
        channel.stop()
        assert wait_for(lambda: not channel.is_running()) and channel.error() is None
        with pytest.raises(ScrcpyError, match="not running"):
            channel.send(b"\x00")
        recv_sock.close()
        feed_sock.close()


# --- provisioning ---------------------------------------------------------------------


class TestProvisioning:
    def test_socket_name_format_is_scrcpy_8hex(self) -> None:
        from u2mcp.core.scrcpy_connection import socket_name

        assert socket_name(0) == "scrcpy_00000000"
        assert socket_name(0x1234ABCD) == "scrcpy_1234abcd"

    def test_start_draws_a_scid_the_server_can_parse(self, mocker: Any) -> None:
        """scid is Integer.parseInt(value, 16): hex on the wire and below 2^31."""
        import u2mcp.core.scrcpy_connection as mod

        seen: list[int] = []
        mocker.patch.object(mod.random, "getrandbits", side_effect=lambda bits: seen.append(bits) or 0x7FFF_FFFF)
        mocker.patch.object(mod, "_ensure_server_jar")
        adb = mocker.MagicMock()
        adb.create_connection.side_effect = [mocker.MagicMock(), mocker.MagicMock()]
        mocker.patch.object(mod._VideoChannel, "start")
        mocker.patch.object(mod._ControlChannel, "start")
        mocker.patch.object(mod._VideoChannel, "is_ready", new=lambda self: True)
        connection = mod.ScrcpyConnection("serial", adb)
        try:
            asyncio.run(connection.start())
            assert seen == [31]
            cmd = adb.open_shell.call_args[0][0]
            assert "scid=7fffffff" in cmd
            assert "audio=false" in cmd and "clipboard_autosync=false" in cmd
        finally:
            connection.close()

    def test_a_failed_start_never_leaves_the_server_running(self, mocker: Any) -> None:
        import adbutils

        import u2mcp.core.scrcpy_connection as mod

        mocker.patch.object(mod, "_ensure_server_jar")
        adb = mocker.MagicMock()
        adb.create_connection.side_effect = adbutils.AdbError("refused")
        server_shell = mocker.MagicMock()
        adb.open_shell.return_value = server_shell
        mocker.patch.object(mod.ScrcpyConnection, "_server_died", new=mocker.AsyncMock(return_value=True))
        connection = mod.ScrcpyConnection("serial", adb)
        with pytest.raises(ScrcpyError, match="exited prematurely"):
            asyncio.run(connection.start())
        server_shell.close.assert_called_once()  # the adb shell running app_process
        assert connection._server_proc_conn is None and connection._closed

    def test_a_control_channel_that_dies_during_the_handshake_fails_the_start(self, mocker: Any) -> None:
        import u2mcp.core.scrcpy_connection as mod

        mocker.patch.object(mod, "_ensure_server_jar")
        adb = mocker.MagicMock()
        adb.create_connection.side_effect = [mocker.MagicMock(), mocker.MagicMock()]
        mocker.patch.object(mod._VideoChannel, "start")
        mocker.patch.object(mod._VideoChannel, "is_ready", new=lambda self: False)
        mocker.patch.object(mod._ControlChannel, "start")
        mocker.patch.object(mod._ControlChannel, "is_running", new=lambda self: False)
        connection = mod.ScrcpyConnection("serial", adb)
        with pytest.raises(ScrcpyError, match="control channel stopped during the handshake"):
            asyncio.run(connection.start())
        assert not connection.is_alive()  # not handed out as a live connection

    def test_channels_use_the_unique_scid_name(self, mocker: Any) -> None:
        import adbutils

        import u2mcp.core.scrcpy_connection as mod

        adb = mocker.MagicMock()
        adb.create_connection.return_value = mocker.MagicMock()
        connection = mod.ScrcpyConnection("serial", adb)
        connection._scid = 0x1234ABCD
        video, control = connection._open_channels()
        name = mod.socket_name(connection._scid)
        assert adb.create_connection.call_args_list == [
            mocker.call(adbutils.Network.LOCAL_ABSTRACT, name),
            mocker.call(adbutils.Network.LOCAL_ABSTRACT, name),
        ]
        video.close()
        control.close()

    def test_jar_is_pushed_on_every_start(self, mocker: Any) -> None:
        """The server deletes its own jar on exit (cleanup=true), so existence is never trusted."""
        import adbutils

        import u2mcp.core.scrcpy_connection as mod

        adb = mocker.MagicMock(spec=adbutils.AdbDevice)
        adb.sync.exists.return_value = True
        mocker.patch.object(mod.resources, "as_file")
        mocker.patch.object(mod.resources, "files")
        mocker.patch.object(mod.version, "__package__", "u2mcp")
        mod._ensure_server_jar(adb)
        adb.sync.push.assert_called_once()
        adb.sync.exists.assert_not_called()


# --- the facade: run_task ---------------------------------------------------------------


class FakeControl:
    """Stands in for the control channel: records what the task sends."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.running = True
        self.fail = False

    def send(self, payload: bytes) -> None:
        if self.fail:
            raise ScrcpyError("control socket send failed: boom")
        self.sent.append(payload)

    def is_running(self) -> bool:
        return self.running

    def error(self) -> str | None:
        return None if self.running else "dead"

    def stop(self) -> None:
        self.running = False


class ReplyInsideSendControl(FakeControl):
    """The device answers before send() returns: the reply is dispatched at once."""

    def __init__(self) -> None:
        super().__init__()
        self.connection: ScrcpyConnection | None = None

    def send(self, payload: bytes) -> None:
        super().send(payload)
        assert self.connection is not None
        self.connection._dispatcher.dispatch_message(DeviceMessage(DEVICE_MESSAGE_CLIPBOARD, text="early reply"))


class FakeVideo(FakeControl):
    """Stands in for the video channel on top of the control one."""

    def __init__(self, size: tuple[int, int] = (1080, 2400)) -> None:
        super().__init__()
        self.frame: np.ndarray | None = np.zeros((size[1], size[0], 3), dtype=np.uint8)
        self.seq_no = 5
        self.attached: list[ScrcpyTask] = []
        self.dispatcher: _Dispatcher | None = None  # set by make_connection, as the real channel owns one

    def size(self) -> tuple[int, int] | None:
        return None if self.frame is None else (self.frame.shape[1], self.frame.shape[0])

    def attach(self, task: ScrcpyTask) -> None:
        self.attached.append(task)
        if self.dispatcher is not None:
            self.dispatcher.attach(task)

    def seq(self) -> int:
        return self.seq_no

    def snapshot(self) -> tuple[int, np.ndarray | None]:
        return self.seq_no, None if self.frame is None else self.frame.copy()

    def snapshot_meta(self) -> Any:
        return None


class FakePort:
    """A TaskContext for task-level tests: records the calls, replies with fixed stream state."""

    def __init__(self, latest: tuple[int, np.ndarray] | None = None) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self._latest = latest

    def __getattr__(self, name: str) -> Any:
        def record(*args: Any, **kwargs: Any) -> None:
            self.calls.append((name, *args))

        return record

    def baseline(self) -> int:
        return 7

    def video_size(self) -> tuple[int, int]:
        return (1080, 2400)

    def latest_frame(self) -> tuple[int, np.ndarray] | None:
        return self._latest


def make_connection(mocker: Any, video: FakeVideo | None = None, control: FakeControl | None = None) -> ScrcpyConnection:
    """A live connection whose channels are fakes (no sockets, no threads)."""
    connection = ScrcpyConnection("serial", mocker.MagicMock())
    fake_video = video if video is not None else FakeVideo()
    fake_video.dispatcher = connection._dispatcher
    connection._video_channel = cast(Any, fake_video)
    connection._control = cast(Any, control if control is not None else FakeControl())
    return connection


def kill_soon(control: FakeControl, delay: float) -> None:
    threading.Timer(delay, setattr, args=(control, "running", False)).start()


class TestRunTask:
    async def test_a_control_only_task_finishes_in_its_action_phase(self, mocker: Any) -> None:
        control = FakeControl()
        connection = make_connection(mocker, control=control)
        video = cast(Any, connection._video_channel)

        class Tap(ScrcpyTask):
            def run(self, ctx: TaskContext) -> None:
                ctx.tap(540, 1200)
                self.complete("done")

        result = await connection.run_task(Tap())
        assert (result.status, result.outcome) == ("completed", "done")
        tap = encode_inject_touch(ACTION_DOWN, -1, 540, 1200, 1080, 2400) + encode_inject_touch(
            ACTION_UP, -1, 540, 1200, 1080, 2400
        )
        assert control.sent == [tap]
        assert video.attached == []  # done after run: never attached to the channels

    async def test_a_failing_action_phase_is_a_failed_result(self, mocker: Any) -> None:
        connection = make_connection(mocker)

        class Boom(ScrcpyTask):
            def run(self, ctx: TaskContext) -> None:
                raise ValueError("bad coordinates")

        result = await connection.run_task(Boom())
        assert result.status == "failed" and "bad coordinates" in result.detail

    async def test_a_connection_lost_in_the_action_phase_raises_instead_of_reporting(self, mocker: Any) -> None:
        control = FakeControl()
        control.fail = True
        connection = make_connection(mocker, control=control)

        class Tap(ScrcpyTask):
            def run(self, ctx: TaskContext) -> None:
                ctx.tap(1, 2)

        # the tap was sent and the connection died: its result is unknown, so no result is reported
        with pytest.raises(ScrcpyError, match="unknown result"):
            await connection.run_task(Tap())
        assert connection._closed  # invalidated: the next get_scrcpy_connection() rebuilds

    async def test_a_request_reply_task_is_attached_before_it_sends(self, mocker: Any) -> None:
        control = ReplyInsideSendControl()
        connection = make_connection(mocker, control=control)
        control.connection = connection

        # the device answers inside send(): the reply must reach the task that asked for it
        result = await connection.run_task(ReadClipboardTask(window=0.2))
        assert result == TaskResult("completed", "done", text="early reply")

    async def test_the_window_ends_on_the_clock_even_when_no_frame_arrives(self, mocker: Any) -> None:
        connection = make_connection(mocker)
        task = Rec(window=0.3)
        started = time.monotonic()
        result = await connection.run_task(task)
        assert time.monotonic() - started >= 0.28
        assert result.status == "completed" and result.outcome is None
        assert task.polls > 5  # the facade drove the clock
        assert connection._dispatcher._task is None  # nothing left attached

    async def test_on_poll_can_complete_the_task_early(self, mocker: Any) -> None:
        class Settled(ScrcpyTask):
            def __init__(self) -> None:
                super().__init__(window=5.0)
                self.ticked = 0

            def on_poll(self, now: float) -> None:
                self.ticked += 1
                if self.ticked == 3:
                    self.complete("settled")

        started = time.monotonic()
        result = await make_connection(mocker).run_task(Settled())
        assert time.monotonic() - started < 1.0
        assert (result.status, result.outcome) == ("completed", "settled")

    async def test_replay_is_dispatched_when_the_task_is_attached(self, mocker: Any) -> None:
        connection = make_connection(mocker)

        class Replay(ScrcpyTask):
            def __init__(self) -> None:
                super().__init__(window=0.1, after_seq=7)
                self.seqs = []

            def on_frame(self, seq: int, frame: np.ndarray) -> None:
                self.seqs.append(seq)

            def on_window_end(self) -> None:
                self.complete("changed" if self.seqs else "no_change")

        task = Replay()
        # the fake video channel plays the frames a real channel would replay after seq 7
        mocker.patch.object(
            connection._video_channel, "attach", side_effect=lambda t: (t.on_frame(8, None), t.on_frame(9, None))
        )
        result = await connection.run_task(task)
        assert result.outcome == "changed" and task.seqs == [8, 9]

    async def test_a_hard_cap_cancels_the_task(self, mocker: Any) -> None:
        result = await make_connection(mocker).run_task(Rec(window=5.0), timeout=0.2)
        assert result.status == "cancelled" and result.detail == "hard timeout"

    async def test_the_connection_dying_mid_window_raises_and_says_the_result_is_unknown(self, mocker: Any) -> None:
        control = FakeControl()
        connection = make_connection(mocker, control=control)
        kill_soon(control, 0.1)
        with pytest.raises(ScrcpyError, match="unknown result"):
            await connection.run_task(Rec(window=5.0), timeout=3.0)

    async def test_a_dead_control_channel_invalidates_the_connection(self, mocker: Any) -> None:
        # the failed send and the resulting error are covered above; a task that does not send
        # still finds the connection closed on its next call
        control = FakeControl()
        control.fail = True
        connection = make_connection(mocker, control=control)

        class Tap(ScrcpyTask):
            def run(self, ctx: TaskContext) -> None:
                ctx.tap(1, 2)

        with pytest.raises(ScrcpyError, match="unknown result"):
            await connection.run_task(Tap())
        assert connection._closed
        with pytest.raises(ScrcpyError, match="not running"):
            await connection.run_task(Rec())

    async def test_tasks_on_one_connection_are_serialized(self, mocker: Any) -> None:
        connection = make_connection(mocker)
        order: list[str] = []

        class Slow(ScrcpyTask):
            def __init__(self, name: str) -> None:
                super().__init__(window=0.2)
                self.name = name

            def run(self, ctx: TaskContext) -> None:
                order.append(f"start {self.name}")

        _, _ = await asyncio.gather(connection.run_task(Slow("a")), connection.run_task(Slow("b")))
        assert order == ["start a", "start b"]  # the second waited for the first's window

    async def test_finalize_runs_off_the_loop_and_its_fields_are_merged(self, mocker: Any) -> None:
        class Final(ScrcpyTask):
            def run(self, ctx: TaskContext) -> None:
                self.complete("done", detail="kept")

            def finalize(self) -> dict[str, Any]:
                return {"detail": self.result().detail + " + finalized", "text": "payload"}

        result = await make_connection(mocker).run_task(Final())
        assert result.detail == "kept + finalized" and result.text == "payload"

    async def test_a_failing_finalize_keeps_the_result(self, mocker: Any) -> None:
        class Final(ScrcpyTask):
            def run(self, ctx: TaskContext) -> None:
                self.complete("done")

            def finalize(self) -> dict[str, Any]:
                raise OSError("disk full")

        result = await make_connection(mocker).run_task(Final())
        assert result.status == "completed" and "finalize failed: OSError: disk full" in result.detail

    async def test_a_failed_finalize_and_a_truncated_replay_are_both_reported(self, mocker: Any) -> None:
        class Final(ScrcpyTask):
            def __init__(self) -> None:
                super().__init__(after_seq=1)
                self._note_replay_truncated()

            def finalize(self) -> dict[str, Any]:
                raise OSError("disk full")

        result = await make_connection(mocker).run_task(Final())
        assert result.detail == "finalize failed: OSError: disk full replay_truncated"

    async def test_a_connection_that_is_not_alive_refuses_the_task(self, mocker: Any) -> None:
        connection = make_connection(mocker)
        connection.close()
        with pytest.raises(ScrcpyError, match="not running"):
            await connection.run_task(Rec())
        connection.close()  # idempotent


class TestJobPort:
    def test_actions_encode_their_messages_with_the_current_video_size(self, mocker: Any) -> None:
        from u2mcp.core.scrcpy_connection import _JobPort

        control = FakeControl()
        connection = make_connection(mocker, video=FakeVideo(size=(1600, 900)), control=control)
        port = _JobPort(connection)
        port.press_key(26)
        port.set_screen_power(True)
        port.get_clipboard()
        port.set_clipboard("abc", paste=True)
        assert control.sent == [
            encode_inject_keycode(ACTION_DOWN, 26) + encode_inject_keycode(ACTION_UP, 26),
            encode_set_display_power(True),
            encode_get_clipboard(),
            encode_set_clipboard("abc", paste=True),
        ]
        assert port.baseline() == 5
        assert port.video_size() == (1600, 900)
        tap = encode_inject_touch(ACTION_DOWN, -1, 1, 2, 1600, 900) + encode_inject_touch(ACTION_UP, -1, 1, 2, 1600, 900)
        port.tap(1, 2)
        assert control.sent[-1] == tap

    def test_latest_frame_is_none_before_the_first_frame(self, mocker: Any) -> None:
        from u2mcp.core.scrcpy_connection import _JobPort

        video = FakeVideo()
        video.frame = None
        video.seq_no = 0
        assert _JobPort(make_connection(mocker, video=video)).latest_frame() is None

    def test_baseline_refuses_a_connection_without_a_video_channel(self, mocker: Any) -> None:
        from u2mcp.core.scrcpy_connection import _JobPort

        connection = make_connection(mocker)
        connection._video_channel = None
        with pytest.raises(ScrcpyError, match="no video channel"):
            _JobPort(connection).baseline()

    def test_a_failed_send_invalidates_the_connection(self, mocker: Any) -> None:
        from u2mcp.core.scrcpy_connection import _JobPort

        control = FakeControl()
        control.fail = True
        connection = make_connection(mocker, control=control)
        with pytest.raises(ScrcpyError, match="control socket send failed"):
            _JobPort(connection).send(b"\x00")
        assert connection._closed


class TestLifecycleFirstWins:
    def test_only_the_first_completion_counts(self) -> None:
        task = Rec()
        task.complete("done", detail="first")
        task.cancel("second")
        task.fail(RuntimeError("third"))
        assert task.result() == TaskResult("completed", "done", "first")

    def test_result_before_completion_is_an_error(self) -> None:
        with pytest.raises(Exception, match="before the task finished"):
            Rec().result()

    def test_completion_from_many_threads_keeps_exactly_one_winner(self) -> None:
        task = Rec()
        barrier = threading.Barrier(8)

        def race(n: int) -> None:
            barrier.wait()
            task.complete("done", detail=str(n))

        threads = [threading.Thread(target=race, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert task.result().detail in {str(n) for n in range(8)}

    def test_window_and_deadline_are_time_based(self) -> None:
        task = Rec(window=2.0)
        assert task.remaining(time.monotonic()) == 0.0  # not begun: no window
        task._begin(time.monotonic())
        assert 1.9 < task.remaining(time.monotonic()) <= 2.0
        with pytest.raises(ValueError):
            Rec(window=-1)
