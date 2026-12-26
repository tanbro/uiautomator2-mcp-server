"""Scrcpy tasks: one unit of work on a scrcpy connection.

A task is ONE agent job executed against a live scrcpy-server attachment:
an action phase, an optional time-driven window, and a finalize phase. It is
not assumed to be visual — a screenshot reads the video channel, a
tap-and-observe uses control plus video, reading the clipboard is a control
request answered by a device message.

The base class owns exactly one thing: the lifecycle state machine.
:meth:`ScrcpyTask.complete`, :meth:`ScrcpyTask.cancel` and
:meth:`ScrcpyTask.fail` are first-wins under a single lock, so completion
from two threads (the video thread, the control thread, the facade) can
never overwrite itself. Subclasses never touch that state and never override
:meth:`ScrcpyTask.done`; everything else is theirs to decide through the
optional hooks ``run`` / ``on_frame`` / ``on_message`` / ``on_poll`` /
``finalize`` (see ADR-0001).

Tasks are pure logic: they never import anyio and never touch PyAV, so each
is synchronously testable by feeding a stub :class:`TaskContext`, synthetic
frames and synthetic device messages.
"""

from __future__ import annotations

import threading
import time
from abc import ABC
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from ..typing import TaskOutcomeType, TaskStatusType

if TYPE_CHECKING:
    import numpy as np

__all__ = (
    "DEVICE_MESSAGE_ACK_CLIPBOARD",
    "DEVICE_MESSAGE_CLIPBOARD",
    "DEVICE_MESSAGE_UHID_OUTPUT",
    "DeviceMessage",
    "ReadClipboardTask",
    "SceneEvent",
    "ScrcpyTask",
    "ScrcpyTaskError",
    "TaskContext",
    "TaskResult",
    "WriteClipboardTask",
)

# Device message types (scrcpy-server v3.1 DeviceMessage.java)
DEVICE_MESSAGE_CLIPBOARD = 0
DEVICE_MESSAGE_ACK_CLIPBOARD = 1
DEVICE_MESSAGE_UHID_OUTPUT = 2


class ScrcpyTaskError(RuntimeError):
    """Raised on misused task APIs (e.g. result before completion)."""


@dataclass(frozen=True)
class DeviceMessage:
    """One inbound message from the scrcpy server on the control channel."""

    type: int  # one of the DEVICE_MESSAGE_* constants
    text: str = ""  # DEVICE_MESSAGE_CLIPBOARD
    sequence: int = 0  # DEVICE_MESSAGE_ACK_CLIPBOARD
    data: bytes = b""  # DEVICE_MESSAGE_UHID_OUTPUT

    @property
    def is_clipboard(self) -> bool:
        return self.type == DEVICE_MESSAGE_CLIPBOARD


@dataclass(frozen=True)
class SceneEvent:
    """One captured frame inside a task (e.g. a saved screenshot)."""

    seq: int  # frame sequence number of the captured frame
    offset_ms: int  # time since the task started
    tag: str  # "baseline" | "changed" | "screenshot" (task-defined)
    path: str | None  # persisted file path, None when the frame was not captured


@dataclass(frozen=True)
class TaskResult:
    """Outcome of a finished :class:`ScrcpyTask`.

    ``status`` says how the task ended: ``completed`` (its goal was reached
    or its window ran out), ``cancelled`` (a hard cap or the connection
    closing interrupted it — an action it sent may have taken effect), or
    ``failed`` (its action phase raised; ``detail`` carries the error).
    ``outcome`` is the task's own verdict (``changed``, ``settled``, …);
    ``text`` carries a message-only payload such as clipboard content.
    """

    status: TaskStatusType
    outcome: TaskOutcomeType | None
    detail: str = ""
    events: tuple[SceneEvent, ...] = ()
    text: str | None = None


class TaskContext(Protocol):
    """What the connection grants a task's action phase.

    ``send`` writes a pre-encoded control message; ``tap`` / ``press_key`` /
    ``set_screen_power`` / ``get_clipboard`` / ``set_clipboard`` encode and
    send it. Coordinates are pixels in the current video frame. Stream
    state (``baseline``, ``video_size``, ``latest_frame``) lets a task
    sample what to observe before it acts.
    """

    def send(self, payload: bytes) -> None: ...

    def tap(self, x: int, y: int) -> None: ...

    def press_key(self, keycode: int, meta_state: int = 0) -> None: ...

    def set_screen_power(self, on: bool) -> None: ...

    def get_clipboard(self) -> None: ...

    def set_clipboard(self, text: str, paste: bool = False) -> None: ...

    def baseline(self) -> int: ...

    def video_size(self) -> tuple[int, int]: ...

    def latest_frame(self) -> tuple[int, np.ndarray] | None: ...


