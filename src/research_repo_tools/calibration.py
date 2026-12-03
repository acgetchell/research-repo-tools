"""Opt-in Criterion calibration with one immutable checkpoint per paired session."""

import base64
import json
import os
import platform
import tempfile
import time
import tomllib
from datetime import UTC, datetime
from importlib.metadata import distribution
from pathlib import Path

from packaging.utils import canonicalize_name

from research_repo_tools.calibration_analysis import references_verified, report, results
from research_repo_tools.calibration_plan import Study, parse
from research_repo_tools.command_timing import _file
from research_repo_tools.complete_runs import _sample_document, collect_complete_sample
from research_repo_tools.dependency_provenance import PACKAGE, check_development_dependency
from research_repo_tools.dependency_sources import locked_packages
from research_repo_tools.evidence import _load_json, _object, deterministic_json, sha256
from research_repo_tools.host_metadata import capture_host, serialize_host
from research_repo_tools.measurement_checkpoints import open_checkpoint
from research_repo_tools.process import resolve_executable, run_command_bytes
from research_repo_tools.publication import _path

SCHEMA = "research-repo-tools/criterion-calibration/v1"


def _supplier(root: Path) -> dict[str, object]:
    dist = distribution(PACKAGE)
    identity = check_development_dependency(root) if (root / "pyproject.toml").exists() else None
    if identity is not None:
        return {"name": identity.name, "version": identity.version, "source": identity.source, "revision": identity.revision}
    lock = root / "uv.lock"
    git_locked = lock.is_file() and any(
        canonicalize_name(package["name"]) == PACKAGE and "git" in package.get("source", {}) for package in locked_packages(lock)
    )
    if git_locked or getattr(dist.origin, "vcs_info", None) is not None:
        raise ValueError("Git calibration requires an exact declared, locked and installed Git supplier")
    return {"name": PACKAGE, "version": dist.version, "revision": None}


def _environment() -> dict[str, str]:
    # Give separate invocations the same explicit environment. In particular,
    # a cargo-criterion connection or a caller's result directory cannot leak in.
    keys = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR", "RUSTUP_HOME", "CARGO_HOME"}
    return {k: v for k, v in os.environ.items() if k.upper() in keys} | {"LC_ALL": "C", "LANG": "C"}


def _inputs(root: Path, study: Study, env: dict[str, str]) -> dict[str, object]:
    commands = [study.toolchain, study.control, *(argv for case in study.cases for argv in (case.baseline, case.slowdown))]
    executables = {}
    for name in sorted({cmd[0] for cmd in commands}):
        path = resolve_executable(name, cwd=root, env=env)
        executables[name] = {"path": str(path), **_file(path)}
    return {"executables": executables, "inputs": {name: _file(_path(root, name)) for name in study.inputs}}


def _run(root: Path, argv: tuple[str, ...], env: dict[str, str], timeout: float) -> bytes:
    return run_command_bytes(argv[0], argv[1:], cwd=root, env=env, timeout=timeout, input=b"").stdout


def _controls(root: Path, study: Study, env: dict[str, str]) -> dict[str, str]:
    proofs = {}
    for case in study.cases:
        outputs = [_run(root, (*study.control, case.id, json.dumps(command)), env, study.timeout) for command in (case.baseline, case.slowdown)]
        if not outputs[0].strip() or outputs[0] != outputs[1]:
            raise ValueError(f"calibration control did not preserve the result for {case.id}")
        proofs[case.id] = base64.b64encode(outputs[0]).decode("ascii")
    return proofs


