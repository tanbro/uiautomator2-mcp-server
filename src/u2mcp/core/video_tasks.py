"""Visual tasks over the scrcpy video stream.

These are :class:`~u2mcp.core.scrcpy_tasks.ScrcpyTask` subclasses that
consume the decoded video channel: screenshots, change observation, settle
probes. The connection is a fixed manager around physics (socket, receive
loop, H.264 decode, frame dispatch); everything that varies visually lives
here, as a new task class.

Windows are driven by time, not by frames: scrcpy emits a frame only when
the screen content changes, so a still screen produces none (ADR-0001). A
task therefore picks frames in ``on_frame`` — keeping only references — and
does the encoding and persisting in ``finalize`` on a worker thread. A task
that encodes inside ``on_frame`` stalls decoding for the whole connection.

Tasks are pure logic: they never import anyio and never touch PyAV — they
only see decoded BGR ndarrays and their sequence numbers.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import numpy as np

from .scrcpy_tasks import SceneEvent, ScrcpyTask

if TYPE_CHECKING:
    from scenedetect import FrameTimecode

    from .scrcpy_tasks import TaskContext

__all__ = (
    "ContentDetectorAdapter",
    "FrameSink",
    "FrameStore",
    "ObserveTask",
    "SceneDetector",
    "ScreenshotTask",
    "SettleProbeTask",
    "shrink_frame",
)


# --- persistence ------------------------------------------------------------------


class FrameSink(Protocol):
    """What a task needs from a store; :class:`FrameStore` is the implementation."""

    def save(self, frame: np.ndarray, seq: int, tag: str, step: int = 0) -> str: ...


class FrameStore:
    """Per-device WebP store with simple LRU pruning.

    Frames are downscaled so that their longest side is at most ``max_side``
    and written atomically (temp file + rename), so a shutdown mid-write
    never leaves a half-written image.
    """

    def __init__(
        self,
        serial: str,
        root: str | Path | None = None,
        max_files: int = 200,
        max_side: int = 1024,
        quality: int = 80,
    ) -> None:
        self._dir = (Path(root) if root is not None else Path.home() / ".u2mcp" / "vision") / serial
        self._max_files = max_files
        self._max_side = max_side
        self._quality = quality
        self._serial = serial

    def save(self, frame: np.ndarray, seq: int, tag: str, step: int = 0) -> str:
        """Persist one BGR frame as WebP; returns the absolute path."""
        import PIL.Image

        height, width = frame.shape[:2]
        scale = min(1.0, self._max_side / max(width, height))
        out_w, out_h = max(1, round(width * scale)), max(1, round(height * scale))
        ts = int(time.time() * 1000)
        name = f"{self._serial}_{step:02d}_{seq:06d}_{out_w}x{out_h}_{tag}_{ts}.webp"
        target = self._dir / name
        self._dir.mkdir(parents=True, exist_ok=True)
        rgb = np.ascontiguousarray(frame[:, :, ::-1])  # BGR -> RGB for PIL
        tmp = target.with_suffix(".tmp")
        image = PIL.Image.fromarray(rgb)
        if scale < 1.0:
            image = image.resize((out_w, out_h), PIL.Image.Resampling.LANCZOS)
        image.save(tmp, format="WEBP", quality=self._quality)
        tmp.replace(target)  # atomic on the same filesystem
        self._prune()
        return str(target)

    def _prune(self) -> None:
        files = sorted(self._dir.glob("*.webp"), key=lambda p: p.stat().st_mtime)
        for stale in files[: max(0, len(files) - self._max_files)]:
            stale.unlink(missing_ok=True)


# --- change detection ---------------------------------------------------------------


class SceneDetector(Protocol):
    """Minimal change-detector interface tasks depend on.

    ``feed`` returns True when the frame opens a new scene. Implemented by
    :class:`ContentDetectorAdapter` (scenedetect-backed); tests substitute
    fakes, so tasks never import scenedetect themselves.
    """

    def feed(self, frame: np.ndarray) -> bool: ...


DETECT_MAX_SIDE = 320  # long side of the shrunken frame change detection runs on


def shrink_frame(frame: np.ndarray, max_side: int = DETECT_MAX_SIDE) -> np.ndarray:
    """Downscale ``frame`` so its longest side is at most ``max_side``.

    Channel-thread hooks must stay cheap: on a 1080x2400 frame a change
    detector costs ~45 ms (measured), which lets a 30 fps stream outrun the
    decode loop and makes a time window observe the past. On a 320-px frame
    it costs a few milliseconds.
    """
    import cv2

    height, width = frame.shape[:2]
    scale = min(1.0, max_side / max(width, height))
    if scale == 1.0:
        return frame
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    return cv2.resize(frame, size, interpolation=cv2.INTER_AREA)


class ContentDetectorAdapter:
    """``scenedetect.ContentDetector`` behind the minimal feed interface, run on a shrunken frame.

    ``scenedetect`` is an optional dependency (the ``vision`` extra). It is
    imported here, at construction, so a missing dependency surfaces where
    the task is created rather than on the video thread; tests inject any
    object whose ``feed`` returns ``True`` on a detected change instead.
    """

    def __init__(self, threshold: float = 27.0, min_scene_len: int = 1) -> None:
        """``min_scene_len`` defaults to 1 — scenedetect defaults to 15 frames for archival
        use and measures from the first reference frame, which would swallow single-frame transitions an observe window must report promptly."""
        from scenedetect import ContentDetector

        self._threshold = threshold
        self._min_scene_len = min_scene_len
        self._impl = ContentDetector(threshold=threshold, min_scene_len=min_scene_len)
        self._frame_num = 0

    def feed(self, frame: np.ndarray) -> bool:
        """Feed one frame; True when the adapter sees a scene change."""
        from scenedetect import FrameTimecode

        self._frame_num += 1
        # fps only shapes cut timestamps, never the content metric — any value works
        timecode: FrameTimecode = FrameTimecode(timecode=self._frame_num, fps=30.0)
        return bool(self._impl.process_frame(timecode, frame_img=shrink_frame(frame)))


@dataclass
class _Pick:
    """A frame selected in ``on_frame``, to be persisted in ``finalize``."""

    seq: int
    offset_ms: int
    tag: str
    frame: np.ndarray


class _PickingTask(ScrcpyTask):
    """Shared plumbing for tasks that select frames now and persist them later."""

    def __init__(self, store: FrameSink, step: int = 0, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._store = store
        self._step = step
        self._picks: list[_Pick] = []

    def _pick(self, seq: int, frame: np.ndarray, tag: str) -> None:
        self._picks.append(_Pick(seq=seq, offset_ms=self.elapsed_ms(), tag=tag, frame=frame))

    def finalize(self) -> dict[str, Any]:
        events: list[SceneEvent] = []
        for pick in self._picks:
            try:
                path: str | None = self._store.save(pick.frame, pick.seq, tag=pick.tag, step=self._step)
            except OSError:  # a failed capture must not lose the rest of the result
                events.append(SceneEvent(pick.seq, pick.offset_ms, f"{pick.tag}:save-failed", None))
            else:
                events.append(SceneEvent(pick.seq, pick.offset_ms, pick.tag, path))
        self._picks = []  # release the frame references
        return {"events": tuple(events)}


# --- concrete tasks -----------------------------------------------------------------


class ScreenshotTask(_PickingTask):
    """Capture the latest decoded frame; if none has been decoded yet, the first one.

    A screenshot never waits for the screen to change: on a still screen no
    frame is coming, so the cached latest frame is the screenshot.
    """

    def __init__(self, store: FrameSink, tag: str = "screenshot", step: int = 0, window: float = 5.0) -> None:
        super().__init__(store, step=step, window=window)
        self._tag = tag

    def run(self, ctx: TaskContext) -> None:
        latest = ctx.latest_frame()
        if latest is not None:
            seq, frame = latest
            self._pick(seq, frame, self._tag)
            self.complete("captured")

    def on_frame(self, seq: int, frame: np.ndarray) -> None:
        self._pick(seq, frame, self._tag)
        self.complete("captured")

    def on_window_end(self) -> None:
        self.complete(None, detail="no frame was decoded within the window")


class ObserveTask(_PickingTask):
    """Observe a window: the baseline frame and every scene change in it.

    The first frame at or after ``after_seq`` (or the first live frame) opens
    the window as the ``baseline`` scene; each detected change after it is a
    ``changed`` scene. At most ``max_picks`` changed frames are kept; a
    longer burst is counted in ``detail``. A sustained black screen
    (secure-screen / lock screen) trips the circuit breaker and finishes
    early as ``blocked_secure_screen`` instead of emitting black images.
    """

    def __init__(
        self,
        store: FrameSink,
        window: float = 1.5,
        after_seq: int | None = None,
        detector: SceneDetector | None = None,
        step: int = 0,
        black_frames_max: int = 45,
        black_level: int = 8,
        max_picks: int = 12,
    ) -> None:
        super().__init__(store, step=step, window=window, after_seq=after_seq)
        self._detector = detector if detector is not None else ContentDetectorAdapter()
        self._black_frames_max = black_frames_max
        self._black_level = black_level
        self._max_picks = max_picks
        self._seen_baseline = False
        self._changes = 0
        self._black_streak = 0

    def observe_from(self, seq: int) -> None:
        """Set the baseline from inside ``run`` (sample it before acting)."""
        self._after_seq = seq

    def on_frame(self, seq: int, frame: np.ndarray) -> None:
        if self.done() or (self._after_seq is not None and seq < self._after_seq):
            return
        if not self._seen_baseline:
            self._seen_baseline = True
            self._pick(seq, frame, tag="baseline")
            return
        small = shrink_frame(frame)
        if self._black_breaker(small):
            self.complete("blocked_secure_screen", detail=f"{self._black_streak} consecutive black frames")
            return
        if self._detector.feed(small):
            self._changes += 1
            if self._changes <= self._max_picks:
                self._pick(seq, frame, tag="changed")

    def on_window_end(self) -> None:
        if self._changes > self._max_picks:
            self.complete("changed", detail=f"{self._changes} changes, first {self._max_picks} kept")
        else:
            self.complete("changed" if self._changes else "no_change")

    def _black_breaker(self, small: np.ndarray) -> bool:
        if int(small.max()) <= self._black_level:
            self._black_streak += 1
        else:
            self._black_streak = 0
        return self._black_streak >= self._black_frames_max


class SettleProbeTask(ScrcpyTask):
    """Finish ``settled`` once no content change has been seen for ``quiet_ms``.

    Change frames are the frames the detector cuts on; scrcpy only emits a
    frame when the screen changes, so a screen at rest produces no frames at
    all and the quiet timer simply runs out. If the screen keeps changing
    until the window ends, the probe completes without a verdict.
    """

    def __init__(
        self,
        window: float = 10.0,
        quiet_ms: int = 500,
        after_seq: int | None = None,
        detector: SceneDetector | None = None,
    ) -> None:
        super().__init__(window=window, after_seq=after_seq)
        self._quiet = quiet_ms / 1000
        self._detector = detector if detector is not None else ContentDetectorAdapter()
        self._last_change: float | None = None

    def run(self, ctx: TaskContext) -> None:
        self._last_change = time.monotonic()

    def on_frame(self, seq: int, frame: np.ndarray) -> None:
        if self.done() or (self._after_seq is not None and seq < self._after_seq):
            return
        if self._detector.feed(shrink_frame(frame)):
            self._last_change = time.monotonic()

    def on_poll(self, now: float) -> None:
        last_change = self._last_change
        if last_change is not None and now - last_change >= self._quiet:
            self.complete("settled")

    def on_window_end(self) -> None:
        self.complete(None, detail="the screen kept changing until the window ended")
