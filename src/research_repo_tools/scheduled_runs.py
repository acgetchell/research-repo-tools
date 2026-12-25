"""Versioned declared trial slots with observed execution and recovery receipts.

The outer evidence binds a declaration and original v4 bytes. It never pools
Criterion samples or fabricates a receipt for a historical acquisition.
"""

import base64
import binascii
import re
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from research_repo_tools.benchmark_series import SeriesPair
from research_repo_tools.complete_runs import RUN_SCHEMA_V5, _array, _integer, _run_digest
from research_repo_tools.criterion import _markdown_text
from research_repo_tools.evidence import Evidence, Provenance, _load_json, _object, deterministic_json, parse_evidence, serialize_evidence
from research_repo_tools.measurement_checkpoints import GatedCheckpoint, open_checkpoint
from research_repo_tools.performance_progress import ProgressReporter
from research_repo_tools.release_pairs import ReleasePair
from research_repo_tools.source_exports import capture_source
from research_repo_tools.suite_measurement import SuiteMeasurementPlan, _acquisition_guard, _measure_suites, _source_record, parse_suite_plan
from research_repo_tools.suite_runs import SUITE_RUN_SCHEMA, _parse_suite, _ParsedSuite, _require_release_comparison, _Sources, _suite_body
from research_repo_tools.trial_recovery import LIFECYCLE_SCHEMA, TrialRecovery, _event_timestamp, replay_trial

__all__ = ["SCHEDULED_RUN_SCHEMA", "ScheduledRun", "parse_scheduled_run", "select_trial"]

SCHEDULED_RUN_SCHEMA = RUN_SCHEMA_V5


@dataclass(frozen=True, slots=True)
class ScheduledRun:
    """Separate trials, with no implicit pooled phase or series view.

    Use ``select_trial`` and ``parse_suite_run`` to inspect a trial's views.
    """

    plan: SuiteMeasurementPlan
    trials: tuple[Evidence, ...]

    @property
    def harness_mode(self) -> str:
        """Return the harness mode declared for the scheduled acquisition."""
        return self.plan.harness_mode

    @property
    def schema(self) -> str:
        """Return the evidence schema used for scheduled trial runs."""
        return SCHEDULED_RUN_SCHEMA


def _decode(value: object) -> bytes:
    if not isinstance(value, str):
        raise ValueError("trial evidence bytes must be base64 strings")
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as error:
        raise ValueError("invalid trial evidence encoding") from error


@dataclass(frozen=True, slots=True)
class _ParsedTrial:
    suite: _ParsedSuite
    receipts: list[Any]
    lifecycle: tuple[TrialRecovery, list[Any]] | None


def parse_scheduled_run(evidence: Evidence) -> ScheduledRun:
    """Validate the retained trial plan, measurements, and source identities."""
    plan, trials = _scheduled_trials(evidence)
    return ScheduledRun(plan, tuple(trial.suite.evidence for trial in trials))


def _scheduled_trials(evidence: Evidence) -> tuple[SuiteMeasurementPlan, Iterator[_ParsedTrial]]:
    """Check the inventory up front. Consumers exhaust the trials before using the schedule."""
    raw = _object(_load_json(evidence.payload, "scheduled run"), "scheduled run", {"schema", "declaration", "trials"})
    if evidence.payload_schema != SCHEDULED_RUN_SCHEMA or raw["schema"] != SCHEDULED_RUN_SCHEMA:
        raise ValueError("requires complete-run v5 evidence")
    plan = parse_suite_plan(_object(raw["declaration"], "declaration"))
    if plan.schedule is None:
        raise ValueError("scheduled evidence requires schema-6 declaration")
    records = _array(raw["trials"], "trials")
    if len(records) != plan.schedule.trials:
        raise ValueError("trial inventory differs from schedule")
    return plan, map(_TrialParser(plan, evidence.sources).parse, records)


