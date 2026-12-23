"""Benchmark sources, plans, and modeled Git objects for suite acquisition."""

import hashlib
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

from research_repo_tools.common_measurement import parse_plan
from research_repo_tools.host_metadata import HostMetadata
from research_repo_tools.release_pairs import ReleasePair
from research_repo_tools.suite_measurement import AcquisitionSuite, SuiteMeasurementPlan
from tests.fixtures import FIXTURES

HOST = HostMetadata("fixture-os", "fixture-arch", "fixture-cpu", 4, 8, 1024, (("python", "fixture-python"),))
SUITE_SOURCES = ("revision", "apis.json")
PAIR = ReleasePair("v1.1.0", "v1.0.0")


def sources(apis: tuple[str, ...], revision: str) -> dict[str, bytes]:
    """Return the tracked benchmark inputs for a synthetic revision."""
    return {
        "bench.py": (FIXTURES / "performance_benchmark.py").read_bytes(),
        "apis.json": json.dumps(apis).encode(),
        "revision": revision.encode(),
        "Cargo.toml": b'[package]\nname="fixture"\nversion="1.1.0"\n',
        **{f"input-{name}.json": b"[1, 2]\r\n" for name in ("shared", "new", "removed", "later")},
    }


def plan(
    log: Path,
    names: tuple[str, ...] = ("shared", "new", "removed"),
    *,
    mode: str = "common",
    owner: str | None = None,
    native: bool = False,
    sources: tuple[str, ...] = SUITE_SOURCES,
    phase_sources: Mapping[str, tuple[str, ...]] | None = None,
) -> SuiteMeasurementPlan:
    """Build a suite plan with separate compile, discovery, gate, and measure commands."""
    suites = []
    for name in names:
        if native:
            command = ["bin/fixture.exe" if os.name == "nt" else "bin/fixture", name]
            compile_command = ("rustc", "bench.rs", "--crate-name", "fixture", "--out-dir", "bin")
        else:
            command = [sys.executable, "bench.py", name]
            compile_command = (*command, "compile", str(log))
        phases = {
            phase: {
                "command": [*command, "measure", str(log)],
                "gate": [*command, "gate", str(log)],
                "environment": {"CRITERION_HOME": "target/criterion"} if native else {},
                "discovery": {"required": [f"{name}/case"], "suites": [{"name": name, "command": [*command, "list", str(log)]}]},
            }
            for phase in ("baseline", "current")
        }
        for phase, paths in (phase_sources or {}).items():
            phases[phase]["sources"] = list(paths)
        measured = parse_plan(
            {
                "schema": 4,
                "harness-mode": mode,
                "context": {"repository": "example/library", "acquisition-owner": owner} if owner is not None else {},
                "backend": "export",
                "sources": list(sources),
                "harness": ["bench.rs" if native else "bench.py", f"input-{name}.json"],
                "workloads": [f"input-{name}.json"],
                "sample-count": 2,
                "probes": {"python": [sys.executable, "--version"]},
                "phases": phases,
                "series": [{"name": phase, "phase": phase, "select": {"include": ["*"]}} for phase in phases],
            }
        )
        suites.append(
            AcquisitionSuite(
                name,
                name + "-v1",
                measured,
                since="v1.1.0" if name == "new" else None,
                before="v1.1.0" if name == "removed" else None,
                compilation=tuple((phase, compile_command) for phase in phases),
            )
        )
    return SuiteMeasurementPlan(tuple(suites))


def git_model(revisions: dict[str, dict[str, bytes]]):
    """Model read-only Git object queries over the supplied revision contents."""

    def oid(data: bytes) -> bytes:
        return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest().encode()

    keys = {tag: chr(ord("a") + index) * 40 for index, tag in enumerate(revisions)}
    trees = {key: revisions[tag] for tag, key in keys.items()}

    def git(directory: Path, *args: str, input: bytes | None = None) -> bytes:
        if args == ("rev-parse", "--show-prefix") or args[0] == "check-ref-format":
            return b""
        if args[:3] == ("show-ref", "--verify", "--hash"):
            return (keys[args[-1].removeprefix("refs/tags/")] + "\n").encode()
        if args[0] == "rev-parse":
            tag = args[-1].removesuffix("^{commit}")
            if tag == "HEAD":
                tag = next(reversed(keys))
            return ((tag if tag in trees else keys[tag]) + "\n").encode()
        if args[:3] == ("ls-tree", "-z", "--long"):
            files = trees[args[3]]
            return b"".join(
                b"100644 blob " + oid(files[name]) + b" " + str(len(files[name])).encode() + b"\t" + name.encode() + b"\0"
                for name in sorted(args[5:])
                if name in files
            )
        if args[0] == "ls-tree":
            files = trees[args[-1]]
            return b"".join(b"100644 blob " + oid(data) + b"\t" + name.encode() + b"\0" for name, data in sorted(files.items()))
        if args != ("cat-file", "--batch") or input is None:
            raise AssertionError(f"unexpected Git operation: {args}")
        # Tests can add inputs to the modeled trees after fixture setup.
        blobs = {oid(data): data for files in trees.values() for data in files.values()}
        return b"".join(key + b" blob " + str(len(blobs[key])).encode() + b"\n" + blobs[key] + b"\n" for key in input.splitlines())

    return git
