"""Validate the front matter of ADRs and specs.

Checks every ``docs/adr/NNNN-*.md`` and ``docs/specs/<slug>.md`` against the rules
in ``docs/adr/README.md`` and ``docs/specs/README.md``: required keys in order,
field types, file-name consistency, cross-references between the two kinds of
record, and that referenced files exist.

Run by the ``check-design-docs`` pre-commit hook. It always scans every record,
because the cross-reference rules cannot be checked one file at a time.

Usage: ``python tools/check_design_docs.py [REPO_ROOT]``
"""

from __future__ import annotations

import datetime
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import yaml

ADR_DIR = Path("docs") / "adr"
SPEC_DIR = Path("docs") / "specs"

ADR_KEYS = ("adr", "status", "date", "issues", "specs", "supersedes", "superseded-by", "implementation")
SPEC_KEYS = ("spec", "status", "created", "updated", "issues", "adrs", "superseded-by")

ADR_STATUSES = frozenset({"proposed", "accepted", "rejected", "deprecated", "superseded"})
SPEC_STATUSES = frozenset({"draft", "active", "done", "shelved", "abandoned", "superseded"})

_SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
_SLUG_FULL = re.compile(rf"^{_SLUG}$")
ADR_NAME = re.compile(rf"^(\d{{4}})-{_SLUG}\.md$")
SPEC_NAME = re.compile(rf"^{_SLUG}\.md$")
FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)

NOT_SET = object()  # returned by _check_superseded_by when there is no successor