class ScrcpyTask(ABC):
    """Abstract unit of work over a scrcpy connection (any channel mix).

    Exactly one task is active per connection. A task is created once and
    run once. ``window`` is how long the connection dispatches frames and
    device messages to it after its action phase; 0 means the task finishes
    inside :meth:`run` (a control-only task). ``after_seq`` asks for the
    frames newer than that sequence number to be replayed before the live
    ones, so an action taken outside the connection (via uiautomator2) can
    still be observed from its baseline.
    """

    def __init__(self, window: float = 0.0, after_seq: int | None = None) -> None:
        if window < 0:
            raise ValueError("window must not be negative")
        self._window = window
        self._after_seq = after_seq
        self._state_lock = threading.Lock()
        self._result: TaskResult | None = None
        self._started_at = 0.0
        self._deadline = 0.0
        self._replay_truncated = False

    @property
    def window(self) -> float:
        """Seconds the connection keeps dispatching after the action phase."""
        return self._window

    @property
    def after_seq(self) -> int | None:
        """Replay frames from this sequence number on, or None for live only."""
        return self._after_seq

    @property
    def replay_truncated(self) -> bool:
        """Whether frames between ``after_seq`` and the replay buffer were already evicted."""
        return self._replay_truncated

    def observe_from(self, seq: int) -> None:
        """Set the baseline from inside ``run``: sample it before acting."""
        self._after_seq = seq

    def _before_baseline(self, seq: int) -> bool:
        """True once the task is done, or for a frame that precedes its baseline: not observed."""
        return self.done() or (self._after_seq is not None and seq < self._after_seq)

    def _note_replay_truncated(self) -> None:
        self._replay_truncated = True

    # -- lifecycle: owned by the base class ------------------------------------

    def _begin(self, now: float) -> None:
        """Start the task; called once by the connection before ``run``."""
        self._started_at = now
        self._deadline = now + self._window

    def done(self) -> bool:
        """Whether the task has a result (first-wins, thread-safe)."""
        with self._state_lock:
            return self._result is not None

    def result(self) -> TaskResult:
        """The task outcome; only valid once :meth:`done` is True."""
        with self._state_lock:
            if self._result is None:
                raise ScrcpyTaskError("task result requested before the task finished")
            return self._result

    def remaining(self, now: float) -> float:
        """Seconds left in the window (0 once it has run out)."""
        return max(0.0, self._deadline - now)

    def complete(self, outcome: TaskOutcomeType | None = None, detail: str = "", **extra: Any) -> None:
        """Finish as ``completed`` with the task's own ``outcome``."""
        self._set(TaskResult(status="completed", outcome=outcome, detail=detail, **extra))

    def cancel(self, detail: str = "") -> None:
        """Finish as ``cancelled`` (hard cap or connection closing)."""
        self._set(TaskResult(status="cancelled", outcome=None, detail=detail))

    def fail(self, error: BaseException) -> None:
        """Finish as ``failed`` (an exception escaped the action phase or a hook)."""
        self._set(TaskResult(status="failed", outcome=None, detail=f"{type(error).__name__}: {error}"))

    def _set(self, result: TaskResult) -> None:
        with self._state_lock:
            if self._result is None:  # first-wins: a later completion is ignored
                self._result = result

    # -- hooks: the concrete task's choice ---------------------------------------

    def run(self, ctx: TaskContext) -> None:
        """Action phase, called once on a worker thread. Default: nothing."""

    def on_frame(self, seq: int, frame: np.ndarray) -> None:
        """One decoded frame, dispatched from the video thread. Keep it lightweight."""

    def on_message(self, message: DeviceMessage) -> None:
        """One device message, dispatched from the control thread."""

    def on_attached(self, ctx: TaskContext) -> None:
        """The task is attached and now receives frames and messages; next, on a worker thread.

        For request/reply work: a device message that answers a request sent in
        ``run`` can arrive before the task is attached and be dropped, so such
        a request is sent here instead. Default: nothing.
        """

    def on_poll(self, now: float) -> None:
        """A clock tick from the connection while the window is open (time-driven completion)."""

    def on_window_end(self) -> None:
        """The window ran out; default completes with no verdict."""
        self.complete()

    def finalize(self) -> dict[str, Any]:
        """Heavy work after the task is done, on a worker thread. Returns ``TaskResult`` fields to merge."""
        return {}

    def elapsed_ms(self) -> int:
        """Milliseconds since the task started."""
        return int((time.monotonic() - self._started_at) * 1000)


# --- control-only tasks -------------------------------------------------------------


class WriteClipboardTask(ScrcpyTask):
    """Write text to the device clipboard (optionally pasting it into the focused field)."""

    def __init__(self, text: str, paste: bool = False) -> None:
        super().__init__()
        self._text = text
        self._paste = paste

    def run(self, ctx: TaskContext) -> None:
        ctx.set_clipboard(self._text, paste=self._paste)
        self.complete("done")


class ReadClipboardTask(ScrcpyTask):
    """Read the device clipboard: a request in the action phase, answered by a device message.

    Only one task is active per connection and the server answers requests in
    order, so the first clipboard message inside the window is the reply. The
    request is sent once the task is attached (``on_attached``): sent in
    ``run``, a fast reply would arrive before attachment and be dropped.
    """

    def __init__(self, window: float = 5.0) -> None:
        super().__init__(window=window)

    def on_attached(self, ctx: TaskContext) -> None:
        ctx.get_clipboard()

    def on_message(self, message: DeviceMessage) -> None:
        if message.is_clipboard:
            self.complete("done", text=message.text)

    def on_window_end(self) -> None:
        self.complete("done", text=None, detail="no clipboard reply within the window")
