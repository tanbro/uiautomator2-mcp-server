"""Tests for scrcpy task classes: visual tasks, control-only tasks, the lifecycle they inherit."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest

from u2mcp.core.scrcpy_tasks import (
    DeviceMessage,
    ReadClipboardTask,
    ScrcpyTask,
    ScrcpyTaskError,
    TaskResult,
    WriteClipboardTask,
)
from u2mcp.core.video_tasks import DETECT_MAX_SIDE, FrameStore, ObserveTask, ScreenshotTask, SettleProbeTask, shrink_frame

pytestmark = pytest.mark.unit


def frame(level: int = 50, size: tuple[int, int] = (8, 6)) -> np.ndarray:
    height, width = size
    return np.full((height, width, 3), level, dtype=np.uint8)


class FakeDetector:
    """Cuts whenever the frame's level is in ``cut_levels``."""

    def __init__(self, *cut_levels: int) -> None:
        self.cut_levels = set(cut_levels)

    def feed(self, frame: np.ndarray) -> bool:
        return int(frame[0, 0, 0]) in self.cut_levels


class FakeStore:
    def __init__(self) -> None:
        self.saved: list[tuple[int, str]] = []

    def save(self, frame: np.ndarray, seq: int, tag: str, step: int = 0) -> str:
        self.saved.append((seq, tag))
        return f"{tag}_{seq}.webp"


class FakePort:
    """A TaskContext for task-level tests: records the calls, replies with fixed stream state."""

    def __init__(self, latest: tuple[int, np.ndarray] | None = None) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self._latest = latest

    def send(self, payload: bytes) -> None:
        self.calls.append(("send", payload))

    def tap(self, x: int, y: int) -> None:
        self.calls.append(("tap", x, y))

    def press_key(self, keycode: int, meta_state: int = 0) -> None:
        self.calls.append(("press_key", keycode, meta_state))

    def set_screen_power(self, on: bool) -> None:
        self.calls.append(("set_screen_power", on))

    def set_clipboard(self, text: str, paste: bool = False) -> None:
        self.calls.append(("set_clipboard", text, paste))

    def get_clipboard(self) -> None:
        self.calls.append(("get_clipboard",))

    def baseline(self) -> int:
        return 7

    def video_size(self) -> tuple[int, int] | None:
        return (1080, 2400)

    def latest_frame(self) -> tuple[int, np.ndarray] | None:
        return self._latest


def tags(events: tuple[Any, ...]) -> list[tuple[int, str]]:
    return [(e.seq, e.tag) for e in events]


class TestShrinkFrame:
    def test_long_side_is_capped_and_small_frames_are_returned_as_is(self) -> None:
        small = shrink_frame(frame(size=(2400, 1080)))
        assert small.shape[:2] == (DETECT_MAX_SIDE, round(1080 * DETECT_MAX_SIDE / 2400))
        tiny = frame()
        assert shrink_frame(tiny) is tiny


class TestScreenshotTask:
    def test_captures_the_latest_frame_without_waiting(self) -> None:
        store = FakeStore()
        task = ScreenshotTask(store)
        task.run(FakePort((4, frame())))
        assert task.result() == TaskResult("completed", "captured")
        assert tags(task.finalize()["events"]) == [(4, "screenshot")] and store.saved == [(4, "screenshot")]

    def test_waits_for_the_first_frame_when_none_was_decoded(self) -> None:
        task = ScreenshotTask(FakeStore(), window=5.0)
        task.run(FakePort(None))
        assert not task.done()
        task.on_frame(1, frame())
        assert task.result().outcome == "captured"

    def test_no_frame_at_all_completes_with_an_explanation(self) -> None:
        task = ScreenshotTask(FakeStore(), window=5.0)
        task.run(FakePort(None))
        task.on_window_end()
        assert task.result().status == "completed" and "no frame" in task.result().detail


