---
adr: 1
status: accepted
date: 2026-12-26
issues: [34]
specs: [scrcpy-vision-tools]
supersedes: []
superseded-by: null
implementation:
  - src/u2mcp/core/scrcpy_connection.py
  - src/u2mcp/core/scrcpy_tasks.py
  - src/u2mcp/core/video_tasks.py
---

# The scrcpy connection runtime model

## Context

Issue #34 asks for low-latency vision and control for turn-based agents: an
agent acts, then observes a short window of screen changes. Screenshots over
uiautomator2 are slow, so the server keeps one scrcpy-server attachment per
device and runs every vision job on it.

Three physical facts shape the model:

- **The stream is not a clock.** scrcpy's encoder emits a frame only when
  the screen content changes. A still screen produces no frames at all.
- **H.264 decoding is stateful and continuous.** Reference frames cannot be
  paused, split per job, or handed to another thread.
- **Most actions are outside the connection.** Taps, swipes, and text input
  keep going through uiautomator2; the connection observes their effects.
  The connection itself only injects taps, key codes, and screen power.

The protocol facts in the last section were measured against
scrcpy-server v3.1 on an Android 16 emulator, not read off documentation.

## Decision

### One long-lived connection per device

`ScrcpyConnection` is created on first use and closed only by an explicit
close, a device disconnect, or process exit. There is no idle timeout and no
per-call setup. A job on one device is serialized behind any job already
running on that device.

### Channels: split by channel, not by thread

The connection owns two channels. Each channel is a socket owned by exactly
one thread, which runs a terminal handshake and then a loop, dispatching
inbound data to the active job's matching hook, and which is the only code
that closes its own socket.

```mermaid
flowchart TB
    subgraph tools["MCP tools"]
        T["vision tools: action + observe"]
    end
    subgraph facade["ScrcpyConnection (async facade)"]
        R["run_task: run, attach, await window (on_poll), finalize"]
    end
    subgraph channels["Channels: one socket-owning thread each"]
        V["video thread: recv, decode, dispatch on_frame"]
        C["control thread: recv loop, dispatch on_message"]
        S["control sender: direct write under one lock"]
    end
    subgraph job["ScrcpyTask: lifecycle owned by the base class"]
        K["run / on_frame / on_message / finalize"]
    end
    T --> R
    R --> S
    V -->|"decoded frame"| K
    C -->|"device message"| K
    S -.->|"same socket"| C
```

- **Video channel.** A pure-stdlib thread (`threading` and blocking sockets
  only; it never imports anyio). It performs the video-side handshake, then
  a self-pacing receive/decode loop. A slow decoder reads more slowly and
  the server is backpressured by TCP, so there is no queue and no drop
  policy. Its face to the rest of the code is small and synchronous: the
  latest frame and its sequence number, the active job, and start/stop.
- **Control channel.** A thread owning the control socket runs a receive
  loop and hands each device message to the active job's `on_message`.
  Outbound messages are written directly under one lock shared by every
  sender, so the facade and a job's `run` can never interleave bytes.
  `clipboard_autosync` is disabled so the server only answers explicit
  requests; a message that arrives while no job is active is dropped.

Disciplines:

1. `stop()` never closes a socket another thread is blocked receiving on.
   It sets a flag and calls `shutdown()`; the owning thread closes the fd.
   (Closing it from another thread is undefined behavior on Windows.)
2. The `CodecContext` is touched only by the video thread, created with
   `thread_count=1` so that several devices decoding at once do not each
   claim every core.
3. The async facade never touches either socket. Blocking work reaches it
   through `to_thread`.

### Jobs: a thin task base class that owns only the lifecycle

A job is one unit of work on the connection, expressed as a `ScrcpyTask`
subclass. The base class owns exactly one thing: the lifecycle state machine.
`complete(result)`, `cancel()`, and `fail(error)` are first-wins under a
single lock, so completion from two threads cannot overwrite itself.
Subclasses never touch the state directly and never override `finished()`.

Everything else is the concrete type's choice, through optional hooks:

| Hook | Runs on | Purpose |
|---|---|---|
| `run(ctx)` | a worker thread | the action phase: send control messages, sample the baseline |
| `on_attached(ctx)` | a worker thread | the job is attached and receives messages; a request that expects a reply is sent here |
| `on_frame(seq, frame)` | the video thread | per-frame decisions; must stay lightweight |
| `on_message(msg)` | the control thread | device messages, such as a clipboard reply |
| `on_poll(now)` | the event loop thread | time-driven completion while the window is open; must not block |
| `on_window_end()` | the event loop thread | the window ran out |
| `finalize()` | a worker thread | heavy work on the few selected frames: encode, persist, prune |

The base class knows one parameter: the window length. A window of 0 means
the job finishes inside `run` (a control-only job). There are no
combinators and no action callbacks; how a job combines an action with an
observation is decided by its own class.

A job becomes the active one only after its action phase, so that replayed
frames cannot overtake the baseline it samples in `run`. A device message
that answers a request sent in `run` can therefore arrive before the job is
attached and be dropped; such a request belongs in `on_attached`.

### Windows are driven by time

A window has a deadline on the monotonic clock, counted from the moment
the job is submitted, so the action phase runs inside the window. Every
frame that arrives before the deadline is dispatched to the job; when the
deadline passes the job completes normally, whether or not any frame
arrived. Consequences:

- A screenshot is the latest decoded frame, with no wait. If no frame has
  been decoded yet, it waits for the first one.