class _TrialParser:
    """Check consecutive trials against the same declaration, sources, and prior receipts."""

    def __init__(self, plan: SuiteMeasurementPlan, sources: _Sources | None = None) -> None:
        self.plan = plan
        self.declaration = deterministic_json(replace(plan, schedule=None, outputs=()).document())
        self.sources = sources
        self.sessions: set[str] = set()
        self.identities: set[str] = set()
        self.previous_end = 0
        self.observed_sources: tuple[tuple[str, str, Provenance], ...] | None = None

    def parse(self, value: object) -> _ParsedTrial:
        plan = self.plan
        assert plan.schedule is not None
        index = len(self.identities)
        order = plan.schedule.phases[index]
        record = _object(value, "trial")
        _object(
            record,
            "trial",
            {"trial", "session", "started_ns", "finished_ns", "order", "receipts", "payload", "manifest", "identity"}
            | ({"lifecycle"} if "lifecycle" in record else set()),
        )
        if type(record["trial"]) is not int or record["trial"] != index + 1 or record["order"] != list(order):
            raise ValueError("trial identity/order differs from schedule")
        if not isinstance(record["session"], str) or re.fullmatch(r"[0-9a-f]{32}", record["session"]) is None or record["session"] in self.sessions:
            raise ValueError("trial sessions must be unique collection identities")
        self.sessions.add(record["session"])
        started, ended = (_integer(record[key], key) for key in ("started_ns", "finished_ns"))
        if started < self.previous_end or ended < started:
            raise ValueError("trial intervals overlap or are reordered")
        payload, manifest = _decode(record["payload"]), _decode(record["manifest"])
        original = parse_evidence(payload, manifest)
        parsed = _parse_suite(original, declaration=self.declaration)
        run = parsed.run
        if run.current_only:
            raise ValueError("scheduled trials require paired suite runs")
        if self.sources is None:
            self.sources = original.sources
        elif original.sources != self.sources:
            raise ValueError("trial original source differs from envelope")
        identity = _run_digest(payload, manifest)
        if record["identity"] != identity or identity in self.identities:
            raise ValueError("duplicate or changed trial payload identity")
        self.identities.add(identity)
        sources = tuple(sorted((name, phase, source) for name, phase, _, source in run.observations))
        if self.observed_sources is not None and sources != self.observed_sources:
            raise ValueError("trial source/host/tool/environment observations changed")
        self.observed_sources = sources
        lifecycle = None
        if "lifecycle" in record:
            history = _object(record["lifecycle"], "trial lifecycle", {"schema", "events"})
            if history["schema"] != LIFECYCLE_SCHEMA:
                raise ValueError("unknown trial lifecycle schema")
            events = _array(history["events"], "trial lifecycle events")
            recovery = replay_trial(events, plan, index + 1, complete=True, history=run.history)
            if (
                (started, ended, record["session"]) != (recovery.started, recovery.finished, events[0]["session"])
                or deterministic_json(parsed.units) != deterministic_json(recovery.units)
                or record["receipts"] != recovery.receipts
                or parsed.reused != tuple(sorted(recovery.reused))
            ):
                raise ValueError("trial differs from committed recovery lifecycle")
            other_sessions = recovery.sessions - {record["session"]}
            if self.sessions & other_sessions:
                raise ValueError("recovery collection sessions are reused across trials")
            self.sessions.update(other_sessions)
            lifecycle = recovery, events
        expected_order = []
        for unit in parsed.units:
            if not started <= unit["started_ns"] <= unit["finished_ns"] <= ended or (lifecycle is None and unit["session"] in self.sessions):
                raise ValueError("trial unit session/interval differs")
            self.sessions.add(unit["session"])
            expected_order.extend((unit, phase) for phase in order if phase in unit["observations"])
        receipts = _array(record["receipts"], "phase receipts")
        if len(receipts) != len(expected_order):
            raise ValueError("phase receipt inventory differs")
        phase_end = started
        for item, (unit, phase) in zip(receipts, expected_order, strict=True):
            receipt = _object(item, "phase receipt", {"suite", "phase", "started_ns", "finished_ns"})
            first, last = (_integer(receipt[key], key) for key in ("started_ns", "finished_ns"))
            if (
                (receipt["suite"], receipt["phase"]) != (unit["name"], phase)
                or not unit["started_ns"] <= first <= last <= unit["finished_ns"]
                or first < phase_end
            ):
                raise ValueError("phase execution order/interval differs from schedule")
            phase_end = last
        self.previous_end = ended
        return _ParsedTrial(parsed, receipts, lifecycle)


