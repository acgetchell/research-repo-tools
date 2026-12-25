"""Opt-in Criterion calibration with one immutable checkpoint per paired session."""

import base64
import json
import os
import platform
import shutil
import tempfile
import time
import tomllib
from collections import ChainMap
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime
from importlib.metadata import distribution
from pathlib import Path

from packaging.utils import canonicalize_name

from research_repo_tools._calibration_process import capture
from research_repo_tools.calibration_analysis import Result, qualify, report, results, verify_controls
from research_repo_tools.calibration_plan import CargoStudy, NativeControl, Pair, Study, parse
from research_repo_tools.cargo_fingerprint import _workspace_lock_layers
from research_repo_tools.command_timing import _file
from research_repo_tools.complete_runs import _sample_document, collect_complete_sample
from research_repo_tools.dependency_provenance import PACKAGE, check_development_dependency
from research_repo_tools.dependency_sources import locked_packages
from research_repo_tools.evidence import _load_json, _object, deterministic_json, sha256
from research_repo_tools.host_metadata import capture_host, serialize_host
from research_repo_tools.measurement_checkpoints import Checkpoint, open_checkpoint
from research_repo_tools.process import resolve_executable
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


def _environment(*, cargo: bool) -> dict[str, str]:
    # Give separate invocations the same explicit environment. In particular,
    # a cargo-criterion connection or a caller's result directory cannot leak in.
    keys = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR", "RUSTUP_HOME", "CARGO_HOME"}
    if cargo:
        # Rustup selects the compiler. MSVC discovery locates Visual Studio via
        # Program Files and reads the registered installations from ProgramData.
        keys.update(("CARGO_NET_GIT_FETCH_WITH_CLI", "RUSTUP_TOOLCHAIN", "RUSTUP_AUTO_INSTALL", "RUSTUP_NO_UPDATE_CHECK"))
        keys.update(("PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA"))
    return {k: v for k, v in os.environ.items() if k.upper() in keys} | {"LC_ALL": "C", "LANG": "C"}


def _sources(root: Path, study: Study | CargoStudy) -> dict[str, object]:
    names = set(study.settings.inputs)
    if study.cargo:
        names.update(("Cargo.toml", "Cargo.lock"))
        if (root / "rust-toolchain.toml").exists():
            names.add("rust-toolchain.toml")
    return {name: _file(_path(root, name)) for name in names}


def _inputs(root: Path, study: Study, env: dict[str, str]) -> dict[str, object]:
    commands = [study.settings.toolchain, *(argv for case in study.cases for argv in (case.baseline, case.slowdown))]
    if isinstance(study.settings.control, tuple):
        commands.append(study.settings.control)
    if study.settings.series:
        commands.extend(probe.command for probe in study.settings.series.probes)
    if study.cargo:
        # Recheck the workspace lock binding when resuming existing builds too.
        _workspace_lock_layers(root, env)
        commands.extend([("cargo",), ("rustc",)])
    executables = {}
    for name in sorted({cmd[0] for cmd in commands}):
        path = resolve_executable(name, cwd=root, env=env)
        executables[name] = {"path": str(path), **_file(path)}
    return {"executables": executables, "inputs": _sources(root, study)}


def _controls(root: Path, study: Study, schedule: list[Pair], env: dict[str, str]) -> dict[str, str]:
    proofs = {}
    scheduled = {pair.case.id for pair in schedule}
    for case in study.cases:
        if case.id not in scheduled:
            continue
        outputs = []
        for command in (case.baseline, case.slowdown):
            if isinstance(study.settings.control, NativeControl):
                executable = resolve_executable(command[0], cwd=root, env=env)
                control = study.settings.control
                argv = (str(executable), *command[1:], *control.args, case.id)
                output = capture(root, argv, ChainMap(dict(control.env), env), study.settings.timeout)
                outputs.append(control.result(output, case.id))
            else:
                outputs.append(capture(root, (*study.settings.control, case.id, json.dumps(command)), env, study.settings.timeout))
        if not outputs[0].strip() or outputs[0] != outputs[1]:
            raise ValueError(f"calibration control did not preserve the result for {case.id}")
        proofs[case.id] = base64.b64encode(outputs[0]).decode("ascii")
    return proofs


def _collect(root: Path, study: Study, schedule: list[Pair], env: dict[str, str]) -> list[dict[str, object]]:
    observations: list[dict[str, object]] = []
    for pair in schedule:
        for arm in pair.order:
            argv = study.argv(pair, arm)
            with tempfile.TemporaryDirectory(prefix="criterion-calibration-") as temporary:
                started = datetime.now(UTC).isoformat()
                start = time.perf_counter_ns()
                directory = Path(temporary).resolve(strict=True)
                settings_file = directory / "effective-settings.json"
                sample_env = ChainMap({"CRITERION_HOME": str(directory), "RRT_CALIBRATION_SETTINGS": str(settings_file)}, env)
                capture(root, argv, sample_env, study.settings.timeout)
                elapsed = time.perf_counter_ns() - start
                if not settings_file.exists():
                    raise ValueError(f"calibration harness did not record effective Criterion settings for {pair.case.id}")
                with _path(directory, settings_file.name).open("rb") as stream:
                    data = stream.read(16385)
                if len(data) > 16384:
                    raise ValueError("effective Criterion settings exceed the size limit")
                effective = _load_json(data, "effective Criterion settings")
                study.verify_settings(pair, effective)
                sample = collect_complete_sample(directory, "new", study.policy(pair.case))
            observations.append(
                dict(
                    protocol=pair.protocol,
                    case=pair.case.id,
                    kind=pair.kind,
                    arm=arm,
                    argv=list(argv),
                    started=started,
                    elapsed_ns=elapsed,
                    effective_settings=effective,
                    sample=_sample_document(sample),
                )
            )
    return observations


