"""Strict replay of scheduled paired-suite attempts and collection segments."""

import base64
import binascii
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from research_repo_tools._archive_paths import ArchivePaths
from research_repo_tools.benchmark_series import SeriesHistory
from research_repo_tools.complete_runs import _integer, _parse_complete_sample
from research_repo_tools.evidence import _object, _string, deterministic_json
from research_repo_tools.files import _entry_stat
from research_repo_tools.suite_measurement import SuiteMeasurementPlan
from research_repo_tools.suite_runs import _CompletedSource, _PreparedSource, _source

LIFECYCLE_SCHEMA = "research-repo-tools/trial-lifecycle/v1"
_FAILED_OUTPUT_BYTES = 16 * 1024 * 1024
_FAILED_OUTPUT_FILES = 4096


def capture_failed_output(directory: Path) -> dict[str, Any]:
    """Preserve bounded opaque failure bytes; never parse them as valid samples."""
    from research_repo_tools.publication import _path

    files: dict[str, str] = {}
    paths = ArchivePaths()
    total = 0
    try:
        if _entry_stat(directory) is None:
            return {"status": "absent", "files": files, "reason": "no output directory observed"}
        _path(directory.parent, directory.name, directory=True)

        def fail(error: OSError) -> None:
            raise error

        for root, directories, names in directory.walk(on_error=fail):
            for name in (*directories, *names):
                path = root / name
                _path(directory, path.relative_to(directory).as_posix(), directory=name in directories)
            for name in sorted(names):
                path = root / name
                relative = path.relative_to(directory).as_posix()
                paths.add(relative, directory=False)
                if len(files) >= _FAILED_OUTPUT_FILES:
                    raise ValueError("failed-output file bound exceeded")
                with path.open("rb") as source:
                    data = source.read(_FAILED_OUTPUT_BYTES - total + 1)
                if total + len(data) > _FAILED_OUTPUT_BYTES:
                    raise ValueError("failed-output byte bound exceeded")
                total += len(data)
                files[relative] = base64.b64encode(data).decode("ascii")
        return {"status": "retained", "files": files, "reason": "opaque output observed after phase failure; excluded from accepted samples"}
    except (OSError, ValueError) as error:
        return {"status": "unavailable", "files": files, "reason": f"{type(error).__name__}: failed-output capture incomplete"}


def _validate_failed_output(value: object) -> None:
    from research_repo_tools.source_exports import _names

    raw = _object(value, "failed phase output", {"status", "files", "reason"})
    files = _object(raw["files"], "failed output files")
    _names(None, tuple(files))
    _string(raw["reason"], "failed-output reason")
    status = _string(raw["status"], "failed-output status")
    if status not in {"retained", "absent", "unavailable"} or len(files) > _FAILED_OUTPUT_FILES or (status == "absent" and files):
        raise ValueError("invalid failed-output capture status/inventory")
    total = 0
    for data in files.values():
        if not isinstance(data, str):
            raise ValueError("failed output bytes must be base64 strings")
        try:
            total += len(base64.b64decode(data, validate=True))
        except binascii.Error as error:
            raise ValueError("invalid failed-output encoding") from error
        if total > _FAILED_OUTPUT_BYTES:
            raise ValueError("failed-output byte bound exceeded")


@dataclass(frozen=True, slots=True)
class _Finished:
    at_ns: int


@dataclass(frozen=True, slots=True)
class _PhaseStart:
    name: str
    at_ns: int


@dataclass(frozen=True, slots=True)
class _PhaseFailed:
    start: _PhaseStart
    at_ns: int
    reason: str


@dataclass(frozen=True, slots=True)
class _PhaseComplete:
    start: _PhaseStart
    finished_ns: int
    observation: bytes