def select_trial(evidence: Evidence, trial: int) -> Evidence:
    """Validate the whole acquisition before selecting one explicitly labeled trial."""
    run = parse_scheduled_run(evidence)
    if type(trial) is not int or not 1 <= trial <= len(run.trials):
        raise ValueError("trial selection is outside the declared schedule")
    return run.trials[trial - 1]


def validate_scheduled_policy(evidence: Evidence, plan: SuiteMeasurementPlan, *, release: bool = False) -> ScheduledRun:
    """Require the retained schedule and each trial to satisfy the selected measurement policy."""
    declared, trials = _scheduled_trials(evidence)
    suites = [trial.suite for trial in trials]
    if deterministic_json(declared.document()) != deterministic_json(plan.document()):
        raise ValueError("scheduled acquisition declaration changed")
    # Each trial already matched the base declaration of this exact schedule.
    if release:
        for suite in suites:
            _require_release_comparison(suite)
    return ScheduledRun(declared, tuple(suite.evidence for suite in suites))


def measure_schedule(
    root: Path,
    plan: SuiteMeasurementPlan,
    pair: ReleasePair,
    *,
    working_tree: bool,
    checkpoint: Path | GatedCheckpoint | None,
    resume: bool,
    progress: ProgressReporter,
    verify: Callable[[], None] | None,
) -> Evidence:
    """Collect each declared trial and retain its evidence independently.

    Resuming requires an explicit checkpoint whose plan, sources, environment, and trial order still match.
    """
    assert plan.schedule is not None
    base = replace(plan, schedule=None, outputs=())
    replay = partial(replay_trial, history=pair.history if isinstance(pair, SeriesPair) else None)
    if resume and checkpoint is None:
        raise ValueError("resume requires an explicit checkpoint")
    captures = {
        "baseline": capture_source(root, pair.baseline),
        "current": capture_source(root, "HEAD" if working_tree else pair.current, working_tree=working_tree),
    }
    ambient, unchanged = _acquisition_guard(captures, verify, context="scheduled acquisition")
    identity: dict[str, object] = {
        "declaration": plan.document(),
        "sources": {phase: source.provenance() for phase, source in captures.items()},
        "environment": ambient,
        **({"series-selection": pair.history.document()} if isinstance(pair, SeriesPair) else {}),
    }

    keys = plan._checkpoint_units()
    names = tuple(key for key in keys if key.startswith("trial-"))
    context = open_checkpoint(checkpoint, identity, keys, resume=resume, events=True) if checkpoint else nullcontext(None)
    with context as journal:
        with progress.stage("checkpoint"):
            retained = journal.read() if journal else {}
            events = journal.read_events() if journal else []
        lifecycle_enabled = journal is None or journal.events_enabled
        event_trials = [event.get("trial") for event in events]
        if any(type(trial) is not int or not 1 <= trial <= len(names) for trial in event_trials):
            raise ValueError("checkpoint recovery trial events are reordered or unknown")
        if event_trials != sorted(_integer(trial, "recovery trial") for trial in event_trials):
            raise ValueError("checkpoint recovery trial events are reordered or unknown")
        prefix = []
        for index, name in enumerate(names):
            marker = retained.get(f"started-{name}")
            expected_marker = {"trial": index + 1, **({"lifecycle": LIFECYCLE_SCHEMA} if lifecycle_enabled else {})}
            if name in retained:
                if len(prefix) != index or deterministic_json(marker) != deterministic_json(expected_marker):
                    raise ValueError("checkpoint trials must form a contiguous started/completed prefix")
                prefix.append(retained[name])
            elif marker is not None:
                if not lifecycle_enabled or index != len(prefix) or deterministic_json(marker) != deterministic_json(expected_marker):
                    raise ValueError("interrupted trial may contain unretained timings; preserve it and start a new acquisition")
        for index, name in enumerate(names):
            trial_events = [event for event in events if event["trial"] == index + 1]
            if trial_events and f"started-{name}" not in retained:
                raise ValueError("recovery events lack a started trial marker")
            if index < len(prefix):
                expected_events = _object(prefix[index].get("lifecycle", {}), "trial lifecycle").get("events", [])
                if deterministic_json(trial_events) != deterministic_json(expected_events):
                    raise ValueError("completed trial differs from checkpoint recovery journal")
            elif trial_events:
                if index != len(prefix):
                    raise ValueError("recovery trial events must form a contiguous prefix")
                replay(trial_events, plan, index + 1)
        parser = _TrialParser(plan)
        asserted_units = ()
        for index, retained_record in enumerate(prefix):
            trial = parser.parse(retained_record)
            if index == 0:
                asserted_units = trial.suite.units
        if prefix:
            # Re-run preparation against the retained units before accepting any work.
            _measure_suites(
                root,
                base,
                pair,
                working_tree=working_tree,
                progress=progress,
                verify=unchanged,
                asserted_units=asserted_units,
                reuse_assertions=True,
            )
        trials = list(prefix)
        result = None
        for index, order in enumerate(plan.schedule.phases):
            unchanged()
            if index >= len(prefix):
                marker = f"started-{names[index]}"
                if journal and marker not in retained:
                    journal.accept(marker, {"trial": index + 1, **({"lifecycle": LIFECYCLE_SCHEMA} if lifecycle_enabled else {})})
                trial_events = [event for event in events if event["trial"] == index + 1]
                if trial_events:
                    _event_timestamp(trial_events[0], parser.previous_end)
                recovery = replay(trial_events, plan, index + 1)
                receipts = list(recovery.receipts)

                def event(item: dict[str, Any]) -> None:
                    value = {"trial": index + 1, **item}
                    # Reject a backward clock step before it can poison the journal.
                    _event_timestamp(value, _event_timestamp(trial_events[-1]) if trial_events else parser.previous_end)
                    if journal:
                        journal.append_event(value)
                    trial_events.append(value)

                def prepared(observations: dict[str, dict[str, Provenance]]) -> None:
                    if recovery.prepared is not None:
                        expected = {name: {phase: record.source for phase, record in phases.items()} for name, phases in recovery.prepared.items()}
                        if observations != expected:
                            raise ValueError("checkpoint observations differ from interrupted trial preparation")
                    if recovery.finished is not None:
                        return
                    if recovery.opened:
                        event({"kind": "abandoned", "at_ns": time.time_ns(), "reason": "recovery observed an unclosed collection segment; finish time unknown"})
                    if len(recovery.units) == len(plan.suites):
                        event(
                            {
                                "kind": "recovered-end",
                                "at_ns": time.time_ns(),
                                "reason": "recovery finalized durable pairs; original collection finish time unknown",
                            }
                        )
                        return
                    observed = {name: {phase: _source_record(source) for phase, source in phases.items()} for name, phases in observations.items()}
                    event({"kind": "segment", "session": uuid.uuid4().hex, "at_ns": time.time_ns(), "prepared": observed})

                def phase_receipt(suite: str, phase: str, first: int, last: int) -> None:
                    receipts.append({"suite": suite, "phase": phase, "started_ns": first, "finished_ns": last})

                start = time.time_ns()
                try:
                    original = _measure_suites(
                        root,
                        base,
                        pair,
                        working_tree=working_tree,
                        progress=progress,
                        verify=unchanged,
                        phase_order=order,
                        on_phase=phase_receipt,
                        asserted_units=asserted_units,
                        retained_units=tuple(recovery.units),
                        on_prepared=prepared if lifecycle_enabled else None,
                        on_event=event if lifecycle_enabled and recovery.finished is None else None,
                    )
                    if lifecycle_enabled and replay(trial_events, plan, index + 1).finished is None:
                        event({"kind": "segment-end", "at_ns": time.time_ns()})
                except BaseException as error:
                    if lifecycle_enabled:
                        try:
                            # A failed append can leave a partial journal. Never
                            # append beyond it or reinterpret it as missing work.
                            if journal:
                                trial_events[:] = [item for item in journal.read_events() if item.get("trial") == index + 1]
                            state = replay(trial_events, plan, index + 1)
                            if state.opened:
                                event({"kind": "abandoned", "at_ns": time.time_ns(), "reason": type(error).__name__})
                        except BaseException as retention_error:
                            raise BaseExceptionGroup("acquisition and recovery retention failed", [error, retention_error]) from None
                    raise
                finish = time.time_ns()
                if lifecycle_enabled:
                    recovery = replay(trial_events, plan, index + 1, complete=True)
                    start, finish = recovery.started, recovery.finished
                    receipts = recovery.receipts
                    # Reconstruct from durable pairs, including when assembly
                    # failed after the last commit. Do not invent new unit bytes.
                    original = Evidence(
                        deterministic_json(
                            {
                                "schema": SUITE_RUN_SCHEMA,
                                "declaration": base.document(),
                                "units": recovery.units,
                                "reused": sorted(recovery.reused),
                            }
                        ),
                        SUITE_RUN_SCHEMA,
                        original.sources,
                    )
                payload, manifest = serialize_evidence(original)
                record: dict[str, object] = {
                    "trial": index + 1,
                    "session": trial_events[0]["session"] if lifecycle_enabled else uuid.uuid4().hex,
                    "started_ns": start,
                    "finished_ns": finish,
                    "order": list(order),
                    "receipts": receipts,
                    "payload": base64.b64encode(payload).decode("ascii"),
                    "manifest": base64.b64encode(manifest).decode("ascii"),
                    "identity": _run_digest(payload, manifest),
                    **({"lifecycle": {"schema": LIFECYCLE_SCHEMA, "events": trial_events}} if lifecycle_enabled else {}),
                }
                # Check the new record against its predecessors before committing it.
                asserted_units = parser.parse(record).suite.units
                trials.append(record)
            assert parser.sources is not None
            for phase, source in parser.sources:
                if dict(source.context)["source-export"] != captures[phase].provenance():
                    raise ValueError("retained trial source differs from independently captured input")
            if index == len(names) - 1:
                result = Evidence(
                    deterministic_json({"schema": SCHEDULED_RUN_SCHEMA, "declaration": plan.document(), "trials": trials}), SCHEDULED_RUN_SCHEMA, parser.sources
                )
                parse_scheduled_run(result)
            unchanged()
            if journal and index >= len(prefix):
                with progress.stage("checkpoint"):
                    journal.accept(names[index], trials[index])
        assert result is not None
        return result