def _is_slug(value: object) -> bool:
    return isinstance(value, str) and _SLUG_FULL.match(value) is not None


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys instead of silently keeping the last one."""


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.Node, deep: bool = False) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in mapping:
            raise yaml.constructor.ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def _is_int(value: object) -> bool:
    # bool is a subclass of int; `true` is never a valid ADR number
    return isinstance(value, int) and not isinstance(value, bool)


def _is_list_of(value: object, check: Callable[[object], bool]) -> bool:
    return isinstance(value, list) and all(check(item) for item in value)


class Record:
    """One design record: its path and its parsed front matter."""

    def __init__(self, root: Path, directory: Path, path: Path) -> None:
        self.path = path
        self.rel = path.relative_to(root)  # shown in messages
        self.name = path.stem
        self.data: Any = None
        self.errors: list[str] = []
        self.number: int | None = None  # ADRs only


def _load(root: Path, directory: Path, pattern: re.Pattern[str], naming: str) -> list[Record]:
    folder = root / directory
    if not folder.is_dir():
        return []
    records = []
    for path in sorted(folder.glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        record = Record(root, directory, path)
        if not pattern.match(path.name):
            record.errors.append(f"file name must be {naming}")
        text = path.read_text(encoding="utf-8")
        match = FRONT_MATTER.match(text)
        if match is None:
            record.errors.append("must start with a YAML front matter block (--- ... ---)")
        else:
            try:
                record.data = _StrictLoader(match.group(1)).get_single_data()
            except yaml.YAMLError as exc:
                record.errors.append(f"invalid YAML in front matter: {exc}")
        records.append(record)
    return records


def _expect_mapping(record: Record, keys: tuple[str, ...]) -> bool:
    data = record.data
    if not isinstance(data, dict):
        record.errors.append(f"front matter must be a mapping, got {type(data).__name__}")
        return False
    if tuple(data) != keys:
        record.errors.append(f"keys must be exactly {list(keys)}, in that order; got {list(data)}")
        return False
    return True


def _check_status(record: Record, allowed: frozenset[str]) -> str | None:
    value = record.data["status"]
    if not isinstance(value, str) or value not in allowed:
        record.errors.append(f"'status' must be one of {sorted(allowed)}; got {value!r}")
        return None
    return value


def _check_date(record: Record, key: str) -> datetime.date | None:
    value = record.data[key]
    if not isinstance(value, datetime.date) or isinstance(value, datetime.datetime):
        record.errors.append(f"{key!r} must be a date written as YYYY-MM-DD; got {value!r}")
        return None
    return value


def _check_int_list(record: Record, key: str) -> list[int]:
    value = record.data[key]
    if not _is_list_of(value, _is_int):
        record.errors.append(f"{key!r} must be a list of integers; got {value!r}")
        return []
    return value


def _check_superseded_by(record: Record, status: str | None, check: Callable[[object], bool], kind: str) -> object:
    """Validate ``superseded-by`` and its pairing with ``status``; return ``NOT_SET`` when null or invalid."""
    value = record.data["superseded-by"]
    if value is None:
        if status == "superseded":
            record.errors.append("'status: superseded' requires a non-null 'superseded-by'")
        return NOT_SET
    if not check(value):
        record.errors.append(f"'superseded-by' must be {kind}; got {value!r}")
    elif status != "superseded":
        record.errors.append(f"'superseded-by' is set, so 'status' must be 'superseded'; got {status!r}")
    return value


def _check_adr(record: Record) -> None:
    data = record.data
    if not _expect_mapping(record, ADR_KEYS):
        return
    if data["adr"] != record.number or not _is_int(data["adr"]):
        record.errors.append(f"'adr' must be {record.number} to match the file name; got {data['adr']!r}")
    _check_status(record, ADR_STATUSES)
    _check_date(record, "date")
    _check_int_list(record, "issues")
    if not _is_list_of(data["specs"], _is_slug):
        record.errors.append(f"'specs' must be a list of slugs; got {data['specs']!r}")
    _check_int_list(record, "supersedes")
    _check_superseded_by(record, data["status"] if isinstance(data["status"], str) else None, _is_int, "an ADR number")
    if not _is_list_of(data["implementation"], lambda item: isinstance(item, str)):
        record.errors.append(f"'implementation' must be a list of repository paths; got {data['implementation']!r}")


def _check_spec(record: Record) -> None:
    data = record.data
    if not _expect_mapping(record, SPEC_KEYS):
        return
    if data["spec"] != record.name:
        record.errors.append(f"'spec' must be {record.name!r} to match the file name; got {data['spec']!r}")
    status = _check_status(record, SPEC_STATUSES)
    created = _check_date(record, "created")
    updated = _check_date(record, "updated")
    if created and updated and updated < created:
        record.errors.append(f"'updated' ({updated}) is earlier than 'created' ({created})")
    _check_int_list(record, "issues")
    _check_int_list(record, "adrs")
    _check_superseded_by(record, status, _is_slug, "a spec slug")


def _reference_errors(root: Path, record: Record, adrs: list[Record], specs: list[Record]) -> Iterator[str]:
    """Cross-reference errors for one valid ADR.

    References to unknown records and pairing rules are both reported on the side
    that has to change: the record that is replaced or relied on, not the one
    that already says so.
    """
    data = record.data
    for slug in data["specs"]:
        if slug not in {spec.name for spec in specs}:
            yield f"'specs' references unknown spec {slug!r}"
    for number in data["supersedes"]:
        if number not in {adr.number for adr in adrs}:
            yield f"'supersedes' references unknown ADR-{number:04d}"
    successor = data["superseded-by"]
    successors = {adr.number: adr for adr in adrs}
    if successor is not None and successor not in successors:
        yield f"'superseded-by' references unknown ADR-{successor:04d}"
    elif successor is not None and record.number not in successors[successor].data["supersedes"]:
        yield f"'superseded-by' is ADR-{successor:04d}, but that ADR's 'supersedes' is {successors[successor].data['supersedes']!r}"
    replaced_by = [adr.number for adr in adrs if record.number in adr.data.get("supersedes", [])]
    if replaced_by and successor not in replaced_by:
        yield f"superseded by ADR-{replaced_by[0]:04d}, but 'superseded-by' is {successor!r} and must be {replaced_by[0]}"
    for spec in specs:
        if record.number in spec.data.get("adrs", []) and spec.name not in data["specs"]:
            yield f"listed in spec {spec.name!r} 'adrs', but 'specs' here does not list {spec.name!r}"
    for path in data["implementation"]:
        if not (root / path).exists():
            yield f"'implementation' path does not exist: {path}"


def _spec_reference_errors(record: Record, adrs: list[Record], specs: list[Record]) -> Iterator[str]:
    """Cross-reference errors for one valid spec; see ``_reference_errors``."""
    data = record.data
    for number in data["adrs"]:
        if number not in {adr.number for adr in adrs}:
            yield f"'adrs' references unknown ADR-{number:04d}"
    for adr in adrs:
        if record.name in adr.data.get("specs", []) and adr.number not in data["adrs"]:
            yield f"listed in ADR-{adr.number:04d} 'specs', but 'adrs' here does not list ADR-{adr.number:04d}"
    successor = data["superseded-by"]
    if successor is not None and successor not in {spec.name for spec in specs}:
        yield f"'superseded-by' references unknown spec {successor!r}"


def _check_title(record: Record) -> None:
    text = record.path.read_text(encoding="utf-8")
    match = FRONT_MATTER.match(text)
    body = text[match.end() :] if match else text
    if not re.search(r"^# \S", body, re.MULTILINE):
        record.errors.append("needs an H1 title right after the front matter")


def main(argv: list[str]) -> int:
    root = Path(argv[1]).resolve() if len(argv) > 1 else Path(__file__).resolve().parent.parent
    adrs = _load(root, ADR_DIR, ADR_NAME, "NNNN-<slug>.md")
    specs = _load(root, SPEC_DIR, SPEC_NAME, "<slug>.md")
    seen: set[int] = set()
    for record in adrs:
        match = ADR_NAME.match(record.path.name)
        record.number = int(match.group(1)) if match else None
        if record.number is not None:
            if record.number in seen:
                record.errors.append(f"ADR number {record.number} is used by more than one file")
            seen.add(record.number)
        if not record.errors:
            _check_adr(record)
    for record in specs:
        if not record.errors:
            _check_spec(record)
    # Records that failed their own checks are left out of both sides of the
    # cross-reference pass: their errors are reported, and their references cannot be trusted.
    valid_adrs = [record for record in adrs if not record.errors]
    valid_specs = [record for record in specs if not record.errors]
    for record in valid_adrs:
        record.errors.extend(_reference_errors(root, record, valid_adrs, valid_specs))
    for record in valid_specs:
        record.errors.extend(_spec_reference_errors(record, valid_adrs, valid_specs))
    for record in [*valid_adrs, *valid_specs]:
        if not record.errors:
            _check_title(record)

    count = 0
    for record in [*adrs, *specs]:
        for error in record.errors:
            print(f"{record.rel.as_posix()}: {error}")
            count += 1
    if count:
        print(f"\n{count} problem(s) found. Rules: docs/adr/README.md, docs/specs/README.md")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
