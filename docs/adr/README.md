# Architecture Decision Records

An ADR records a decision that is **hard to reverse**, **surprising without context**, and the result of a **real trade-off**. All three must hold; otherwise skip the ADR — an easy-to-reverse choice is simply reversed, and an obvious one needs no record.

Typical subjects: architectural shape, boundaries and explicit non-goals, technology choices with lock-in, deliberate deviations from the obvious path, constraints not visible in the code, and rejected alternatives whose rejection is non-obvious.

ADRs are for people and AI agents alike. Agents follow the procedure in [AGENTS.md](../../AGENTS.md#keeping-docs-in-sync); the rules below are the norm.

## File naming

- `docs/adr/NNNN-slug.md` — four-digit zero-padded number, then a kebab-case English slug.
- Referenced everywhere as `ADR-NNNN` (PR descriptions, commits, code comments, specs).
- Numbers are global and monotonic: take the highest existing number plus one. Never reuse or renumber an ADR that has been accepted.
- If two branches allocate the same number, the later PR renumbers its own still-`proposed` ADR before merging.

## Front matter

Every ADR starts with a YAML front matter block. The H1 that follows it is the title: one sentence stating the decision. The title is not repeated in the front matter.

```md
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
```

| Field | Type | Required | Meaning |
|---|---|---|---|
| `adr` | integer | yes | The ADR's number. Must equal the number in the filename. |
| `status` | `proposed` \| `accepted` \| `rejected` \| `deprecated` \| `superseded` | yes | Lifecycle state; see below. |
| `date` | date (`YYYY-MM-DD`) | yes | When the current `status` took effect. Updated on every status change. |
| `issues` | list of integers | yes (may be `[]`) | GitHub issue numbers that motivated or track the decision. |
| `specs` | list of slugs | yes (may be `[]`) | Specs in `docs/specs/` that rely on or produced this decision, by filename slug. |
| `supersedes` | list of integers | yes (may be `[]`) | ADRs this one replaces. |
| `superseded-by` | integer or `null` | yes | The ADR that replaced this one. Anything other than `null` requires `status: superseded`. |
| `implementation` | list of repository paths | yes (may be `[]`) | Modules that embody the decision. Keep it current when they are renamed, moved, or split; this is how an edit on a module finds the ADRs it belongs to. |

Rules:

- Use exactly these keys, in this order. Do not add free-text fields — explanation belongs in the body.
- Always write list fields in flow form (`[34]`, `[]`) and `null` rather than omitting a field, so every ADR has the same shape.
- `supersedes` and `superseded-by` must point at each other: if ADR-0003 lists `supersedes: [1]`, then ADR-0001 has `status: superseded` and `superseded-by: 3`.
- ADR numbers in fields are bare integers (`1`, not `ADR-0001`).

All of the above is enforced by `tools/check_design_docs.py`, run by the `check-design-docs` pre-commit hook. It reports every problem as `path: message`, so read its output rather than re-deriving the rules.

## Body

```md
## Context         why this came up: the problem, the constraints, the forces
## Decision        what was decided and why
## Consequences    what becomes easier, harder, or deliberately impossible
## Considered options   (optional) alternatives worth remembering, and why they lost
```

`Context`, `Decision`, and `Consequences` are required; the wording of the headings may differ when the ADR reads better for it (an ADR driven by a defect may open with `## Problem` instead). Keep it short; an ADR can be a few paragraphs. The body may be written in Chinese or English — filename and front matter stay ASCII.

## Lifecycle

| Transition | When | Front matter change |
|---|---|---|
| — → `proposed` | The ADR is written, typically in the PR that first implements the decision. | File created. |
| `proposed` → `accepted` | The PR merges to `main`. | `status`, `date`. |
| `proposed` → `rejected` | The decision is dropped. Keep the file: a rejected option worth recording is worth not re-proposing. | `status`, `date`. |
| `accepted` → `superseded` | A later ADR replaces it. | `status`, `date`, `superseded-by` — and the new ADR's `supersedes`. |
| `accepted` → `deprecated` | The decision no longer applies but nothing replaces it. | `status`, `date`. |

Only `status`, `date`, `superseded-by`, and the new ADR's `supersedes` change on a transition. Never reorder keys or reformat the rest of the block.

## Immutability

The body of an `accepted` ADR is never rewritten to describe a different decision. Change it through a new ADR instead. The only edits allowed on an accepted ADR are:

1. Lifecycle transitions in the front matter (see above).
2. Keeping `implementation` paths current.
3. Fixing typos and broken links.

If the code and an accepted ADR disagree and no ADR explains why, that is drift: raise it rather than silently editing either side.
