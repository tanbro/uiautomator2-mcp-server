"""Video tasks: the abstract extension point over the scrcpy video stream.

The scrcpy Connection (``core.scrcpy_session._VideoWorker``) is a fixed
manager around physics: socket, recv loop, H.264 decode, frame dispatch.
Everything that *varies* — scene detection, screenshots, settle probes —
is a :class:`VideoTask` subclass receiving the decoded frames via
``on_frame`` straight from the decode loop (zero copy, no frame skipped
while the task is active). New MCP capabilities are new task subclasses;
the connection never changes.

Tasks are pure logic: they never import anyio and never touch PyAV —
they only see decoded BGR ndarrays and their sequence numbers, so each
task is synchronously testable by feeding synthetic frames.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import numpy as np

if TYPE_CHECKING:
    from scenedetect import ContentDetector, FrameTimecode

__all__ = (
    "ContentDetectorAdapter",
    "FrameStore",
    "ObserveTask",
    "SceneDetector",
    "SceneEvent",
    "ScrcpyTaskError",
    "ScreenshotTask",
    "SettleProbeTask",
    "TaskResult",
    "VideoTask",
)

# --- errors -----------------------------------------------------------------------


class ScrcpyTaskError(RuntimeError):
    """Raised on misused task APIs (e.g. result before completion)."""


# --- result & event types -------------------------------------------------------


@dataclass(frozen=True)
class SceneEvent:
    """One captured scene inside a video task's window."""

    seq: int  # frame sequence number of the captured frame
    offset_ms: int  # time since the task started
    tag: str  # "baseline" | "changed" | "screenshot" | …
    path: str | None  # persisted WebP path, None when the frame was not captured


@dataclass(frozen=True)
class TaskResult:
    """Outcome of a finished :class:`VideoTask`.

    ``status`` values by task: ``completed`` (window ran to its end or the
    task hit its goal), ``settled`` / ``changed`` (:class:`SettleProbeTask`),
    ``blocked_secure_screen`` (:class:`ObserveTask` black-screen breaker),
    ``expired`` (cancelled at the deadline before finishing), ``failed``
    (the task raised; ``detail`` carries the error).
    """

    status: str
    detail: str = ""
    events: tuple[SceneEvent, ...] = ()


# --- persistence ------------------------------------------------------------------


class FrameStore:
    """Per-device WebP store with simple LRU pruning.

    Files live under ``root/serial`` (default root ``~/.u2mcp/vision``) and
    are written atomically (temp file + rename), so a shutdown mid-write
    never leaves a half-written image. Called from the Connection thread:
    a slow disk merely backpressures the stream, which is the pipeline's
    self-pacing semantics.
    """

    def __init__(self, serial: str, root: str | Path | None = None, max_files: int = 200) -> None:
        self._dir = Path(root) if root is not None else Path.home() / ".u2mcp" / "vision"
        self._dir = self._dir / serial
        self._max_files = max_files
        self._serial = serial

    def save(self, frame: np.ndarray, seq: int, tag: str, step: int = 0) -> str:
        """Persist one BGR frame as WebP; returns the absolute path."""
        import PIL.Image

        height, width = frame.shape[:2]
        ts = int(time.time() * 1000)
        name = f"{self._serial}_{step:02d}_{seq:06d}_{width}x{height}_{tag}_{ts}.webp"
        target = self._dir / name
        self._dir.mkdir(parents=True, exist_ok=True)
        rgb = np.ascontiguousarray(frame[:, :, ::-1])  # BGR -> RGB for PIL
        tmp = target.with_suffix(".tmp")
        PIL.Image.fromarray(rgb).save(tmp, format="WEBP")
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


class ContentDetectorAdapter:
    """``scenedetect.ContentDetector`` behind the minimal feed interface.

    ``scenedetect`` is an optional dependency (the ``vision`` extra): the
    import happens lazily on first use, and tests inject any callable
    returning ``True`` on a detected scene change instead.
    """

    def __init__(self, threshold: float = 27.0, min_scene_len: int = 1) -> None:
        """``min_scene_len`` defaults to 1 — scenedetect defaults to 15 frames for archival
        use and measures from the first reference frame, which would swallow single-frame transitions an observe window must report promptly."""
        self._threshold = threshold
        self._min_scene_len = min_scene_len
        self._impl: ContentDetector | None = None
        self._frame_num = 0

    def feed(self, frame: np.ndarray) -> bool:
        """Feed one frame; True when the adapter sees a scene change."""
        from scenedetect import ContentDetector, FrameTimecode

        detector = self._impl
        if detector is None:
            detector = ContentDetector(threshold=self._threshold, min_scene_len=self._min_scene_len)
            self._impl = detector
        self._frame_num += 1
        # fps only shapes cut timestamps, never the content metric — any value works
        timecode: FrameTimecode = FrameTimecode(timecode=self._frame_num, fps=30.0)
        cuts = detector.process_frame(timecode, frame_img=frame)
        return bool(cuts)


# --- abstract task -------------------------------------------------------------------