class TestObserveTask:
    def test_baseline_then_changes_are_picked_and_persisted_in_finalize(self) -> None:
        store = FakeStore()
        task = ObserveTask(store, window=1.0, detector=FakeDetector(200))
        task._begin(0.0)
        task.on_frame(1, frame())
        task.on_frame(2, frame(200))  # a cut
        task.on_frame(3, frame(200))  # another cut on a new frame
        assert not task.done()  # picks are references; nothing is written on the video thread
        assert store.saved == []
        task.on_window_end()
        assert (task.result().status, task.result().outcome) == ("completed", "changed")
        events = task.finalize()["events"]
        assert tags(events) == [(1, "baseline"), (2, "changed"), (3, "changed")]
        assert store.saved == [(1, "baseline"), (2, "changed"), (3, "changed")]

    def test_a_quiet_window_is_no_change(self) -> None:
        task = ObserveTask(FakeStore(), window=1.0, detector=FakeDetector())
        task.on_frame(1, frame())
        task.on_window_end()
        assert task.result().outcome == "no_change"

    def test_frames_before_after_seq_are_skipped_and_the_baseline_is_the_frame_at_it(self) -> None:
        task = ObserveTask(FakeStore(), window=1.0, after_seq=10, detector=FakeDetector(200))
        task.on_frame(8, frame(200))  # before the baseline: not this window's business
        task.on_frame(10, frame())  # the frame the baseline was sampled on
        task.on_frame(11, frame(200))
        task.on_window_end()
        assert tags(task.finalize()["events"]) == [(10, "baseline"), (11, "changed")]

    def test_observe_from_sets_the_baseline_inside_the_action_phase(self) -> None:
        task = ObserveTask(FakeStore(), window=1.0, detector=FakeDetector())

        class TapThenObserve(ObserveTask):
            def run(self, ctx: Any) -> None:
                self.observe_from(ctx.baseline())  # sampled before acting
                ctx.tap(1, 2)

        task = TapThenObserve(FakeStore(), window=1.0, detector=FakeDetector(200))
        port = FakePort()
        task.run(port)
        assert task.after_seq == 7 and port.calls == [("tap", 1, 2)]

    def test_black_screen_breaker_finishes_early(self) -> None:
        task = ObserveTask(FakeStore(), window=1.0, detector=FakeDetector(), black_frames_max=3)
        task.on_frame(1, frame())
        for seq in (2, 3, 4):
            task.on_frame(seq, frame(0))
        assert task.done()
        result = task.result()
        assert result.outcome == "blocked_secure_screen" and "3 consecutive black" in result.detail
        task.on_frame(5, frame(200))  # a late frame changes nothing
        assert task.result() == result

    def test_a_long_burst_keeps_the_first_changes_and_counts_the_rest(self) -> None:
        store = FakeStore()
        task = ObserveTask(store, window=1.0, detector=FakeDetector(200), max_picks=2)
        task.on_frame(1, frame())
        for seq in range(2, 7):
            task.on_frame(seq, frame(200))
        task.on_window_end()
        assert task.result().detail == "5 changes, first 2 kept"
        task.finalize()
        assert store.saved == [(1, "baseline"), (2, "changed"), (3, "changed")]

    def test_a_hook_that_runs_after_completion_is_ignored(self) -> None:
        task = ObserveTask(FakeStore(), window=1.0, detector=FakeDetector(200))
        task.complete("no_change")
        task.on_frame(1, frame(200))
        assert task.result().outcome == "no_change"


class TestSettleProbeTask:
    @staticmethod
    def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
        """A controllable monotonic clock for the task module (windows are time-driven)."""
        now = [1000.0]
        monkeypatch.setattr("u2mcp.core.video_tasks.time.monotonic", lambda: now[0])
        return now

    def test_settles_after_quiet_ms_without_a_change(self, monkeypatch: pytest.MonkeyPatch) -> None:
        now = self.clock(monkeypatch)
        task = SettleProbeTask(window=5.0, quiet_ms=200, detector=FakeDetector(200))
        task._begin(now[0])
        task.run(FakePort())
        now[0] += 0.1
        task.on_poll(now[0])
        assert not task.done()
        now[0] += 0.1
        task.on_poll(now[0])
        assert task.result() == TaskResult("completed", "settled")

    def test_each_change_frame_restarts_the_quiet_timer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        now = self.clock(monkeypatch)
        task = SettleProbeTask(window=5.0, quiet_ms=100, detector=FakeDetector(200))
        task._begin(now[0])
        task.run(FakePort())
        now[0] += 0.08
        task.on_frame(1, frame(200))  # a change frame just before the old timer would fire
        now[0] += 0.08
        task.on_poll(now[0])
        assert not task.done()
        now[0] += 0.03
        task.on_poll(now[0])
        assert task.result().outcome == "settled"

    def test_a_screen_that_keeps_changing_ends_the_window_without_a_verdict(self) -> None:
        task = SettleProbeTask(window=0.05, quiet_ms=1000, detector=FakeDetector(200))
        task.on_window_end()
        assert task.result().outcome is None and "kept changing" in task.result().detail


