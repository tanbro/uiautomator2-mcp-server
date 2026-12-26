---
adr: 2
status: proposed
date: 2026-12-25
issues: [34]
specs: [scrcpy-vision-tools]
supersedes: []
superseded-by: null
implementation: []
---

# The task lifecycle is owned by the base class; observation windows are results, not exceptions

## Context

**Context**: issue #34, follow-up to ADR-0001. A design review of
`ScrcpyConnection.run_task` / `ScrcpyTask` (PR 2 shape) surfaced four
lifecycle defects and a decoder default worth fixing before the vision
tool layer (PR 3) wires into them. To be implemented in PR 3, after PR #36
merges.

## Problem

In the PR 2 shape, one `ScrcpyTask` object is touched by three execution
contexts — the event loop (`fail()` on `run()` exception, `expire()` on
facade timeout), the video thread (`_finish()` from `on_frame`), and an
anyio worker thread (`run(ctx)`) — with no single owner of the lifecycle:

1. **Unguarded completion.** `_finish` checks `Event.is_set()` then assigns,
   lock-free; concurrent completion from two threads is last-writer-wins
   while the code implies first-wins.
2. **Scattered completion logic.** Completion is decided in
   `_VideoChannel._dispatch` (`finished() or expired()`), subclasses must
   both call `_finish` *and* override `finished()` (all three current
   subclasses repeat `self._done.is_set()`; forgetting it silently relies on
   the facade's `finally cancel_task()` bail-out).
3. **Three competing timeout semantics.** The facade's wall-clock timeout
   raises `TimeoutError`; the task's internal deadline produces an `expired`
   result; `ObserveTask.result()` then rewrites `expired` into `completed`
   — which never runs when the facade timeout fires first. Callers cannot
   predict which semantics they get.
4. **Facade commands bypass task serialization.** `tap()` / `press_key()` /
   `set_screen_power()` / `wait_for_frame()` are imperative façade methods
   that do not take `_task_lock`, so a tap can interleave with an active
   task's control sends; the wire lock only guarantees one message isn't
   torn, not that a multi-message sequence is atomic. A tap's baseline is
   sampled outside any task, so a follow-up `run_task(ObserveTask(baseline))`
   misses frames in the gap between the two calls.

Additionally, PyAV's `CodecContext` defaults `thread_count=0` (all cores of
slice threading); with multiple devices each decoder believes it owns the
whole machine.

## Decision

1. **The base class owns the lifecycle.** `ScrcpyTask` encapsulates the
   done/expire state machine behind a single lock (first-wins is actually
   guaranteed, not implied). Subclasses provide `complete(result)` /
   `fail(error)` / `expire()` and never touch `_done`, never override
   `finished()` — `finished()` *is* the done event. Dispatch in
   `_VideoChannel._dispatch` consults only the base-class state.
2. **An observation window expiring is a normal result.** A task declares
   its own window (e.g. `ObserveTask(window_s)`); expiry produces a
   `TaskResult` with an explicit status (the project's `Literal` alias
   convention in `typing.py`, not free-form strings). The facade's
   `run_task(timeout)` is a hard cancellation cap only — it produces
   `cancelled`, distinct from `expired` and from `completed`. No rewriting
   of statuses after the fact.
3. **`on_frame` has a time budget; heavy work moves out.** The video
   thread's dispatch hook is for lightweight decisions only (test, keep a
   reference). WebP encode + persist + LRU prune happen after the task
   finishes, on a `to_thread` worker, for the few selected frames only.
   The budget goes into the channel-template contract (extends ADR-0001).
4. **The façade keeps one semantic entry point.** Imperative commands fold
   into `TaskContext` (`ctx.tap(...) -> baseline`) so action + observation
   happen inside one task under one `_task_lock` — baseline sampling
   happens before the control send, inside the same task, closing the
   baseline gap structurally instead of by caller discipline.
   `send_control` / `wait_for_frame` become façade-internal.
5. **`CodecContext.thread_count = 1`** set before the first decode (it is
   immutable after open). Cross-device parallelism comes from per-device
   threads × nogil native decode; FFmpeg-internal slice threading only
   oversubscribes cores when several devices decode concurrently.

## Considered options

- **Full event-driven state machine** (`on_event -> Iterable[Effect]`,
  Tick injection at recv-slice points, effects executed by the runtime,
  socketpair wakeup replacing the 5 ms polls): deferred. It dissolves the
  cross-thread races elegantly, but this project is turn-based, low
  frequency, single active task, with single-digit task types — the 5 ms
  polls cost ~600 wakeups per multi-second task, i.e. nothing. Revisit only
  if multi-observer concurrent dispatch becomes a real use case.
- **DRAIN/LIVE decode gating** (idle connections drop payloads without
  decoding, resume on next keyframe) or stop-reading backpressure: deferred
  pending measurement. The connection exists only during vision tool calls;
  scrcpy emits nothing on a static screen, so "idle decode" is nearly
  free already. Measure the decode duty cycle before adding resync logic.
- **Per-connection or per-task dedicated threads for long `run()`**:
  rejected for now. `run()` is contractually short (encode and send
  control); waiting belongs in `on_frame` / the done event. The anyio
  worker pool reuses threads, so there is no creation cost to avoid.
- **Middleware/pipeline frameworks** for baseline sampling, black-screen
  guard, persistence: rejected — those are two runtime responsibilities,
  not a framework. Compose in code (the tool layer picks action+observe /
  pure-observe / pure-action by combining primitives), per the repo's
  no-premature-abstraction stance (cf. ADR-0001 on not extracting a channel
  base class).

## Consequences

- `ScrcpyTask` subclasses get simpler (no `finished()` override, no
  `_finish` calls); task tests assert on `complete()`-produced state fed
  synthetic frames, unchanged.
- `run_task`'s return type gains a discriminated status
  (`completed | expired | cancelled | failed`); vision tools serialize it
  directly in PR 3.
- The PR 2 implementation (as reviewed in PR #36) carries the known races
  and timeout ambiguity; this ADR is the accepted fix list for PR 3, to be
  applied before wiring `tools/vision_tools.py`.
- The channel-template contract in ADR-0001 grows one clause: dispatch
  hooks must be O(budget) — a violating hook stalls decode for the whole
  connection (TCP backpressure prevents loss but distorts frame timing).