def _phase_outcome(event: dict[str, Any], start: _PhaseStart, at: int, prepared: _PreparedSource) -> _PhaseFailed | _PhaseComplete:
    if event["kind"] == "phase-failed":
        reason = _string(event["reason"], "phase failure reason")
        _validate_failed_output(event["output"])
        return _PhaseFailed(start, at, reason)
    completed = _CompletedSource(prepared.plan, start.name, _source(event["source"]), _parse_complete_sample(event["sample"]), prepared.selection)
    if not completed.matches_preparation(prepared.source):
        raise ValueError("recovery phase differs from independently prepared inputs")
    # Keep the original JSON values for exact comparison with the whole-pair commit.
    return _PhaseComplete(start, at, deterministic_json({"sample": event["sample"], "source": event["source"]}))


@dataclass(slots=True)
class _SuiteAttempt:
    name: str
    session: str
    started_ns: int
    order: tuple[str, ...]
    completed: list[_PhaseComplete] = field(default_factory=list)
    phase: _PhaseStart | _PhaseFailed | None = None


@dataclass
class TrialRecovery:
    """Trial state reconstructed by replaying checkpoint events in order."""

    units: list[dict[str, Any]] = field(default_factory=list)
    receipts: list[dict[str, Any]] = field(default_factory=list)
    prepared: dict[str, dict[str, _PreparedSource]] | None = None
    sessions: set[str] = field(default_factory=set)
    started: int = 0
    segment: Literal["closed", "open"] | _Finished = "closed"
    abandoned: int = 0
    segments: int = 0
    reused: list[str] = field(default_factory=list)

    @property
    def opened(self) -> bool:
        """Return whether the current trial segment has started and can accept more events."""
        return self.segment == "open"

    @property
    def finished(self) -> int | None:
        """Return the recorded finish timestamp in nanoseconds, or None until the segment finishes."""
        return self.segment.at_ns if isinstance(self.segment, _Finished) else None


def _event_timestamp(event: dict[str, Any], previous: int = 0) -> int:
    at = _integer(
        event["unit"].get("finished_ns")
        if event.get("kind") == "suite-complete" and isinstance(event.get("unit"), dict)
        else event.get("finished_ns", event.get("at_ns")),
        "recovery timestamp",
    )
    if at < previous:
        raise ValueError("recovery event intervals overlap or are reordered")
    return at


