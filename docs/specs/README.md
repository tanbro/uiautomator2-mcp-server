# Specs

A spec is the implementation plan for a piece of work that spans several PRs: a feature group, a refactor, anything where "which PR lands what, and in which order" is worth writing down first. Work that fits in one PR needs no spec — a good PR description is enough.

A spec answers *how and in what order we build it*. *Why it is shaped this way* belongs in an [ADR](../adr/README.md); when a plan step settles a hard-to-reverse trade-off, record it as an ADR and cite it from the spec.

Specs are for people and AI agents alike. Agents follow the procedure in [AGENTS.md](../../AGENTS.md#keeping-docs-in-sync); the rules below are the norm.

## File naming

- `docs/specs/<kebab-slug>.md` — the slug names the work (`scrcpy-vision-tools`), in English.
- Specs carry **no number**: they are working documents, not citable decisions, and the slug is already unique because a spec file is never deleted or renamed.
- Cite a spec by its slug or link the file.

## Front matter

Every spec starts with a YAML front matter block. The H1 that follows it is the title. The title is not repeated in the front matter.

```md
---
spec: scrcpy-vision-tools
status: active
created: 2026-12-20
updated: 2026-12-26
issues: [34]
adrs: [1, 2]
superseded-by: null
---

# Spec: 基于 scrcpy 双通道的视觉宏工具（vision 工具组）
```

| Field | Type | Required | Meaning |
|---|---|---|---|
| `spec` | slug | yes | The spec's identity. Must equal the filename without `.md`. |
| `status` | `draft` \| `active` \| `done` \| `shelved` \| `abandoned` \| `superseded` | yes | Lifecycle state; see below. |
| `created` | date (`YYYY-MM-DD`) | yes | When the file was created. Never changes. |
| `updated` | date (`YYYY-MM-DD`) | yes | When `status` last changed, or the date of the latest change-log entry if the status did not change. |
| `issues` | list of integers | yes (may be `[]`) | GitHub issue numbers that track the work. |
| `adrs` | list of integers | yes (may be `[]`) | ADRs this spec relies on or produced, as bare numbers. |
| `superseded-by` | slug or `null` | yes | The spec that replaces this one. Anything other than `null` requires `status: superseded`. |

Rules:

- Use exactly these keys, in this order. Do not add free-text fields — explanation belongs in the body.
- Always write list fields in flow form (`[34]`, `[]`) and `null` rather than omitting a field, so every spec has the same shape.
- Every ADR cited in the body should appear in `adrs`, and every ADR's `specs` list that names this slug should be reciprocated here. This is enforced, together with the field rules, by `tools/check_design_docs.py` (the `check-design-docs` pre-commit hook).

## Body

Section titles are free (existing specs use Chinese); the body may be written in Chinese or English. Every spec contains, in some form:

1. **Scope and non-goals** — what is in, what is explicitly not.
2. **Design** — the planned shape, detailed enough to review before code exists.
3. **Delivery plan** — a table with one row per PR and a **status** column. Name the modules each PR touches; that is how a later edit on a module finds the spec it belongs to.

   | PR | Scope | Acceptance | Status |
   |---|---|---|---|
   | #36 | `core/scrcpy_connection.py` … | … | merged |
   | #3 | `tools/vision_tools.py` … | … | open |

   `Status` is one of `open`, `in progress`, `merged`, `dropped`.

4. **Change log** — append-only `YYYY-MM-DD: what changed in the plan and why`, newest entry last. Used when the implementation deviates from what was planned.

## Lifecycle

| Transition | When | Front matter change |
|---|---|---|
| — → `draft` | The plan is being written and is not yet agreed. | File created. |
| `draft` → `active` | The plan is agreed and its first PR is open. | `status`, `updated`. |
| `active` → `done` | All planned PRs have merged. | `status`, `updated`. |
| `active` → `shelved` | Paused and likely to resume. | `status`, `updated`. |
| `active` / `shelved` → `abandoned` | Will not be finished; the reasoning is in the change log. | `status`, `updated`. |
| any → `superseded` | A new spec covers the same work. | `status`, `updated`, `superseded-by`. |

Delivery-plan status cells and change-log entries are ordinary body edits; they change `updated` only as described in the field table.

## Completed specs are kept, not deleted

A `done` spec stays in the repository:

- ADRs and code comments link to it for the reasoning behind a design.
- Its delivery plan and change log are the record of how a multi-PR change actually landed — the "why we did not do X" that is otherwise only in git history.
- Agents working on the same area later need it to avoid redoing settled work.

Once `done`, a spec is frozen. Later edits are limited to fixing broken links. New work on the same area gets a new spec.

## Living-document rule

Until `done`, a spec tracks the plan as it really is. When the implementation has to deviate from the plan, edit the spec in the same PR and add a change-log line saying what changed and why — do not leave the spec describing a plan nobody is following.
