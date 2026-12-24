"""Identify native Gitleaks spans attributable to retained Criterion fences."""

import base64
import io
import json
import math
import os
import re
import subprocess
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any, NamedTuple

from research_repo_tools.complete_runs import RUN_SCHEMA_V3, RUN_SCHEMA_V4, RUN_SCHEMA_V5, RUN_SCHEMA_V6, RUN_SCHEMA_V7, _run_digest, validate_run_evidence
from research_repo_tools.evidence import deterministic_json, parse_evidence
from research_repo_tools.git_inspect import _local_git, _read_blobs
from research_repo_tools.publication import _path
from research_repo_tools.release_policy import relative_path

type _Positions = dict[tuple[int, int, int, int], Counter[tuple[bool, str]]]
_KEY = b'tukey.json": "'


def _originals(source: Path, commit: str, payload: str) -> tuple[bytes, bytes]:
    """Read only the scanned snapshot or the finding's exact pair of regular Git blobs."""
    manifest = payload.removesuffix("run.json") + "evidence.json"
    if not commit:
        source = source.resolve(strict=True)
        run_path = _path(source, payload)
        if not {"run.json", "evidence.json"} <= {entry.name for entry in run_path.parent.iterdir()}:
            raise ValueError("missing exact retained file names")
        return run_path.read_bytes(), _path(source, manifest).read_bytes()
    # The scanner's Git log may honor replacements, whereas the blob reader
    # deliberately bypasses them. Never attribute one view to the other.
    if _local_git(source, "for-each-ref", "--count=1", "--format=%(refname)", "refs/replace/"):
        raise ValueError("ambiguous Git history")
    listing = _local_git(source, "ls-tree", "-z", commit, "--", payload, manifest)
    entries = {}
    for row in listing.removesuffix(b"\0").split(b"\0"):
        header, name = row.split(b"\t", 1)
        mode, kind, oid = header.split()
        if mode not in (b"100644", b"100755") or kind != b"blob" or name in entries:
            raise ValueError("ambiguous retained files")
        entries[name] = oid
    run, envelope = entries[os.fsencode(payload)], entries[os.fsencode(manifest)]
    blobs = _read_blobs(source, (run, envelope), _local_git)
    return blobs[run], blobs[envelope]