def replay_trial(events: list[Any], plan: SuiteMeasurementPlan, trial: int, *, complete: bool = False, history: SeriesHistory | None = None) -> TrialRecovery:
    """Derive a fixed completed prefix, never choose retained results by value."""
    if plan.schedule is None or type(trial) is not int or not 1 <= trial <= plan.schedule.trials:
        raise ValueError("recovery requires a trial in the declared schedule")
    order = plan.schedule.phases[trial - 1]
    state = TrialRecovery()
    pending: _SuiteAttempt | None = None
    previous = 0

    def session(value: object) -> str:
        if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{32}", value) is None or value in state.sessions:
            raise ValueError("recovery sessions must be unique collection identities")
        state.sessions.add(value)
        return value

    for value in events:
        event = _object(value, "trial lifecycle event")
        kind = event.get("kind")
        fields = {
            "segment": {"session", "at_ns", "prepared"},
            "suite-start": {"suite", "session", "at_ns"},
            "phase-start": {"phase", "at_ns"},
            "phase-complete": {"phase", "started_ns", "finished_ns", "sample", "source"},
            "phase-failed": {"phase", "started_ns", "at_ns", "reason", "output"},
            "suite-complete": {"unit"},
            "abandoned": {"at_ns", "reason"},
            "segment-end": {"at_ns"},
            "recovered-end": {"at_ns", "reason"},
        }
        if not isinstance(kind, str) or kind not in fields:
            raise ValueError("unknown trial lifecycle event")
        _object(event, "trial lifecycle event", {"trial", "kind", *fields[kind]})
        if type(event["trial"]) is not int or event["trial"] != trial or state.finished is not None:
            raise ValueError("recovery trial inventory/order differs")
        if "started_ns" in event:
            _integer(event["started_ns"], "recovery phase start")
        at = _event_timestamp(event, previous)
        previous = at
        if kind == "segment":
            if state.opened or pending is not None or len(state.units) == len(plan.suites):
                raise ValueError("invalid recovery segment transition")
            session(event["session"])
            raw_prepared = _object(event["prepared"], "prepared suite assertions", {s.name for s in plan.suites})
            prepared = {}
            for suite in plan.suites:
                observations = _object(raw_prepared[suite.name], "prepared phases")
                if not set(observations) <= {"baseline", "current"}:
                    raise ValueError("invalid recovery preparation phases")
                prepared[suite.name] = {
                    phase: _PreparedSource(
                        suite.measurement, phase, _source(source), plan.baseline_selection(suite.name, history) if phase == "baseline" else None
                    )
                    for phase, source in observations.items()
                }
            if state.prepared is not None and prepared != state.prepared:
                raise ValueError("recovery preparation assertions changed")
            state.prepared = prepared
            state.reused = [unit["name"] for unit in state.units]
            state.segment = "open"
            state.segments += 1
            if state.segments == 1:
                state.started = at
        elif kind == "recovered-end":
            if state.opened or pending is not None or len(state.units) != len(plan.suites) or not state.abandoned:
                raise ValueError("recovery finalization requires all committed pairs and a disclosed abandoned segment")
            _string(event["reason"], "recovery finalization reason")
            state.segment = _Finished(at)
        elif not state.opened:
            raise ValueError("recovery event outside a collection segment")
        elif kind == "suite-start":
            if pending is not None or len(state.units) >= len(plan.suites) or event["suite"] != plan.suites[len(state.units)].name:
                raise ValueError("recovery suites must form a contiguous completed prefix")
            name = plan.suites[len(state.units)].name
            assert state.prepared is not None
            pending = _SuiteAttempt(name, session(event["session"]), at, tuple(phase for phase in order if phase in state.prepared[name]))
        elif kind == "phase-start":
            if pending is None or pending.phase is not None:
                raise ValueError("invalid recovery phase start")
            index = len(pending.completed)
            if index >= len(pending.order) or event["phase"] != pending.order[index]:
                raise ValueError("recovery phase order differs from schedule")
            pending.phase = _PhaseStart(pending.order[index], at)
        elif kind in {"phase-complete", "phase-failed"}:
            if (
                pending is None
                or not isinstance(pending.phase, _PhaseStart)
                or (event["phase"], event["started_ns"]) != (pending.phase.name, pending.phase.at_ns)
            ):
                if kind == "phase-failed":
                    raise ValueError("failed phase lacks its original unresolved start")
                raise ValueError("recovery phase completion lacks its original start")
            assert state.prepared is not None
            outcome = _phase_outcome(event, pending.phase, at, state.prepared[pending.name][pending.phase.name])
            if isinstance(outcome, _PhaseFailed):
                pending.phase = outcome
            else:
                pending.completed.append(outcome)
                pending.phase = None
        elif kind == "suite-complete":
            unit = _object(event["unit"], "committed recovery suite")
            if (
                pending is None
                or pending.phase is not None
                or (unit.get("name"), unit.get("session"), _integer(unit.get("started_ns"), "suite start"))
                != (pending.name, pending.session, pending.started_ns)
            ):
                raise ValueError("committed recovery suite differs from its attempt")
            if tuple(phase.start.name for phase in pending.completed) != pending.order:
                raise ValueError("committed recovery suite lacks complete paired phases")
            observations = _object(unit.get("observations"), "committed observations", set(pending.order))
            if any(deterministic_json(observations[phase.start.name]) != phase.observation for phase in pending.completed):
                raise ValueError("committed recovery raw observations changed")
            state.units.append(unit)
            state.receipts.extend(
                {"suite": pending.name, "phase": phase.start.name, "started_ns": phase.start.at_ns, "finished_ns": phase.finished_ns}
                for phase in pending.completed
            )
            pending = None
        elif kind == "abandoned":
            _string(event["reason"], "abandonment reason")
            state.abandoned += 1
            state.segment = "closed"
            pending = None
        elif kind == "segment-end":
            if pending is not None or len(state.units) != len(plan.suites):
                raise ValueError("recovery segment ended before all paired suites committed")
            state.segment = _Finished(at)
    if complete and state.finished is None:
        raise ValueError("incomplete trial recovery lifecycle")
    return state