class VideoTask(ABC):
    """Abstract unit of work over the decoded video stream.

    Lifecycle: the facade submits the task with a deadline; the Connection
    dispatches every decoded frame to :meth:`on_frame` until the task
    declares itself :meth:`finished`, hits :meth:`expired`, or fails —
    then ``result()`` carries the outcome. Exactly one task is active per
    connection; concurrency is serialized by the facade.
    """

    def __init__(self) -> None:
        import threading

        self._deadline = 0.0
        self._started_at = 0.0
        self._done = threading.Event()
        self._result: TaskResult | None = None

    # -- called by the facade ------------------------------------------------

    def start(self, deadline: float) -> None:
        self._deadline = deadline
        self._started_at = time.monotonic()

    def done(self) -> bool:
        return self._done.is_set()

    def result(self) -> TaskResult:
        """The task outcome; only valid once :meth:`done` is True."""
        if self._result is None:
            raise ScrcpyTaskError("task result requested before the task finished")
        return self._result

    # -- called by the Connection thread --------------------------------------

    @abstractmethod
    def on_frame(self, seq: int, frame: np.ndarray) -> None:
        """Consume one decoded frame (zero copy — keep references, not mutations)."""

    def finished(self) -> bool:
        """Whether the task declared itself complete (default: never)."""
        return False

    def expired(self, now: float) -> bool:
        """Whether the task ran past its deadline."""
        return now >= self._deadline

    def expire(self) -> None:
        """Finish as ``expired`` (deadline hit or facade-cancelled)."""
        self._finish(TaskResult(status="expired"))

    def fail(self, error: Exception) -> None:
        """Finish as ``failed`` (an exception escaped ``on_frame``)."""
        self._finish(TaskResult(status="failed", detail=f"{type(error).__name__}: {error}"))

    # -- helpers for subclasses -------------------------------------------------

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self._started_at) * 1000)

    def _finish(self, result: TaskResult) -> None:
        if self._done.is_set():
            return
        self._result = result
        self._done.set()


# --- concrete tasks -----------------------------------------------------------------


class ScreenshotTask(VideoTask):
    """Capture the first frame newer than ``baseline`` as a WebP file."""

    def __init__(self, baseline: int, store: FrameStore, tag: str = "screenshot", step: int = 0) -> None:
        super().__init__()
        self._baseline = baseline
        self._store = store
        self._tag = tag
        self._step = step

    def on_frame(self, seq: int, frame: np.ndarray) -> None:
        if seq <= self._baseline or self.done():
            return
        path = self._store.save(frame, seq, tag=self._tag, step=self._step)
        self._finish(
            TaskResult(status="completed", events=(SceneEvent(seq=seq, offset_ms=self.elapsed_ms(), tag=self._tag, path=path),))
        )

    def finished(self) -> bool:
        return self._done.is_set()


class SettleProbeTask(VideoTask):
    """Report whether the screen settles (goes quiet) or keeps changing.

    Finishes ``settled`` after ``quiet_frames`` consecutive unchanged
    frames, or ``changed`` on the first detected change.
    """

    def __init__(self, detector: SceneDetector | None = None, quiet_frames: int = 10) -> None:
        super().__init__()
        self._detector = detector if detector is not None else ContentDetectorAdapter()
        self._quiet_frames = quiet_frames
        self._quiet_streak = 0

    def on_frame(self, seq: int, frame: np.ndarray) -> None:
        if self._detector.feed(frame):
            self._finish(TaskResult(status="changed", detail=f"scene change at seq {seq}"))
            return
        self._quiet_streak += 1
        if self._quiet_streak >= self._quiet_frames:
            self._finish(TaskResult(status="settled", detail=f"{self._quiet_streak} quiet frames"))

    def finished(self) -> bool:
        return self._done.is_set()


class ObserveTask(VideoTask):
    """Observe a window: record the baseline frame and every scene change.

    The first frame opens the window as the ``baseline`` scene; each
    detected change is persisted as a ``changed`` scene. A sustained black
    screen (secure-screen / lock screen) trips the circuit breaker and
    finishes early as ``blocked_secure_screen`` instead of emitting black
    images frame by frame.
    """

    def __init__(
        self,
        store: FrameStore,
        detector: SceneDetector | None = None,
        step: int = 0,
        black_frames_max: int = 45,
        black_level: int = 8,
    ) -> None:
        super().__init__()
        self._store = store
        self._detector = detector if detector is not None else ContentDetectorAdapter()
        self._step = step
        self._black_frames_max = black_frames_max
        self._black_level = black_level
        self._events: list[SceneEvent] = []
        self._seen_baseline = False
        self._black_streak = 0

    def on_frame(self, seq: int, frame: np.ndarray) -> None:
        if self.done():
            return
        if self._black_breaker(frame):
            self._finish(
                TaskResult(
                    status="blocked_secure_screen",
                    detail=f"{self._black_streak} consecutive black frames",
                    events=tuple(self._events),
                )
            )
            return
        if not self._seen_baseline:
            self._seen_baseline = True
            self._capture(seq, frame, tag="baseline")
            return
        if self._detector.feed(frame):
            self._capture(seq, frame, tag="changed")

    def finished(self) -> bool:
        return self._done.is_set()

    def result(self) -> TaskResult:
        base = super().result()
        if base.status == "expired":
            # the window's events are still the deliverable on expiry
            return TaskResult(status="completed", detail=base.detail or "window expired", events=tuple(self._events))
        return base

    def _capture(self, seq: int, frame: np.ndarray, tag: str) -> None:
        path: str | None
        try:
            path = self._store.save(frame, seq, tag=tag, step=self._step)
        except Exception:  # noqa: BLE001 - a failed capture must not kill the window
            path = None
            self._events.append(SceneEvent(seq=seq, offset_ms=self.elapsed_ms(), tag=f"{tag}:save-failed", path=None))
            return
        self._events.append(SceneEvent(seq=seq, offset_ms=self.elapsed_ms(), tag=tag, path=path))

    def _black_breaker(self, frame: np.ndarray) -> bool:
        if frame.max() <= self._black_level:
            self._black_streak += 1
        else:
            self._black_streak = 0
        return self._black_streak >= self._black_frames_max