def _collect(root: Path, study: Study, session: str, env: dict[str, str]) -> list[dict[str, object]]:
    observations: list[dict[str, object]] = []
    for pair in study.schedule(session):
        for arm in pair.order:
            argv = study.argv(pair, arm)
            with tempfile.TemporaryDirectory(prefix="criterion-calibration-") as temporary:
                started = datetime.now(UTC).isoformat()
                start = time.perf_counter_ns()
                _run(root, argv, env | {"CRITERION_HOME": temporary}, study.timeout)
                elapsed = time.perf_counter_ns() - start
                sample = collect_complete_sample(Path(temporary), "new", study.policy(pair.case))
            observations.append(
                dict(
                    protocol=pair.protocol,
                    case=pair.case.id,
                    kind=pair.kind,
                    arm=arm,
                    argv=list(argv),
                    started=started,
                    elapsed_ns=elapsed,
                    sample=json.loads(deterministic_json(_sample_document(sample))),
                )
            )
    return observations


def calibrate(root: Path, configuration: str, checkpoint: str, *, session: str | None, resume: bool) -> bytes:
    """Collect one explicitly selected session or regenerate a report from retained bytes."""
    root = root.resolve(strict=True)
    supplier = _supplier(root)
    config = _path(root, configuration)
    declaration = config.read_bytes()
    study = parse(declaration)
    path = _path(root, checkpoint, directory=True)
    if session is not None and session not in study.sessions:
        raise ValueError(f"unknown session; select one of {', '.join(study.sessions)}")
    common = {"schema": SCHEMA, "plan": tomllib.loads(declaration.decode("utf-8")), "plan_sha256": sha256(declaration), "supplier": supplier}
    env = _environment()
    inputs = {}
    if session is None:
        # Reporting verifies the installed supplier and plan without executing the
        # consumer's probes, validators or benchmark binaries.
        header = _object(_load_json(_path(root, f"{checkpoint}/header.json").read_bytes(), "checkpoint header"), "checkpoint header")
        identity = _object(header.get("identity"), "calibration identity")
        if any(identity.get(k) != v for k, v in common.items()):
            raise ValueError("calibration plan or supplier differs from checkpoint")
    else:
        inputs = _inputs(root, study, env)
        version = _run(root, study.toolchain, env, study.timeout)
        if not version.strip():
            raise ValueError("toolchain probe must identify the effective toolchain")
        identity = (
            common
            | inputs
            | {
                "host": json.loads(serialize_host(capture_host(root, env=env))),
                "node": platform.node(),
                "toolchain_output": base64.b64encode(version).decode("ascii"),
                "environment_sha256": sha256(deterministic_json(env)),
            }
        )
    fingerprint = sha256(deterministic_json(identity))
    with open_checkpoint(path, identity, study.sessions, resume=resume or session is None) as journal:
        accepted = journal.read()
        completed = [name for name in study.sessions if name in accepted]
        if completed != list(study.sessions[: len(completed)]):
            raise ValueError("missing earlier independent calibration session")
        rows = [row for name in completed for row in results(study, name, accepted[name], fingerprint)]
        first_controls = accepted[completed[0]]["control_outputs"] if completed else None
        if any(accepted[name]["control_outputs"] != first_controls for name in completed):
            raise ValueError("calibration result controls differ between sessions")
        if session is not None and session not in accepted:
            if session != study.sessions[len(completed)]:
                raise ValueError(f"next independent session is {study.sessions[len(completed)]}")
            if session.startswith("trial-") and not references_verified(study, rows):
                raise ValueError("longer reference sessions did not verify the declared slowdown and stability")
            proofs = _controls(root, study, env)
            if completed and proofs != first_controls:
                raise ValueError("calibration result controls differ between sessions")
            record: dict[str, object] = {
                "session": session,
                "identity": fingerprint,
                "control_outputs": proofs,
                "observations": _collect(root, study, session, env),
            }
            new_rows = results(study, session, record, fingerprint)
            if config.read_bytes() != declaration or _inputs(root, study, env) != inputs or _supplier(root) != supplier:
                raise ValueError("calibration inputs changed during the session")
            journal.accept(session, record)
            completed.append(session)
            rows.extend(new_rows)
        return deterministic_json({"schema": SCHEMA, "identity": identity, **report(study, rows, completed)})
