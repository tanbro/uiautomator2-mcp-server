# uiautomator2-mcp-server

An MCP (Model Context Protocol) server that exposes Android device automation (via uiautomator2) as MCP tools, built on **fastmcp**.

This file is for AI agents working on this repository. Read `README.md` and [CONTRIBUTING.md](CONTRIBUTING.md) as a human contributor would — README covers what the server is and how it is used, CONTRIBUTING holds the coding standards, project structure, commands, and release process. None of that is repeated here; the sections below only cover what an agent needs beyond them.

## Before You Run Checks

CI runs the static checks first and the tests only if they pass, so use the same order before claiming a change is green: pre-commit, `mypy`, `pyright`, then `pytest`. The commands are in [Linting, Formatting, and Type Checking](CONTRIBUTING.md#linting-formatting-and-type-checking) and [Running Tests](CONTRIBUTING.md#running-tests).

## Read Before You Change

| You are about to… | Read first |
|---|---|
| edit any Python | [CONTRIBUTING.md](CONTRIBUTING.md) — style rules, testing rules, and the Tool Function Design Principles for `tools/` |
| edit a module, and an ADR or spec names it | that ADR / spec (search `docs/` for the module name) |
| change the shape of `core/`, the scrcpy connection, or the tool surface | [docs/adr/](docs/adr/README.md) — the active decisions |
| pick up multi-PR work | [docs/specs/](docs/specs/README.md) — the plan and its delivery status |
| add or change a tool | the companion skill, `skills/uiautomator2-mcp/SKILL.md` |
| create a branch or open a PR | [Branching Model](CONTRIBUTING.md#branching-model) — PRs target `main`; `develop` is used only inside a release window, for next-release work; do not stack PRs on other feature branches |

## Keeping Docs in Sync

Do these in the same commit or PR as the code change. The full table is in [docs/README.md](docs/README.md#keeping-docs-in-sync). ADR and spec front matter, numbering, and cross-references are validated by the `check-design-docs` pre-commit hook (`tools/check_design_docs.py`) — fix what it reports instead of guessing at the format.

- **Rename / move / split a module** that an ADR's `Implementation` or a spec's delivery plan lists → update that path.
- **Code change that contradicts an accepted ADR** → stop and say so; propose a new ADR (`proposed`) instead of editing the accepted one. Flip the old one to `superseded by ADR-NNNN` when the new one is accepted. Never rewrite the body of an accepted ADR.
- **Code and an accepted ADR disagree, and no ADR explains why** → report the drift to the user; do not fix either side on your own.
- **Landed a PR from an `active` spec** → update the delivery-plan status. Deviated from the plan → edit the spec and append a change-log line.
- **Last PR of a spec merged** → set `done (YYYY-MM-DD)`. Do not delete or rename spec files.
- **Added a tool, or changed its name, parameters, semantics, or tags** → update `skills/uiautomator2-mcp`, the tool docs in `README.md` and `README.zh-CN.md`, and `CHANGELOG.md`.
- **A decision is hard to reverse and surprising without context, and no ADR covers it** → offer to write one. Use this repository's format from [docs/adr/README.md](docs/adr/README.md) — including its YAML front matter — even when a skill suggests a different ADR template.

## Skills

Only `skills/uiautomator2-mcp/` is a norm: it ships with the server and must stay accurate when tools change. `android-ui-test`, `douyin-search`, and `release-manager` are examples and maintainer tooling — do not treat them as standards or extend them unless asked.

## CI and Release

Details are in the [Release Process](CONTRIBUTING.md#release-process). The one thing not to break: never rename or move `.github/workflows/release.yml`, because the PyPI trusted publisher is bound to that filename.

## Environment Variables (developer-facing)

- `ADBUTILS_ADB_PATH` - Custom path to ADB executable
- `SCRCPY` - Custom path to scrcpy executable for screen mirroring

## Device Pitfalls (integration tests)

- Device shows "unauthorized": re-authorize USB debugging (`adb devices` to verify).
- Device operations fail: run the `init` tool first to set up uiautomator2 on the device.
- Stale device state: `adb kill-server && adb start-server`.
- ADB/scrcpy not found: `adbutils` wheels bundle `adb` on common platforms; otherwise install Android Platform Tools or set the variables above. ADB check at startup can be bypassed with `u2mcp stdio --no-check-adb`.