class TestClipboardTasks:
    def test_write_sends_set_clipboard_and_finishes_in_run(self) -> None:
        port = FakePort()
        task = WriteClipboardTask("text", paste=True)
        task.run(port)
        assert port.calls == [("set_clipboard", "text", True)]
        assert task.result() == TaskResult("completed", "done")

    def test_read_requests_once_attached_and_is_answered_by_a_clipboard_message(self) -> None:
        port = FakePort()
        task = ReadClipboardTask(window=5.0)
        task.run(port)
        assert not task.done() and port.calls == []  # not in run: an early reply would precede attachment
        task.on_attached(port)
        assert not task.done() and port.calls == [("get_clipboard",)]
        task.on_message(DeviceMessage(type=1, sequence=9))  # an ack is not the reply
        assert not task.done()
        task.on_message(DeviceMessage(type=0, text="copied"))
        assert task.result() == TaskResult("completed", "done", text="copied")

    def test_read_without_a_reply_completes_with_no_text(self) -> None:
        task = ReadClipboardTask(window=5.0)
        task.on_attached(FakePort())
        task.on_window_end()
        result = task.result()
        assert result.text is None and "no clipboard reply" in result.detail


class TestFrameStore:
    def test_save_writes_webp_downscaled_and_lru_prunes(self, tmp_path: Path) -> None:
        store = FrameStore("dev", root=tmp_path, max_files=3, max_side=64)
        paths = [store.save(frame(i, size=(100, 200)), seq, "shot") for i, seq in enumerate(range(10, 16))]
        assert len(list(tmp_path.rglob("*.webp"))) == 3
        assert all("64x32" in p for p in paths)
        import PIL.Image

        with PIL.Image.open(paths[-1]) as img:  # the oldest were pruned
            assert img.size == (64, 32) and img.format == "WEBP"

    def test_small_frames_are_not_upscaled(self, tmp_path: Path) -> None:
        path = FrameStore("dev", root=tmp_path, max_side=64).save(frame(size=(30, 40)), 1, "shot")
        assert "40x30" in path

    def test_a_failing_save_is_reported_not_raised(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import PIL.Image

        def boom(*args: Any, **kwargs: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(PIL.Image.Image, "save", boom)
        task = ScreenshotTask(FrameStore("dev", root=tmp_path))
        task._begin(0.0)
        task.on_frame(1, frame())
        events = task.finalize()["events"]
        assert [(e.tag, e.path) for e in events] == [("screenshot:save-failed", None)]

    def test_atomic_write_leaves_no_tmp_files(self, tmp_path: Path) -> None:
        FrameStore("dev", root=tmp_path).save(frame(), 1, "shot")
        assert list(tmp_path.rglob("*.tmp")) == []


class TestTaskMisuse:
    def test_result_before_completion_raises(self) -> None:
        with pytest.raises(ScrcpyTaskError):
            ScrcpyTask().result()

    def test_hooks_default_to_noop_and_the_window_end_completes(self) -> None:
        task = ScrcpyTask(window=0.0)
        task.run(FakePort())
        task.on_frame(1, frame())
        task.on_message(DeviceMessage(type=0))
        assert not task.done()
        task.on_window_end()
        assert task.result() == TaskResult("completed", None)
        assert task.finalize() == {}