def _run_sessions(
    root: Path,
    study: Study,
    env: dict[str, str],
    journal: Checkpoint,
    fingerprint: str,
    session: str | None,
    series: bool,
    verify_inputs: Callable[[], None],
) -> dict[str, object]:
    accepted = journal.read()
    completed = [name for name in study.settings.sessions if name in accepted]
    if completed != list(study.settings.sessions[: len(completed)]):
        raise ValueError("missing earlier independent calibration session")
    selected = list(study.settings.sessions) if series else completed.copy()
    if session is not None and session not in accepted:
        if session != study.settings.sessions[len(completed)]:
            raise ValueError(f"next independent session is {study.settings.sessions[len(completed)]}")
        selected.append(session)
    rows: list[Result] = []
    first_controls = None
    trial_families = None
    for name in selected:
        if name.startswith("trial-") and trial_families is None:
            trial_families = qualify(study, rows).eligible
            if not trial_families:
                if series and name not in accepted:
                    break
                raise ValueError("longer reference sessions did not verify the declared slowdown and stability required for trial admission")
        schedule = study.schedule(name, trial_families=trial_families)
        record: dict[str, object]
        if name in accepted:
            record = accepted[name]
            proofs = verify_controls(record.get("control_outputs"), schedule, first_controls)
        else:
            record = {"session": name, "identity": fingerprint}
            if study.settings.series:
                record["host_readiness"] = study.settings.series.prepare(root, name, env)
            proofs = verify_controls(_controls(root, study, schedule, env), schedule, first_controls)
            record.update(control_outputs=proofs, observations=_collect(root, study, schedule, env))
        if study.settings.series:
            study.settings.series.verify(record.get("host_readiness"))
        rows.extend(results(study, name, record, fingerprint, schedule))
        if first_controls is None:
            first_controls = proofs
        if name not in accepted:
            verify_inputs()
            journal.accept(name, record)
            completed.append(name)
    return report(study, rows, completed)


def calibrate(root: Path, configuration: str, checkpoint: str, *, session: str | None, resume: bool, series: bool = False) -> bytes:
    """Acquire the selected session or series, or replay accepted evidence offline."""
    root = root.resolve(strict=True)
    config = _path(root, configuration)
    declaration = config.read_bytes()
    parsed = parse(declaration)
    path = _path(root, checkpoint, directory=True)
    if session is not None and (series or session not in parsed.settings.sessions):
        raise ValueError(f"unknown or conflicting session; select one of {', '.join(parsed.settings.sessions)}")
    reporting = session is None and not series
    supplier = _supplier(root)
    common = {"schema": SCHEMA, "plan": tomllib.loads(declaration.decode("utf-8")), "plan_sha256": sha256(declaration), "supplier": supplier}
    env = _environment(cargo=isinstance(parsed, CargoStudy))
    identity = {}
    if reporting or resume:
        header = _object(_load_json(_path(root, f"{checkpoint}/header.json").read_bytes(), "checkpoint header"), "checkpoint header")
        identity = _object(header.get("identity"), "calibration identity")
        if any(identity.get(k) != v for k, v in common.items()):
            raise ValueError("checkpoint identity changed: calibration plan or supplier differs from checkpoint")
    elif path.exists():
        raise ValueError("checkpoint already exists; use --resume or a new path for a fresh run")
    elif session is not None and session != parsed.settings.sessions[0]:
        raise ValueError(f"next independent session is {parsed.settings.sessions[0]}")

    with ExitStack() as cleanup:
        inputs = {}
        build_sources = None
        if isinstance(parsed, CargoStudy):
            if reporting or resume:
                artifacts = identity.get("cargo_artifacts")
            else:
                build_sources = _sources(root, parsed)
                directory = Path(tempfile.mkdtemp(prefix=f"{path.name}.cargo-", dir=path.parent))
                cleanup.callback(shutil.rmtree, directory)
                artifacts = parsed.cargo.build(root, directory, env, parsed.targets)
            study = parsed.bind_artifacts(artifacts)
            common["cargo_artifacts"] = artifacts
        else:
            study = parsed
        if not reporting:
            inputs = _inputs(root, study, env)
            if build_sources is not None and inputs["inputs"] != build_sources:
                raise ValueError("calibration inputs changed during the Cargo build")
            version = capture(root, study.settings.toolchain, env, study.settings.timeout)
            if not version.strip():
                raise ValueError("toolchain probe must identify the effective toolchain")
            if study.cargo:
                common["cargo_version"] = capture(root, ("cargo", "--version", "--verbose"), env, study.settings.timeout).decode().strip()
                common["rustc_version"] = capture(root, ("rustc", "--version", "--verbose"), env, study.settings.timeout).decode().strip()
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

        def verify_inputs() -> None:
            if config.read_bytes() != declaration or _inputs(root, study, env) != inputs or _supplier(root) != supplier:
                raise ValueError("calibration inputs changed during the session")

        fingerprint = sha256(deterministic_json(identity))
        with open_checkpoint(path, identity, study.settings.sessions, resume=resume or reporting) as journal:
            # The durable header now owns the fresh build directory, including
            # when a later control, workload or host check interrupts the series.
            cleanup.pop_all()
            outcome = _run_sessions(root, study, env, journal, fingerprint, session, series, verify_inputs)
            return deterministic_json({"schema": SCHEMA, "identity": identity, **outcome})
