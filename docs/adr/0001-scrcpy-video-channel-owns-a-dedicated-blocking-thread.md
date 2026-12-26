---
adr: 1
status: accepted
date: 2026-12-24
issues: [34]
specs: [scrcpy-vision-tools]
supersedes: []
superseded-by: null
implementation:
  - src/u2mcp/core/scrcpy_connection.py
  - src/u2mcp/core/scrcpy_tasks.py
---

# The scrcpy video channel owns a dedicated blocking thread; the control channel stays async

## Context

**Context**: issue #34 — fast vision + streaming control for turn-based MCP agents

**Supersedes**: the initial design where the video reader was an async task
(spawned into the background task group, per-payload `to_thread.run_sync`
decode) — that shape landed as the first increment of PR #36; this ADR
records the converged replacement.

## Decision

`ScrcpyConnection` (née `ScrcpySession`; renamed when the facade grew from a
video-screen entry point into the solidified Connection manager over all
scrcpy channels) is split **by channel, not by thread**:

- **Video channel** (bulk, self-paced H.264 stream): one dedicated native
  thread per connection, implemented as a pure-stdlib internal `_VideoChannel`
  (only `threading` + blocking sockets — it must never import anyio). It is
  the sibling of the control channel's `_ControlSender`: `ScrcpyConnection`
  owns channels, and each bulk-stream channel is a socket-owning blocking
  thread (terminal handshake, self-pacing loop, dispatch to the matching
  task hook, shared close/shutdown discipline). The channel owns the entire
  video socket lifecycle, including the video-side handshake (dummy byte,
  64B device name, 12B codec meta) and the decode loop (PyAV). Its external
  face is a small synchronous internal interface (`snapshot()`, `seq()`,
  `error`, `is_running`, `submit_task`). It never appears in `__all__`;
  tools only ever see the async façade. A future `_AudioChannel` follows
  the same template; a shared channel base class is deliberately NOT
  extracted until the second channel exists (audio is a constant-rate
  stream — its idle model and framing differ from video's change-only
  emission, so early abstraction would guess wrong).
- **Control channel** (discrete, latency-sensitive tap/key/power): one
  bounded-blocking socket behind a thread-safe `_ControlSender` — a single
  `threading.Lock` serializes the async façade's sends (via `to_thread`)
  and task `run(ctx)` sends onto the same wire. **Not** routed through a
  channel command queue (the control socket is not a channel-owned resource; queueing
  adds a GIL-contingent wakeup-latency tail and a result-propagation protocol
  for zero capability).

The thread→async bridge is deliberately primitive: the worker publishes
`(frame_seq, latest_bgr)` under a lock (the façade's `wait_for_frame` polls
the seq cheaply and copies once on a hit), and everything that *consumes*
the decoded stream is a `ScrcpyTask` dispatched frames straight from the
decode loop — zero copy, nothing skipped while the task is active. No
`MemoryObjectStream` (its `send` is async and unusable from a plain thread).

Discipline: (1) `close()`/`stop()` never close the video fd from another
thread — on Windows that is undefined behavior against a blocking `recv`;
they `shutdown(SHUT_RDWR)` and the worker thread closes its own socket.
(2) The `CodecContext` is touched only by the worker thread. (3) The async
façade never touches the video socket directly.

## Considered options

- **Async reader task + per-payload `to_thread` decode** (PR #35 as-shipped):
  correct but more moving parts — a queue to pace stream vs. decode, limiter
  contention, and cancellation semantics (`to_thread` cannot cancel an
  in-flight decode). Merging recv and decode into one loop makes TCP
  backpressure itself the queue and socket `shutdown()` the cancellation.
- **A separate worker process for decode**: rejected. Returning decoded
  1080p BGR frames ≈ 6 MB × 30 fps ≈ 180 MB/s of IPC unless the whole
  sampler + WebP pipeline also moves into the process (disproportionate for
  1.5–2s observation windows); `multiprocessing` under PyInstaller on Windows
  (spawn) is a known pain with seconds-scale cold start; and PyAV's
  `decode` / `to_ndarray` already release the GIL, so threads scale across
  devices. H.264 decoder statefulness (reference frames) also forbids
  pausing or handing off decode mid-stream. If a real bottleneck ever shows
  up (4K/60fps), the fix is PyAV's `thread_count`, not processization.
- **Push-based frame stream to async consumers**: rejected in favor of the
  polling bridge — see above; polling at 5ms granularity loses nothing
  against a 33ms frame interval and keeps the worker free of anyio.

## Consequences

- The whole video path (handshake, framing, decode, error reporting) is
  synchronously testable: a test feeds bytes to a socketpair and asserts on
  `snapshot()` — no event loop, no coroutine timing.
- Decode pacing needs no explicit drop policy: a slow decoder simply reads
  slower and the server is backpressured by TCP.
- Capacity headroom is measured, not assumed: PR 2 adds a `slow`-marked
  benchmark (synthetic/replayed 1080p H.264) recording per-frame decode time
  and GIL occupancy (estimates: 10–25% of one core at 30 fps, <1% GIL).
  Idle sessions cost near zero — scrcpy's encoder only emits frames when the
  screen content changes — so idle-timeout teardown (PR 3) is resource
  hygiene, not a CPU lever.