def _samples(document: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Walk only the complete-run schema's sample locations after validation."""
    if document["schema"] == RUN_SCHEMA_V3:
        yield from document["phases"].values()
    elif document["schema"] == RUN_SCHEMA_V5:
        # Replay has checked the phase copies against committed units and
        # the units against each embedded trial payload and manifest.
        for trial in document["trials"]:
            pending = []
            for event in trial.get("lifecycle", {}).get("events", []):
                match event["kind"]:
                    case "phase-complete":
                        pending.append(event["sample"])
                    case "abandoned":
                        pending.clear()
                    case "suite-complete":
                        yield from pending
                        pending.clear()
                        for observation in event["unit"]["observations"].values():
                            yield observation["sample"]
                    case _:
                        continue
    elif document["schema"] in (RUN_SCHEMA_V4, RUN_SCHEMA_V6, RUN_SCHEMA_V7):
        for unit in document["units"]:
            for observation in unit["observations"].values():
                yield observation["sample"]


def _fences(encoded: str) -> bool:
    data = base64.b64decode(encoded, validate=True, canonical=True)
    values = json.loads(data.decode("utf-8"), parse_float=Decimal, parse_int=Decimal)
    return (
        isinstance(values, list)
        and len(values) == 4
        and all(isinstance(value, Decimal) and math.isfinite(value) for value in values)
        and values == sorted(values)
    )


class _Field(NamedTuple):
    line: int
    line_offset: int
    start: int
    end: int
    embedded: bool


def _fields(payload: bytes) -> Iterator[_Field]:
    """Yield physical line, line offset and byte bounds of proven fields."""
    document = json.loads(payload)
    if deterministic_json(document) != payload:
        raise ValueError("unexpected retained payload layout")
    # Mark just the eligible fields in memory. Deterministic serialization
    # gives each its own physical line, even when unrelated values repeat.
    for sample in _samples(document):
        for case in sample["cases"]:
            raw = case["raw_files"]
            if "tukey.json" in raw and _fences(raw["tukey.json"]):
                raw["tukey.json"] = None
    for trial in document.get("trials", []):
        base64.b64decode(trial["manifest"], validate=True, canonical=True)
        trial["payload"] = None
    offset = 0
    for number, (line, marked) in enumerate(zip(io.BytesIO(payload), io.BytesIO(deterministic_json(document)), strict=True), 1):
        if line != marked:
            embedded = line.lstrip().startswith(b'"payload": "')
            start = line.index(b'": "') + 4 if embedded else line.index(_KEY)
            end = line.rindex(b'"') if embedded else line.rindex(b'"') + 1
            yield _Field(number, offset, offset + start, offset + end, embedded)
        offset += len(line)


def _fragments(start: int, end: int, *, history: bool) -> Iterator[tuple[int, int]]:
    """Return native fragment bounds intersecting [start, end)."""
    # In 8.30.1 sources/file.go reads 100,000 bytes plus 25,000 bytes of
    # lookahead. Canonical JSON has no blank lines to stop lookahead early.
    # Each subsequent read drains the 4 KiB buffer before looking ahead again.
    first, stride = 125_000, 7 * 4096
    if history:
        yield 0, end
        return
    left = 0 if start < first else first + (start - first) // stride * stride
    while left < end:
        right = left + stride if left else first
        yield left, min(right, end)
        left = right


def _context(start: int, end: int, left: int, right: int) -> str | None:
    """Reconstruct the redacted native match, including either clipped edge."""
    skip = max(0, left - start)
    if skip > 2 or right <= start + len(_KEY):
        return None
    return _KEY[skip:].decode("ascii") + "REDACTED" + ('"' if end <= right else "")


def _embedded(positions: _Positions, field: _Field, encoded: bytes, *, history: bool) -> None:
    """A depth-one hit reports the whole encoded fragment, even for multiple cases."""
    trial = base64.b64decode(encoded, validate=True, canonical=True)
    fields = [(item.start, item.end) for item in _fields(trial)]
    # Every possible source of this redacted match must be a verified field.
    # Even one lookalike key makes attribution within this trial ambiguous.
    if trial.count(_KEY[2:]) != len(fields):
        return
    for left, right in _fragments(field.start, field.end, history=history):
        first = max(field.start, left)
        if (first - field.start) % 4:
            continue  # Not aligned with the original base64 encoding.
        lo = (first - field.start) // 4 * 3
        hi = min(len(trial), (right - field.start) * 3 // 4)
        origin = max(field.line_offset - 1, left)
        # Only the 'tu' before 'key.json' can be missing from this fragment.
        for key, end in fields[bisect_left(fields, (lo - 2,)) : bisect_left(fields, (hi,))]:
            if (context := _context(key, end, lo, hi)) is not None:
                positions[field.line, first - origin + 1, field.line, right - origin][True, context] += 1


def _positions(payload: bytes, *, history: bool) -> _Positions:
    positions: _Positions = defaultdict(Counter)
    for field in _fields(payload):
        if field.embedded:
            _embedded(positions, field, payload[field.start : field.end], history=history)
            continue
        for left, right in _fragments(field.start, field.end, history=history):
            # Native columns count from the preceding LF or the fragment start.
            origin = max(field.line_offset - 1, left)
            if (context := _context(field.start, field.end, left, right)) is not None:
                positions[field.line, max(field.start, left) - origin + 1, field.line, right - origin][False, context] += 1
    return positions


def verified_tukey_matches(source: Path, commit: str, path: str) -> _Positions:
    """Return exact spans and native redacted matches. Unverified files stay blocking."""
    if not (match := re.fullmatch(r".+/runs/([0-9a-f]{64})/run\.json", path)):
        return {}
    try:
        payload, manifest = _originals(source, commit, relative_path(path))
        if _run_digest(payload, manifest) != match[1]:
            return {}
        evidence = parse_evidence(payload, manifest)
        validate_run_evidence(evidence)
        return _positions(payload, history=bool(commit))
    except OSError, subprocess.SubprocessError, ValueError, TypeError, LookupError, ArithmeticError, RecursionError:
        # A failed proof must neither suppress findings nor echo sensitive input.
        return {}
