# Recipes

Scenario shapes for uiautomator2-mcp-server. Each is a pattern, not a script —
fill in app-specific XPaths from a fresh `dump_hierarchy`.

## Launch and confirm an app opened

1. `app_start` with the package name (find it via `app_list` if unsure).
2. `app_wait` or `activity_wait_appear` for the target activity.
3. `xpath_wait_appear` on a landmark element (a title, a nav item) from a dump
   of that screen — `app_wait` only tells you the process is up, not that the
   UI finished loading.
4. `screenshot` to confirm visually before proceeding.

## Find and tap a list item by its text

1. `dump_hierarchy`; find the item element and a stable anchor (`text` or
   `resource-id`).
2. `xpath_click` with `//*[@resource-id='…/title' and @text='Expected label']`.
3. `xpath_wait_appear` on something unique to the detail screen.

If the item may be below the fold, `xpath_scroll_to` first — it scrolls until
the element is on screen, then interact.

## Scroll-and-search a long list

1. `dump_hierarchy`, look for the target text.
2. Not present → `xpath_scroll` (or `swipe_up`), `delay` briefly for the list to
   settle, dump again, repeat.
3. Prefer `xpath_scroll_to` with the element's XPath when the list is
   deterministic — it replaces the whole loop.
4. Guard the loop: after N scrolls without a hit, stop and screenshot instead of
   scrolling forever. The target may not exist.

## Fill and submit a form

1. `dump_hierarchy` once to map all fields and their XPaths.
2. For each field: `xpath_set_text` (writes directly, handles Unicode). Only
   fall back to `click` + `send_text` when the field specifically needs IME
   events (e.g. autocomplete popups).
3. Do **not** submit yet: re-dump and check each field's text with
   `xpath_get_text`. Fields silently clear when the keyboard or a validation
   pass interferes.
4. `xpath_click` the submit control; `xpath_wait_appear` on the success
   indicator (or `get_toast` right after, if the app confirms by toast).

## Login flow

1. `app_start`; wait for a login-screen landmark.
2. Fill credentials per the form recipe.
3. Submit; wait for a post-login landmark, and *also* check for an error
   element (`xpath_exists` with a short timeout on the error text/banner).
   Which one appeared decides the next step — don't assume success.

## Verify a setting toggled

1. Navigate to the screen, dump, `xpath_get_info` on the toggle to read its
   checked state (`checked="true"` in the hierarchy).
2. `xpath_click` it.
3. Re-dump and re-read the same attribute. State attributes in the hierarchy
   are more reliable than screenshotting a switch graphic.

## Capture evidence for a report

1. `save_screenshot` at each checkpoint with descriptive filenames.
2. `save_dump_hierarchy` alongside when the user may need to re-derive XPaths
   later.
3. For flows with timing, `screen_record_start` before, `screen_record_stop`
   after instead of many stills.
