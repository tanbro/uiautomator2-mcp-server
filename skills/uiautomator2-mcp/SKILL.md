---
name: uiautomator2-mcp
description: How to drive Android devices through the uiautomator2-mcp-server MCP tools — connect and init a device, locate elements via dump_hierarchy + XPath instead of raw coordinates, verify actions with screenshots, and troubleshoot ADB/device failures. Use whenever the user asks to operate, test, or inspect an Android device or app (click, swipe, input text, install/launch apps, capture screenshots, UI automation), and the uiautomator2-mcp-server tools are available — even if they don't name the server.
---

# Driving Android devices with uiautomator2-mcp-server

These tools control a real Android device. They are exposed by the
uiautomator2-mcp-server MCP server, whose CLI is `u2mcp` (host-side
diagnostics: `u2mcp doctor`). Every tool takes a `serial` parameter
identifying the target device; get valid values from `device_list` and pass one
through every call in the session.

## The core loop

Every interaction follows the same loop. Do not skip the verify step.

1. **Connect** — `device_list`, pick a serial, `connect`, then `init` once per
   device (installs the uiautomator2 agent; required before UI and element
   operations, not before `shell_command` or app management).
2. **Look** — `screenshot` (image) or `dump_hierarchy` (XML) to see the current
   screen. This is how you find out what is actually there; never guess.
3. **Act** — one tool call: `xpath_click`, `xpath_set_text`, `swipe`, `press_key`, …
4. **Verify** — `xpath_exists` with a short timeout, or take a fresh `screenshot`
   and look at it. If the screen did not change the way you intended, stop and
   re-dump before acting again.

An act-act-act sequence without looking in between is how agents end up tapping
dead coordinates after a dialog or keyboard appeared. Break the pattern: after
any action that can change the screen, look again.

## Locate by XPath, not coordinates

Coordinates break the moment layout shifts (rotation, keyboard, different device).
Prefer the `xpath_*` family, which waits for the element:

- `xpath_wait_appear` before interacting with anything the action just opened.
- `xpath_click` / `xpath_set_text` / `xpath_get_text` / `xpath_get_info` — the
  workhorses. `xpath_get_info` returns text, bounds, `clickable` and more in one
  call; use it when deciding *how* to interact.
- To build the XPath: `dump_hierarchy`, read the XML, and anchor on stable
  attributes (`text`, `resource-id`, `content-desc`) rather than class + index.
  `//*[@resource-id='com.example:id/submit']` beats
  `//android.widget.Button[3]` on every device but one.

Raw-coordinate tools (`click`, `swipe`, `drag`) are for canvases and games —
things with no view hierarchy. When you must use them, take the coordinates from
`xpath_get_bounds` or `window_size` on the *current* screen, not from a
previous dump.

## Waiting is your job

UI transitions are asynchronous. After `app_start`, an in-app navigation, or any
action that opens a dialog:

- Wait for a landmark: `xpath_wait_appear` on an element that only exists on the
  target screen, or `activity_wait_appear` / `app_wait` for app-level waits.
- `xpath_exists` answers "is it there *now*" with no waiting — use it for
  assertions, not for synchronization.
- `delay` is the last resort; prefer waiting on a concrete element.

## Verify with screenshots

The screenshot is ground truth. After a multi-step flow (login, form submit,
settings change), take a `screenshot` and actually inspect the image before
declaring success — an assertion on an XPath you chose earlier can pass while the
screen shows an error dialog on top. `save_screenshot` / `save_dump_hierarchy`
write to files when the user wants the artifact rather than the answer.

For scrolled content: `xpath_scroll_to` finds and scrolls to a target (`up`
scrolls forward toward newer content — check its semantics before assuming);
`xpath_swipe` / `xpath_scroll` for manual exploration; `get_toast` right after
an action when the app confirms via toast.

## Text input

`xpath_set_text` and `set_focused_text` write directly without IME gymnastics;
they work with non-ASCII input. `send_text` goes through the IME. If the
on-screen keyboard covers the target, `hide_keyboard` first, or re-dump — the
keyboard changes the hierarchy, so XPaths taken from the pre-keyboard dump go
stale.

## Tool map

| Task | Tools |
|---|---|
| Discovery | `device_list`, `connect`, `init`, `info`, `window_size`, `get_orientation` |
| Inspect screen | `screenshot`, `dump_hierarchy`, `xpath_get_info`, `xpath_get_text`, `xpath_get_attrib`, `xpath_get_bounds` |
| Interact | `xpath_click`, `xpath_set_text`, `xpath_long_press`, `xpath_swipe`, `xpath_scroll`, `xpath_scroll_to`, `press_key`, `click`, `swipe`, `drag` |
| Wait/assert | `xpath_wait_appear`, `xpath_wait_gone`, `xpath_exists`, `activity_wait_appear`, `app_wait`, `delay` |
| Apps | `app_start`, `app_stop`, `app_install`, `app_list`, `app_current`, `app_info`, `app_clear` |
| Input | `set_focused_text`, `send_text`, `clear_text`, `hide_keyboard`, `read_clipboard`, `write_clipboard` |
| Capture | `save_screenshot`, `save_dump_hierarchy`, `xpath_screenshot`, `screen_record_start`/`stop`, `start_scrcpy` |
| System | `screen_on`, `screen_off`, `unlock`, `set_orientation`, `open_notification`, `shell_command`, `get_toast` |

When things fail, work through [references/troubleshooting.md](references/troubleshooting.md)
before retrying blindly. For recurring scenario shapes (login flows, list
scroll-and-search, form filling), see [references/recipes.md](references/recipes.md).
