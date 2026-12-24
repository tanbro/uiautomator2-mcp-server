"""Synchronous tests for the VideoTask layer and its Connection dispatch."""

import struct
import time

import numpy as np
import pytest

from u2mcp.core.scrcpy_tasks import ScrcpyTask, ScrcpyTaskError, TaskContext, TaskResult
from u2mcp.core.video_tasks import (
    FrameStore,
    ObserveTask,
    ScreenshotTask,
    SettleProbeTask,
)


def frame(level: int = 50) -> np.ndarray:
    """A tiny uniform BGR frame above the black level."""
    return np.full((2, 2, 3), level, dtype=np.uint8)


class FakeDetector:
    """Yields changes only for frames whose center pixel matches."""

    def __init__(self) -> None:
        self._prev: int | None = None

    def feed(self, frame: np.ndarray) -> bool:
        value = int(frame[0, 0, 0])
        changed = self._prev is not None and value != self._prev
        self._prev = value
        return changed


class TestScreenshotTask:
    def test_ignores_frames_at_or_before_baseline_then_captures(self, tmp_path):
        store = FrameStore("serial", root=tmp_path)
        task = ScreenshotTask(baseline=5, store=store)
        assert not task.done()
        task.on_frame(5, frame())  # baseline frame itself: ignored
        assert not task.done()
        task.on_frame(6, frame())  # first frame past baseline: captured
        assert task.done()
        result = task.result()
        assert result.status == "completed"
        (event,) = result.events
        assert event.seq == 6 and event.tag == "screenshot"
        assert event.path is not None and event.path.endswith(".webp")

    def test_expired_after_deadline(self, tmp_path):
        task = ScreenshotTask(baseline=0, store=FrameStore("serial", root=tmp_path))
        task.start(time.monotonic() - 1.0)
        assert task.expired(time.monotonic())


class TestSettleProbeTask:
    def test_change_finishes_as_changed(self, tmp_path):
        task = SettleProbeTask(detector=FakeDetector(), quiet_frames=3)
        task.on_frame(1, frame(10))
        assert not task.done()
        task.on_frame(2, frame(20))  # pixel value changes → changed
        assert task.done()
        assert task.result().status == "changed"

    def test_quiet_streak_finishes_as_settled(self):
        task = SettleProbeTask(detector=FakeDetector(), quiet_frames=3)
        for seq in range(4):
            task.on_frame(seq, frame(10))  # identical frames
        assert task.done()
        assert task.result().status == "settled"


class TestObserveTask:
    def test_baseline_then_changes_are_captured(self, tmp_path):
        store = FrameStore("serial", root=tmp_path)
        task = ObserveTask(store=store, detector=FakeDetector())
        task.on_frame(1, frame(10))  # baseline scene
        task.on_frame(2, frame(10))  # unchanged: no new event
        task.on_frame(3, frame(20))  # changed scene
        task.expire()  # window deadline; events are still the deliverable
        result = task.result()
        assert result.status == "completed"  # expiry keeps the collected events
        assert [e.tag for e in result.events] == ["baseline", "changed"]
        assert result.events[0].seq == 1 and result.events[1].seq == 3

    def test_black_screen_breaker_finishes_early(self, tmp_path):
        store = FrameStore("serial", root=tmp_path)
        task = ObserveTask(store=store, detector=FakeDetector(), black_frames_max=3)
        black = np.zeros((2, 2, 3), dtype=np.uint8)
        task.on_frame(1, frame(10))  # baseline
        for seq in range(2, 6):
            task.on_frame(seq, black)
        assert task.done()
        assert task.result().status == "blocked_secure_screen"


class TestFrameStore:
    def test_save_writes_webp_and_lru_prunes(self, tmp_path):
        store = FrameStore("serial", root=tmp_path, max_files=3)
        paths = [store.save(frame(level=level), seq=seq, tag="t") for seq, level in enumerate([10, 20, 30, 40, 50])]
        assert len(paths) == 5 and all(p.endswith(".webp") for p in paths)
        remaining = sorted((tmp_path / "serial").glob("*.webp"))
        assert len(remaining) == 3  # oldest two pruned
        assert paths[0] not in [str(p) for p in remaining]
        assert paths[4] in [str(p) for p in remaining]

    def test_atomic_write_leaves_no_tmp_files(self, tmp_path):
        store = FrameStore("serial", root=tmp_path)
        store.save(frame(), seq=1, tag="t")
        assert not list((tmp_path / "serial").glob("*.tmp"))


