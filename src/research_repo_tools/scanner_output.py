"""Allowlisted terminal findings; scanner logs and match text never enter here."""

import json
import os
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from research_repo_tools.files import _path_keys, _paths_alias, _validate_distinct_paths


def _git_directories(root: Path) -> tuple[Path, ...]:
    """Find the checkout's metadata, including worktree and separate Git directories."""
    root = root.resolve()
    for parent in (root, *root.parents):
        marker = parent / ".git"
        if marker.is_file():
            pointer = marker.read_bytes().rstrip(b"\r\n")
            if not pointer.startswith(b"gitdir: ") or not pointer[8:]:
                raise ValueError(f"invalid Git directory pointer: {marker}")
            directory = (parent / os.fsdecode(pointer[8:])).resolve()
        elif marker.is_dir():
            directory = marker.resolve()
        else:
            continue
        common = directory / "commondir"
        if common.is_file():
            location = common.read_bytes().rstrip(b"\r\n")
            if not location:
                raise ValueError(f"invalid Git common directory pointer: {common}")
            return directory, (directory / os.fsdecode(location)).resolve()
        return (directory,)
    return ()


def _check_report_paths(directory: Path, *, root: Path, inputs: tuple[Path, ...], sidecar: Path | None = None) -> None:
    """Keep complete report generations and their sidecars away from checkout and policy inputs."""
    keys = _path_keys(directory)
    for path in (root, *inputs):
        for spelling in (path.absolute(), path.resolve()):
            if any(not keys.isdisjoint(_path_keys(parent)) for parent in (spelling, *spelling.parents)):
                raise ValueError(f"report directory must not contain the consumer root or a configuration input: {path}")
    metadata = _git_directories(root)
    for output in (directory,) if sidecar is None else (directory, sidecar):
        resolved = output.resolve()
        if any(part.casefold() == ".git" for part in resolved.parts) or (resolved / ".git").exists():
            raise ValueError(f"report output must not replace a checkout or Git metadata: {output}")
        for git_dir in metadata:
            try:
                _validate_distinct_paths((resolved, git_dir))
            except ValueError as error:
                raise ValueError(f"report output must not replace a checkout or Git metadata: {output}") from error
    if sidecar is not None and any(_paths_alias(sidecar, path) or (sidecar.is_file() and path.is_file() and sidecar.samefile(path)) for path in inputs):
        raise ValueError(f"report sidecar must not overwrite a configuration input: {sidecar}")


def _text(value: object) -> str:
    text = str(value) if isinstance(value, str | int) and not isinstance(value, bool) else "unknown"
    text = "".join(char if unicodedata.category(char) not in {"Cc", "Cf", "Cs"} else f"\\u{ord(char):04x}" for char in text)
    return json.dumps(text, ensure_ascii=False)


def _print(line: str) -> None:
    # Reporting a published file must not fail under a narrow terminal encoding.
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(line.encode(encoding, errors="backslashreplace").decode(encoding))


@dataclass
class FindingOutput:
    """Scanner output state for reporting findings against the original checkout."""

    scanner: str
    label: str
    root: Path
    snapshot: Path | None = None
    json_reported: bool = False

    def _location(self, path: object, line: object = None) -> str:
        if isinstance(path, str):
            candidate = Path(path)
            for root in (self.snapshot, self.root):
                if root is not None and candidate.is_relative_to(root):
                    path = candidate.relative_to(root).as_posix()
                    break
        suffix = f":{line}" if type(line) is int and line > 0 else ""
        return _text(path) + suffix

    def __call__(self, value, fmt: str, destination: Path, code: int, findings: bool) -> None:
        prefix = f"{self.scanner} ({self.label})"
        rows = []
        if fmt == "json":
            if self.scanner == "OSV":
                for source in value["results"]:
                    for package in source["packages"]:
                        for vulnerability in package.get("vulnerabilities", []):
                            info = package["package"]
                            rows.append(
                                f"{self._location(source['source']['path'])}: {_text(info.get('name'))}@{_text(info.get('version'))}: {_text(vulnerability['id'])}"
                            )
            elif self.scanner == "Gitleaks":
                rows = [f"{self._location(item['File'], item.get('StartLine'))}: {_text(item['RuleID'])}: potential secret" for item in value]
            else:
                rows = [f"{self._location(item['path'], item['start']['line'])}: {_text(item['check_id'])}: rule matched" for item in value["results"]]
            self.json_reported = True
        elif not self.json_reported:
            # Fallback uses only rule/location identifiers, never SARIF messages,
            # snippets, fingerprints, commit messages or rule descriptions.
            for run in value["runs"]:
                for item in run["results"]:
                    locations = item.get("locations", [])
                    if not isinstance(locations, list):
                        locations = []
                    for location in locations:
                        physical = location.get("physicalLocation", {}) if isinstance(location, dict) else {}
                        if not isinstance(physical, dict):
                            continue
                        artifact, region = physical.get("artifactLocation", {}), physical.get("region", {})
                        if isinstance(artifact, dict) and isinstance(region, dict):
                            rows.append(f"{self._location(artifact.get('uri'), region.get('startLine'))}: {_text(item.get('ruleId'))}: finding")
        for row in rows:
            _print(f"{prefix}: {row}")
        if fmt == "json" or not self.json_reported:
            summary = f"{len(rows)} finding(s)" if rows or not findings else "findings present (details in report)"
            _print(f"{prefix}: {summary}; exit {code}; report {self._location(str(destination))}")
        else:
            _print(f"{prefix}: additional SARIF report {self._location(str(destination))}; {'findings present; ' if findings else ''}exit {code}")