- "The screen has settled" means no change frame for N milliseconds.
- The facade owns the clock: it awaits the window and then completes the
  job. Once the job is done, the channel threads skip it, so no timer is
  needed on any channel thread.

### Frames since a baseline are replayed

Actions may come from uiautomator2, outside the connection, so the effect of
an action can arrive before the observing job is submitted. The video thread
keeps the last 16 decoded frames in a ring buffer. A job submitted with
`after_seq` is fed the buffered frames from that sequence on, oldest first,
then live frames; the frame at `after_seq` is the baseline it compares
against. If the baseline or any newer frame has already been evicted, the
job is told `replay_truncated` instead of silently missing frames. Observation is
therefore the same path for a pure observation, a scrcpy action, and a
uiautomator2 action.

### Results have two layers

- `status`: `completed` (the goal was reached, or the window ran out),
  `cancelled` (a hard cap or the connection closing interrupted the job),
  `failed` (the action phase raised).
- `outcome`: the job's own verdict, such as `changed`, `no_change`,
  `settled`, or `blocked_secure_screen`.

Both are `Literal` aliases in `src/u2mcp/typing.py`. A status is never
rewritten after the fact. `cancelled` and `failed` stay distinct because a
cancelled action may already have been sent.

### Failures are never retried

If the device goes away while a job runs, in its action phase or in its
window, the call raises with the fact that the action was sent and its
result is unknown; no result is reported for that job. The connection is
marked dead, and the next call rebuilds it. A job is never retried
automatically: replaying a tap could turn it into a double tap.

## Verified protocol facts

These were measured against scrcpy-server v3.1 and are part of this
decision because the code depends on each one.

- `scid` is parsed as a signed hexadecimal integer: it is passed in hex and
  kept below 2^31.
- `send_dummy_byte` applies to the video socket only: the server sends one
  zero byte to the client, before the 64-byte device meta and the 12-byte
  codec meta. The control socket carries no dummy byte in either direction.
- The server accepts the video socket, then the control socket, and starts
  the encoder only after both are connected.
- With `cleanup=true` the server deletes its own jar when it exits, so the
  jar is pushed on every start.
- The connect deadline covers the handshake only. The receive loop has no
  deadline; applying one kills a quiet connection when it expires.
- The stream runs at the device's native resolution (`max_size=0`), so that
  coordinates an agent reads off a frame match what it injects. The video
  dimensions are those of the connection's start.

## Considered options

- **Async reader task with per-payload `to_thread` decode.** More moving
  parts: a queue to pace stream against decode, limiter contention, and a
  decode that cannot be cancelled once started. One blocking loop makes TCP
  backpressure the queue and socket `shutdown()` the cancellation.
- **A worker process for decoding.** Returning decoded frames would move
  about 180 MB/s per 1080p30 stream across the process boundary, and
  `multiprocessing` under PyInstaller on Windows has a seconds-scale cold
  start. PyAV's decode already releases the GIL.
- **A push-based frame stream to async consumers** (`MemoryObjectStream`).
  Its `send` is async and unusable from a plain thread.
- **Routing control sends through the channel thread's queue.** Adds a
  queue wakeup and an error-propagation protocol for a latency-sensitive
  path that a shared lock already serializes.
- **A one-way control sender** (the earlier shape). Leaves no way to
  receive a clipboard reply, and a second socket-owning receive loop is the
  same channel template anyway.
- **A per-call connection, or an idle timeout.** Each call would pay the
  connect cost again (about half a second measured), and a timer adds a
  race between teardown and the next call. An idle connection costs one
  server process and no CPU.
- **Frame-driven windows and frame-count settle probes.** Impossible on a
  still screen, where no frames arrive.
- **A shared channel base class.** Deliberately not extracted. The template
  is a set of rules; abstraction can wait for a channel that proves the
  duplication.
- **A richer job abstraction**: `run(action, window, observer)` builders,
  a full event-driven state machine with effects, or middleware for
  baseline sampling and persistence. Deferred. There are single-digit job
  types and one active job per device; the base class should guarantee
  exactly the invariant that is easy to get wrong (first-wins completion)
  and leave the rest to the concrete type.
- **Skipping decoding while idle** (drop payloads until the next keyframe).
  Deferred until a measured decode duty cycle justifies the resync logic.

## Consequences

- The whole video and control path is synchronously testable: a test feeds
  bytes to a socketpair and asserts on frames and dispatched messages, with
  no event loop. Job classes are tested by feeding synthetic frames and
  messages.
- Protocol facts cannot be established by unit tests written from the same
  assumption. The repository keeps `device`-marked integration tests that
  connect, receive frames, observe a tap, outlive the connect deadline, and
  read the clipboard; they run locally against a device or emulator, not in
  CI.
- Heavy work is off the channel threads by construction. A job that encodes
  in `on_frame` stalls decoding for the whole connection; TCP backpressure
  prevents loss but distorts frame timing, so that rule is part of the hook
  contract. The budget is real, not stylistic: change detection on a native
  1080x2400 frame costs about 45 ms per frame (measured), which lets a 30 fps
  stream outrun the decoder and makes a 1.5 s window observe only the first
  quarter second. On a frame shrunk to 320 px it costs a few milliseconds,
  so detection and the black-screen check run on the shrunk frame.
- `on_message` only matters inside a job window. There is no connection-level
  subscription to device messages.
- New capabilities that fit the channel mix (video, control, device
  messages) are new job classes; the connection does not change. Capabilities
  that need a new channel, such as audio, are a new decision.
