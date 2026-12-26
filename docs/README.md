# Documentation

This directory holds the project's written knowledge. The table says what goes where and who it is for; the rules for keeping it accurate follow.

| Location | Content | Audience |
|---|---|---|
| `README.md` / `README.zh-CN.md` | How to install, configure, and use the server | Users (agents read it too) |
| [`docs/mcp-clients.md`](mcp-clients.md) | Connecting MCP clients; installing the companion skill | Users, agents |
| [`skills/uiautomator2-mcp/`](../skills/uiautomator2-mcp/SKILL.md) | Companion agent skill: how to drive devices through these tools | Agents (it is loaded by them) |
| [`CODE_OF_CONDUCT.md`](../CODE_OF_CONDUCT.md) | Community conduct | Contributors |
| [`CONTRIBUTING.md`](../CONTRIBUTING.md) | Coding standards, tool design principles, testing rules, dev workflow | Contributors, agents |
| [`AGENTS.md`](../AGENTS.md) | Procedure for AI agents: what to read before a change, what to update after | AI agents only |
| [`docs/adr/`](adr/README.md) | Architecture Decision Records — irreversible decisions and their trade-offs | Contributors, agents |
| [`docs/specs/`](specs/README.md) | Implementation plans for multi-PR work | Contributors, agents |

Audience rule:

- `README.md` is for users only. Do not add developer content to it.
- Anything a human contributor must know belongs in a human document (`CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `docs/`). Agents read `README.md` and `CONTRIBUTING.md` just like contributors do.
- `AGENTS.md` carries only what an agent needs beyond those: what to read before a change, in which order to run checks, what to synchronize, and agent-specific pitfalls. It links to the norm instead of restating it.
- Facts about one person's machine do not belong in the repository at all.

## Design records

- A decision that is hard to reverse and surprising without context becomes an [ADR](adr/README.md). ADRs are immutable once accepted; change them by writing a new one.
- Work that spans several PRs gets a [spec](specs/README.md). Specs are living documents until the work is `done`, and are kept afterwards as the record of how the change landed.
- The conventions live in each directory's README (`adr/README.md`, `specs/README.md`). This file and `AGENTS.md` only point at them.

## Keeping docs in sync

| When you… | Then… |
|---|---|
| change code that is *consistent* with an accepted ADR | nothing — the ADR still describes it |
| rename, move, or split a module listed in an ADR's **Implementation** or a spec's delivery plan | update that path in the same commit |
| change code so that it *contradicts* an accepted ADR | write a new ADR (`proposed`) in the same PR; on merge the old one becomes `superseded` |
| find code and an accepted ADR disagreeing with no ADR explaining why | raise it; do not silently edit the code or the ADR |
| land a PR that belongs to an `active` spec | update the delivery-plan status in the same PR |
| deviate from an `active` spec's plan | edit the spec and add a change-log line in the same PR |
| merge the last PR of a spec | set the spec to `done (date)`; do not delete it |
| add a tool, or change a tool's name, parameters, semantics, or tags | update the companion skill, the tool docs in both READMEs, and `CHANGELOG.md` |
| change the build, CI, or release workflow | update `CONTRIBUTING.md` and the CI section of `AGENTS.md` |

Note: `docs/` is excluded from the source distribution (`MANIFEST.in`); these documents are read on GitHub, not shipped with the package.
