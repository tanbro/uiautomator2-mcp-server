# Troubleshooting decision tree

Work top-down: most failures die in the environment layers; the MCP/agent
layer comes last. The tree's job is to tell you *which layer* is broken — how
to fix each layer is standard Android/ADB knowledge you already have (or can
search for), so this file only localizes. Retry only after you changed
something — identical retries of a failing call just burn time.

## 1. Physical connection

Symptom: `device_list` is empty but the phone charges. Many USB cables are
charge-only and carry no data; hubs and front-panel ports are also flaky.
Localize with `adb devices`: nothing listed at all → cable/port or phone
settings (layer 2).

## 2. Phone configuration

Symptom visible in `adb devices` output:
- `unauthorized` → the phone's debugging authorization prompt was never
  accepted; that is a phone-side fix.
- Listed but UI tools still fail → go to layer 4.
- Vendor ROMs (MIUI and similar) gate input injection behind extra switches —
  suspect this when clicks silently do nothing on a specific vendor's device.

## 3. ADB layer

`adb` missing from PATH, or the server unhealthy (stale state after an
upgrade) are host-side problems with standard fixes. A custom adb path can be
set via the `ADBUTILS_ADB_PATH` environment variable — the one knob specific
to this project.

## 4. uiautomator2 agent layer

Signature: `shell_command` works but UI/element tools fail on every call →
this layer, not ADB. Run `init` to install the agent (required once per
device before UI/element operations); if it stays broken, `purge` then
`init`.

## 5. Tool-level failures

### A tool the skill mentions does not exist

The server may have been started with tool filtering (`--include-tags` /
`--exclude-tags` / `--include-tools` / `--exclude-tools`, or the config-file
equivalents). Run `u2mcp tags` / `u2mcp tools` on the host to see what is
actually exposed; a missing tool is a startup-configuration fix, not a device
problem. Adapt the workflow to the tools that *are* available rather than
retrying the absent one.

### `xpath_wait_appear` / `xpath_click` times out

1. **Re-dump and read.** Most common cause: the XPath was built from a stale
   dump. The screen moved (dialog, keyboard, different tab) or the attribute
   changed (`text` is localized, `resource-id` is not).
2. Anchor on `resource-id` or `content-desc`, not visible text.
3. Elements inside a `WebView` may not appear in the hierarchy at all; look
   for the native container instead.
4. Slow screen? Raise `xpath_wait_appear`'s timeout rather than looping
   `xpath_exists`.

### Click seems to do nothing

1. Screenshot. Something is on top: a dialog, an overlay, the keyboard.
2. Element was `clickable="false"`? Check `xpath_get_info`; you may need to
   tap its parent container or a different control.
3. Keyboard covering the target → `hide_keyboard`, re-dump, retry.

### Text input behaves oddly

- Non-ASCII text garbled or dropped with `send_text` → use `set_focused_text`
  or `xpath_set_text` (they bypass the IME).
- Field empty after typing → re-dump and `xpath_get_text` the field; if empty,
  the field lost focus mid-input: click the field, then `set_focused_text`.

### Toast didn't show up in `get_toast`

Call `get_toast` immediately after the triggering action, and `reset_toast`
before an action whose toast you'll assert on — toasts are transient and
cached, so you may be reading a previous one.

### Screen seems frozen

1. `screenshot` — screen off or locked? `screen_on` / `unlock`.
2. `app_current` — app crashed to launcher? Restart with `app_start`.
3. `shell_command` works but UI tools don't → layer 4: `init` again.

## Escalation

When unsure which layer is broken, run `u2mcp doctor` on the host
(`-v` verbose, `-c device` to scope). It walks environment → ADB → device
connectivity → agent → tool registration and names the broken layer.
