"""Tests for tools/check_design_docs.py, the pre-commit design-record validator."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "check_design_docs.py"

ADR_FRONT = """---
adr: {number}
status: {status}
date: {date}
issues: {issues}
specs: {specs}
supersedes: {supersedes}
superseded-by: {superseded_by}
implementation: {implementation}
---

# Decision title

## Decision

Body.
"""

SPEC_FRONT = """---
spec: {slug}
status: active
created: 2026-12-20
updated: 2026-12-26
issues: [34]
adrs: {adrs}
superseded-by: null
---

# Spec: title

## Delivery plan

| PR | Scope | Acceptance | Status |
|---|---|---|---|
| #1 | `src/u2mcp/mcp.py` | works | merged |
"""


def write_adr(root: Path, file_number: int, **fields: str) -> Path:
    """Write an ADR whose file name uses ``file_number``; a ``number`` field overrides the front matter value."""
    values = {
        "number": str(file_number),
        "status": "accepted",
        "date": "2026-12-24",
        "issues": "[34]",
        "specs": "[]",
        "supersedes": "[]",
        "superseded_by": "null",
        "implementation": "[]",
    } | fields
    path = root / "docs" / "adr" / f"{file_number:04d}-decision.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ADR_FRONT.format(**values), encoding="utf-8")
    return path


def write_spec(root: Path, slug: str = "my-plan", adrs: str = "[]") -> Path:
    path = root / "docs" / "specs" / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SPEC_FRONT.format(slug=slug, adrs=adrs), encoding="utf-8")
    return path


def run(root: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), str(root)], check=False, capture_output=True, text=True, encoding="utf-8"
    )
    return proc.returncode, proc.stdout


@pytest.mark.unit
def test_valid_records_pass(tmp_path: Path):
    write_adr(tmp_path, 1)
    write_spec(tmp_path)
    code, out = run(tmp_path)
    assert code == 0, out
    assert out == ""


@pytest.mark.unit
def test_empty_directories_pass(tmp_path: Path):
    assert run(tmp_path) == (0, "")


@pytest.mark.unit
def test_supersession_must_be_reciprocal(tmp_path: Path):
    write_adr(tmp_path, 1)
    write_adr(tmp_path, 2, supersedes="[1]")
    code, out = run(tmp_path)
    assert code == 1
    assert "0001-decision.md: superseded by ADR-0002, but 'superseded-by' is None and must be 2" in out
    write_adr(tmp_path, 1, status="superseded", superseded_by="2")
    code, out = run(tmp_path)
    assert code == 0, out


@pytest.mark.unit
def test_dangling_superseded_by_is_reported(tmp_path: Path):
    # The successor exists but does not list this ADR: reported on the record that claims it.
    write_adr(tmp_path, 1, status="superseded", superseded_by="3")
    write_adr(tmp_path, 3)
    code, out = run(tmp_path)
    assert code == 1
    assert "0001-decision.md: 'superseded-by' is ADR-0003, but that ADR's 'supersedes' is []" in out
    # The successor does not exist at all.
    write_adr(tmp_path, 1, status="superseded", superseded_by="9")
    code, out = run(tmp_path)
    assert code == 1
    assert "0001-decision.md: 'superseded-by' references unknown ADR-0009" in out


@pytest.mark.unit
def test_adr_and_spec_must_reference_each_other(tmp_path: Path):
    write_adr(tmp_path, 1, specs="[my-plan]")
    write_spec(tmp_path, adrs="[]")
    code, out = run(tmp_path)
    assert code == 1
    assert "my-plan.md: listed in ADR-0001 'specs', but 'adrs' here does not list ADR-0001" in out
    write_adr(tmp_path, 1)
    write_spec(tmp_path, adrs="[1]")
    code, out = run(tmp_path)
    assert code == 1
    assert "0001-decision.md: listed in spec 'my-plan' 'adrs', but 'specs' here does not list 'my-plan'" in out
    write_adr(tmp_path, 1, specs="[my-plan]")
    code, out = run(tmp_path)
    assert code == 0, out


@pytest.mark.unit
@pytest.mark.parametrize(
    ("fields", "slug", "message"),
    [
        ({"number": "7"}, "my-plan", "'adr' must be 1 to match the file name"),
        ({"status": "done"}, "my-plan", "'status' must be one of"),
        ({"date": '"yesterday"'}, "my-plan", "'date' must be a date"),
        ({"issues": "[a]"}, "my-plan", "'issues' must be a list of integers"),
        ({"specs": "[Not A Slug]"}, "my-plan", "'specs' must be a list of slugs"),
        ({"implementation": "src"}, "my-plan", "'implementation' must be a list of repository paths"),
        ({"superseded_by": "3"}, "my-plan", "'superseded-by' is set, so 'status' must be 'superseded'"),
    ],
)
def test_adr_field_errors(tmp_path: Path, fields: dict[str, str], slug: str, message: str):
    # A `number` override changes only the front matter field, so the file name (0001) can disagree with it.
    number = fields.pop("number", None)
    write_adr(tmp_path, 1, **({"number": number} if number else {}), **fields)
    write_spec(tmp_path, slug)
    code, out = run(tmp_path)
    assert code == 1
    assert message in out


@pytest.mark.unit
def test_missing_implementation_path_is_reported(tmp_path: Path):
    write_adr(tmp_path, 1, implementation="[src/u2mcp/gone.py]")
    code, out = run(tmp_path)
    assert code == 1
    assert "'implementation' path does not exist: src/u2mcp/gone.py" in out


@pytest.mark.unit
def test_spec_date_order_and_unknown_references(tmp_path: Path):
    spec = write_spec(tmp_path, adrs="[9]")
    spec.write_text(spec.read_text(encoding="utf-8").replace("updated: 2026-12-26", "updated: 2025-01-01"), encoding="utf-8")
    code, out = run(tmp_path)
    assert code == 1
    assert "'updated' (2025-01-01) is earlier than 'created' (2026-12-20)" in out
    spec.write_text(spec.read_text(encoding="utf-8").replace("updated: 2025-01-01", "updated: 2026-12-26"), encoding="utf-8")
    code, out = run(tmp_path)
    assert code == 1
    assert "'adrs' references unknown ADR-0009" in out


@pytest.mark.unit
def test_structural_errors(tmp_path: Path):
    bad_keys = write_adr(tmp_path, 1)
    bad_keys.write_text("---\nstatus: accepted\n---\n\n# Title\n", encoding="utf-8")
    bad_name = bad_keys.parent / "1-decision.md"
    bad_name.write_text("---\nadr: 1\n---\n\n# Title\n", encoding="utf-8")
    no_title = write_adr(tmp_path, 2)
    no_title.write_text(no_title.read_text(encoding="utf-8").replace("# Decision title\n\n", ""), encoding="utf-8")
    duplicate_key = write_adr(tmp_path, 3)
    duplicate_key.write_text("---\nadr: 3\nadr: 3\n---\n\n# Title\n", encoding="utf-8")
    (bad_keys.parent / "0003-again.md").write_text("---\nadr: 3\n---\n\n# Title\n", encoding="utf-8")
    code, out = run(tmp_path)
    assert code == 1
    assert "0001-decision.md: keys must be exactly" in out
    assert "docs/adr/1-decision.md: file name must be NNNN-<slug>.md" in out
    assert "0002-decision.md: needs an H1 title" in out
    assert "duplicate key" in out
    assert "ADR number 3 is used by more than one file" in out