def _scheduled_body(evidence: Evidence, split_trial_lines: Callable[[str], list[str]]) -> list[str]:
    """Render trial results separately without pooling within-phase samples."""
    plan, parsed = _scheduled_trials(evidence)
    trials = list(parsed)
    assert plan.schedule is not None
    schedule = plan.schedule.document()
    lines = [
        f"Acquisition schedule: {schedule['order']}; trials: {len(trials)}; seed: {schedule['seed']}.",
        "Each trial is retained separately. Within-phase samples are not independent trials; no pooled significance claim is made.",
    ]
    for index, (trial, order) in enumerate(zip(trials, plan.schedule.phases, strict=True), start=1):
        lines.extend(["", f"## Trial {index}: {' → '.join(order)}", ""])
        if trial.lifecycle is not None:
            recovery, events = trial.lifecycle
            lines.extend(
                [
                    f"Collection: {recovery.segments} segment(s); {recovery.abandoned} abandoned attempt(s). Validated abandoned phases are retained and excluded from accepted pairs; failed-output capture status is recorded.",
                    "These are completed campaign slots; recovery does not establish uninterrupted collection, independent trials, or absence of optional-stopping bias.",
                    "",
                ]
            )
            for event in events:
                if event["kind"] == "segment":
                    lines.append(f"- Collection segment `{event['session']}` started: {event['at_ns']} (Unix ns).")
                elif event["kind"] == "abandoned":
                    lines.append(f"- Abandonment observed: {event['at_ns']} (Unix ns); {_markdown_text(event['reason'])}.")
                elif event["kind"] == "phase-failed":
                    lines.append(f"- Failed {event['phase']} output: {event['output']['status']}; {len(event['output']['files'])} opaque file(s) retained.")
                elif event["kind"] == "recovered-end":
                    lines.append(f"- Recovery finalization observed: {event['at_ns']} (Unix ns); original collection finish unknown.")
        for receipt in trial.receipts:
            lines.append(f"- {receipt['suite']}/{receipt['phase']}: {receipt['started_ns']}–{receipt['finished_ns']} (Unix ns).")
        # Historical renderers split Unicode line separators within trial text.
        lines.extend(["", *split_trial_lines("\n".join(_suite_body(trial.suite)) + "\n")])
    return lines
