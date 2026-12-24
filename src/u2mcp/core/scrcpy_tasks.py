"""Scrcpy tasks: the abstract unit of work over a scrcpy connection.

A task is ONE agent action executed against the device through a live
scrcpy-server attachment — action in, :class:`TaskResult` out. It is NOT
assumed to be visual: scrcpy multiplexes video, audio and control channels,
and a task may use any combination (screenshot = video only, tap-then-
observe = control + video, inject-text-then-read-clipboard = control only).
The connection never changes for new capabilities — they are new
:class:`ScrcpyTask` subclasses.

Lifecycle: the facade submits the task with a deadline, calls :meth:`ScrcpyTask.run`
once with a :class:`TaskContext` (the control phase — send taps, sample the
frame baseline), then the connection thread dispatches every decoded frame
to :meth:`ScrcpyTask.on_frame` until the task finishes, expires or fails.

Tasks are pure logic: they never import anyio, and only the video hooks see
decoded frames — so each task is synchronously testable by feeding a
:class:`TaskContext` stub and synthetic frame sequences.
"""

from __future__ import annotations

import threading
import time
from abc import ABC
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

    import numpy as np

__all__ = (
    "ControlSender",
    "SceneEvent",
    "ScrcpyTask",
    "ScrcpyTaskError",
    "TaskContext",
    "TaskResult",
)


class ScrcpyTaskError(RuntimeError):
    """Raised on misused task APIs (e.g. result before completion)."""


class ControlSender(Protocol):
    """Thread-safe sender of pre-encoded control messages.

    Implemented by the connection (one ``threading.Lock`` serializes the
    async facade's sends and task ``run(ctx)`` sends onto the same wire).
    """

    def send(self, payload: bytes) -> None: ...


@dataclass(frozen=True)
class SceneEvent:
    """One captured frame inside a task's window (e.g. a saved screenshot)."""

    seq: int  # frame sequence number of the captured frame
    offset_ms: int  # time since the task started
    tag: str  # "baseline" | "changed" | "screenshot" | … (task-defined)
    path: str | None  # persisted file path, None when the frame was not captured


@dataclass(frozen=True)
class TaskResult:
    """Outcome of a finished :class:`ScrcpyTask`.

    ``status`` values by task: ``completed`` (the task hit its goal or its
    window ran to the end), task-specific strings such as ``settled`` /
    ``changed`` / ``blocked_secure_screen``, ``expired`` (cancelled at the
    deadline before finishing), ``failed`` (a task hook raised; ``detail``
    carries the error).
    """

    status: str
    detail: str = ""
    events: tuple[SceneEvent, ...] = ()


class TaskContext:
    """What the connection grants a task during its control phase.

    Passed to :meth:`ScrcpyTask.run` exactly once at submission. ``send``
    writes control messages onto the same serialized wire the facade uses;
    ``baseline``/``video_size`` expose the video stream's state for tasks
    that combine actions with frame observation.
    """

    def __init__(
        self,
        control: ControlSender,
        baseline_fn: Callable[[], int],
        video_size_fn: Callable[[], tuple[int, int] | None],
    ) -> None:
        self._control = control
        self._baseline_fn = baseline_fn
        self._video_size_fn = video_size_fn

    def send(self, payload: bytes) -> None:
        """Send one pre-encoded control message (serialized with all other sends)."""
        self._control.send(payload)

    def baseline(self) -> int:
        """Current frame sequence number (frames newer than it post-date ``send``-free time)."""
        return self._baseline_fn()

    def video_size(self) -> tuple[int, int] | None:
        """Stream ``(width, height)``, or None before the video handshake."""
        return self._video_size_fn()


class ScrcpyTask(ABC):
    """Abstract unit of work over a scrcpy connection (any channel mix).

    Exactly one task is active per connection; concurrency is serialized by
    the facade. Subclasses combine three optional behaviors:

    - ``run(ctx)`` — the control phase, called once at submission. Keep it
      brief (encoded control sends via ``ctx.send``); frame-waiting belongs
      in ``on_frame``, not here. A control-only task finishes itself inside
      ``run`` and never touches frames.
    - ``on_frame(seq, frame)`` — decoded video frames, dispatched straight
      from the connection thread (zero copy — keep references, not
      mutations). Default: no-op. ``on_audio`` / ``on_message`` reserve the
      same shape for the audio and inbound-control channels.
    - ``finished()`` — declare completion from inside a hook.
    """

    def __init__(self) -> None:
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

    # -- hooks ------------------------------------------------------------------

    def run(self, ctx: TaskContext) -> None:
        """Control phase, called once at submission (default: no-op)."""

    def on_frame(self, seq: int, frame: np.ndarray) -> None:
        """Consume one decoded frame (default no-op for control-only tasks)."""

    def on_audio(self, seq: int, packet: bytes) -> None:
        """Consume one audio packet (default no-op; the audio channel is a
        future ``_AudioChannel`` following the video channel's template —
        recording/ASR tools are subclasses that implement this hook)."""

    def on_message(self, message: bytes) -> None:
        """Consume one inbound device message from the control channel
        (clipboard changes, UHID output, …; default no-op — outbound control
        belongs to ``run(ctx)``)."""

    def finished(self) -> bool:
        """Whether the task declared itself complete (default: never)."""
        return False

    # -- called by the connection thread --------------------------------------

    def expired(self, now: float) -> bool:
        """Whether the task ran past its deadline."""
        return now >= self._deadline

    def expire(self) -> None:
        """Finish as ``expired`` (deadline hit or facade-cancelled)."""
        self._finish(TaskResult(status="expired"))

    def fail(self, error: Exception) -> None:
        """Finish as ``failed`` (an exception escaped a task hook)."""
        self._finish(TaskResult(status="failed", detail=f"{type(error).__name__}: {error}"))

    # -- helpers for subclasses -------------------------------------------------

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self._started_at) * 1000)

    def _finish(self, result: TaskResult) -> None:
        if self._done.is_set():
            return
        self._result = result
        self._done.set()