class TestTaskMisuse:
    def test_result_before_completion_raises(self, tmp_path):
        task = ScreenshotTask(baseline=0, store=FrameStore("serial", root=tmp_path))
        with pytest.raises(ScrcpyTaskError):
            task.result()

    def test_expire_finishes_as_expired(self):
        task = SettleProbeTask(detector=FakeDetector())
        task.expire()
        assert task.done() and task.result().status == "expired"
        task.expire()  # idempotent
        assert task.result().status == "expired"


class TapOnceTask(ScrcpyTask):
    """A control-only task: it never touches frames."""

    def __init__(self) -> None:
        super().__init__()
        self.baseline_seen: int | None = None

    def run(self, ctx: TaskContext) -> None:
        self.baseline_seen = ctx.baseline()
        ctx.send(b"\x00\x01")
        self._finish(TaskResult(status="completed"))


class FakeSender:
    """Records control payloads (satisfies the ControlSender protocol)."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def send(self, payload: bytes) -> None:
        self.sent.append(payload)


class TestControlPhase:
    def test_control_only_task_sends_via_context_and_finishes(self):
        sender = FakeSender()
        ctx = TaskContext(control=sender, baseline_fn=lambda: 7, video_size_fn=lambda: (1080, 2400))
        task = TapOnceTask()
        task.run(ctx)
        assert task.done() and task.result().status == "completed"
        assert task.baseline_seen == 7
        assert sender.sent == [b"\x00\x01"]

    def test_frame_dispatch_is_a_noop_for_control_only_tasks(self):
        task = TapOnceTask()
        task.run(TaskContext(control=FakeSender(), baseline_fn=lambda: 0, video_size_fn=lambda: None))
        task.on_frame(1, frame())  # frames arrive after run; must not disturb the result
        assert task.done() and task.result().status == "completed"


# --- dispatch through the real Connection thread --------------------------------


HANDSHAKE_OK = b"\x00" + b"\x00" * 64 + struct.pack(">iii", 0x6869_6432, 1080, 2400)


def feed_bytes(sock, chunks):
    import threading

    threading.Thread(target=lambda: [sock.sendall(c) for c in chunks], daemon=True).start()


class TestWorkerDispatch:
    @staticmethod
    def _video_channel_with_stream(mocker, tmp_path):
        import socket
        import time

        import u2mcp.core.scrcpy_connection as mod

        recv_sock, feed_sock = socket.socketpair()
        channel = mod._VideoChannel("serial")
        mocker.patch.object(channel, "_decode_payload", side_effect=lambda codec, payload: frame(50))
        channel.start(recv_sock, time.monotonic() + 5.0)
        feed_bytes(feed_sock, [HANDSHAKE_OK])
        end = time.monotonic() + 2.0
        while time.monotonic() < end and not channel.is_ready():
            time.sleep(0.005)
        assert channel.is_ready()
        return channel, recv_sock, feed_sock

    def test_frames_are_dispatched_to_the_active_task(self, mocker, tmp_path):
        import struct
        import time

        channel, recv_sock, feed_sock = self._video_channel_with_stream(mocker, tmp_path)
        try:
            store = FrameStore("serial", root=tmp_path)
            task = ScreenshotTask(baseline=0, store=store)
            channel.submit_task(task, deadline=time.monotonic() + 5.0)
            meta = struct.pack(">qI", 1, 8)
            feed_bytes(feed_sock, [meta, b"\x00" * 8, meta, b"\x00" * 8])
            end = time.monotonic() + 2.0
            while time.monotonic() < end and not task.done():
                time.sleep(0.005)
            assert task.done()
            result = task.result()
            assert result.status == "completed"
            assert result.events[0].path is not None
            channel.cancel_task()  # already retired by dispatch; no-op
        finally:
            recv_sock.close()
            feed_sock.close()

    def test_submit_while_active_raises_and_cancel_clears(self, mocker, tmp_path):
        import time

        import u2mcp.core.scrcpy_connection as mod
        from u2mcp.core.video_tasks import ScreenshotTask as _ST

        channel, recv_sock, feed_sock = self._video_channel_with_stream(mocker, tmp_path)
        try:
            store = FrameStore("serial", root=tmp_path)
            first = _ST(baseline=10**9, store=store)  # never satisfied → stays active
            channel.submit_task(first, deadline=time.monotonic() + 60.0)
            second = _ST(baseline=0, store=store)
            with pytest.raises(mod.ScrcpyError, match="already active"):
                channel.submit_task(second, deadline=time.monotonic() + 60.0)
            channel.cancel_task()
            assert first.done() and first.result().status == "expired"
            channel.cancel_task()  # idempotent
        finally:
            recv_sock.close()
            feed_sock.close()


class TestFacadeRunTask:
    @staticmethod
    def _connection_with_channel(mocker):
        import u2mcp.core.scrcpy_connection as mod

        connection = mod.ScrcpyConnection("serial", None)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        channel = mocker.MagicMock()
        channel.error.return_value = None
        connection._video_channel = channel
        return connection, channel

    @pytest.mark.asyncio
    async def test_returns_result_when_task_finishes(self, mocker, tmp_path):
        from u2mcp.core.video_tasks import SettleProbeTask

        connection, channel = self._connection_with_channel(mocker)
        connection._control_sock = mocker.MagicMock()  # is_alive() requires a live control socket
        connection._control_sender = mocker.MagicMock()  # run(ctx) control phase

        def submit_effect(task, deadline):
            task.start(deadline)
            task._finish(__import__("u2mcp.core.video_tasks", fromlist=["TaskResult"]).TaskResult(status="settled"))

        channel.submit_task.side_effect = submit_effect
        result = await connection.run_task(SettleProbeTask(detector=FakeDetector()), timeout=1.0)
        assert result.status == "settled"
        channel.cancel_task.assert_called()  # cleanup runs even on success

    @pytest.mark.asyncio
    async def test_timeout_cancels_and_raises(self, mocker, tmp_path):
        from u2mcp.core.video_tasks import SettleProbeTask

        connection, channel = self._connection_with_channel(mocker)
        connection._control_sock = mocker.MagicMock()  # is_alive() requires a live control socket
        connection._control_sender = mocker.MagicMock()  # run(ctx) control phase
        channel.submit_task.side_effect = lambda task, deadline: task.start(deadline)

        with pytest.raises(TimeoutError):
            await connection.run_task(SettleProbeTask(detector=FakeDetector(), quiet_frames=10**9), timeout=0.05)
        channel.cancel_task.assert_called()

    @pytest.mark.asyncio
    async def test_worker_death_raises_scrcpy_error(self, mocker, tmp_path):
        import u2mcp.core.scrcpy_connection as mod
        from u2mcp.core.video_tasks import SettleProbeTask

        connection, channel = self._connection_with_channel(mocker)
        connection._control_sock = mocker.MagicMock()  # is_alive() requires a live control socket
        connection._control_sender = mocker.MagicMock()  # run(ctx) control phase
        channel.submit_task.side_effect = lambda task, deadline: task.start(deadline)
        channel.error.return_value = "OSError: video socket closed by peer"

        with pytest.raises(mod.ScrcpyError, match="closed by peer"):
            await connection.run_task(SettleProbeTask(detector=FakeDetector()), timeout=1.0)

    @pytest.mark.asyncio
    async def test_dead_session_raises_without_submit(self, mocker):
        import u2mcp.core.scrcpy_connection as mod
        from u2mcp.core.video_tasks import SettleProbeTask

        connection = mod.ScrcpyConnection("serial", None)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        with pytest.raises(mod.ScrcpyError, match="not running"):
            await connection.run_task(SettleProbeTask(detector=FakeDetector()), timeout=1.0)

    @pytest.mark.asyncio
    async def test_control_phase_writes_to_the_real_control_socket(self, mocker):
        import socket

        import u2mcp.core.scrcpy_connection as mod

        recv_sock, send_sock = socket.socketpair()
        try:
            connection, _channel = self._connection_with_channel(mocker)
            connection._control_sock = send_sock  # is_alive() requires a live control socket
            connection._control_sender = mod._ControlSender(send_sock)

            result = await connection.run_task(TapOnceTask(), timeout=1.0)
            assert result.status == "completed"
            recv_sock.settimeout(1)
            assert recv_sock.recv(16) == b"\x00\x01"
        finally:
            recv_sock.close()
            send_sock.close()
