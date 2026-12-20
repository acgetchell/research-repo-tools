"""Score independent paired sessions against their predeclared calibration plan."""

import base64
import json
import math
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from statistics import NormalDist, mean

from research_repo_tools.calibration_plan import Pair, PairKind, Study
from research_repo_tools.complete_runs import _parse_complete_sample
from research_repo_tools.criterion import _positive
from research_repo_tools.evidence import _object, _string


@dataclass(frozen=True, slots=True)
class Result:
    """A paired observation with the comparison-to-baseline median ratio, maximum within-arm drift and total wall time in nanoseconds."""

    session: str
    protocol: str
    family: str
    case: str
    kind: PairKind
    ratio: float
    drift: float
    wall_ns: int


def verify_controls(value: object, schedule: list[Pair], original: dict[str, object] | None) -> dict[str, object]:
    """Return the encoded control outputs after checking every scheduled case against the first session when supplied."""
    proofs = _object(value, "result controls", {pair.case.id for pair in schedule})
    if any(not isinstance(proof, str) or not base64.b64decode(proof, validate=True).strip() for proof in proofs.values()):
        raise ValueError("missing calibration result control")
    if original is not None and any(original[case] != proof for case, proof in proofs.items()):
        raise ValueError("calibration result controls differ between sessions")
    return proofs


def _middle_costs(costs: list[float]) -> tuple[float, float]:
    """Sort the costs in place and return the observations bracketing the median."""
    costs.sort()
    return costs[(len(costs) - 1) // 2], costs[len(costs) // 2]


def results(study: Study, session: str, record: dict[str, object], identity: str, schedule: list[Pair]) -> list[Result]:
    """Verify order, policy and raw inventory before extracting any outcome."""
    if record.get("session") != session or record.get("identity") != identity:
        raise ValueError("session or calibration settings differ")
    observed = record.get("observations")
    if not isinstance(observed, list):
        raise ValueError("expected ordered calibration observations")
    if len(observed) != 2 * len(schedule):
        raise ValueError("incomplete paired session")
    rows = []
    for index, pair in enumerate(schedule):
        points = {}
        drifts = []
        wall = 0
        for offset, arm in enumerate(pair.order):
            item = _object(observed[2 * index + offset], "calibration observation")
            if (item.get("protocol"), item.get("kind"), item.get("case"), item.get("arm"), item.get("argv")) != (
                pair.protocol,
                pair.kind,
                pair.case.id,
                arm,
                list(study.argv(pair, arm)),
            ):
                raise ValueError("observed calibration command or order differs from plan")
            study.verify_settings(pair, item.get("effective_settings"))
            try:
                started = datetime.fromisoformat(_string(item.get("started"), "calibration start timestamp"))
            except ValueError as error:
                raise ValueError("invalid calibration start timestamp") from error
            if started.utcoffset() != UTC.utcoffset(None):
                raise ValueError("invalid calibration start timestamp: UTC required")
            elapsed = item.get("elapsed_ns")
            if type(elapsed) is not int or elapsed <= 0:
                raise ValueError("invalid calibration wall time")
            wall += elapsed
            sample = _parse_complete_sample(item.get("sample"))
            if sample.policy != study.policy(pair.case):
                raise ValueError("observed Criterion settings differ from calibration plan")
            (case,) = sample.cases
            median = case.estimate("median").point
            raw = json.loads(case.sample)
            costs = [float(t) / float(n) for t, n in zip(raw["times"], raw["iters"], strict=True)]
            half = len(costs) // 2
            first, last = mean(_middle_costs(costs[:half])), mean(_middle_costs(costs[-half:]))
            low, high = _middle_costs(costs)
            midpoint = mean((low, high))
            # Criterion linearly interpolates the 50th percentile in binary64.
            # Its last bit can differ from a single correctly rounded midpoint.
            if median != low + (high - low) * 0.5 and median != midpoint:
                raise ValueError(f"{case.full_id}: Criterion median differs from raw sample")
            points[arm] = midpoint
            drift = abs(last - first) / first
            if not math.isfinite(drift):
                raise ValueError("calibration drift exceeds the finite floating-point range")
            drifts.append(drift)
        ratio = _positive(points["comparison"] / points["baseline"], "calibration median ratio")
        rows.append(Result(session, pair.protocol, pair.case.family, pair.case.id, pair.kind, ratio, max(drifts), wall))
    return rows


@dataclass(frozen=True, slots=True)
class Qualification:
    """Verified reference families, families admitted to trials, and per-family failure details."""

    verified: frozenset[str]
    eligible: frozenset[str]
    failures: dict[str, list[dict[str, object]]]


def qualify(study: Study, rows: list[Result]) -> Qualification:
    """Apply the predeclared admission rule to the verified reference inventory."""
    reference = [row for row in rows if row.protocol == "reference"]
    failures: dict[str, list[dict[str, object]]] = {family: [] for family in study.families}
    # Round each inclusive boundary once, just as the measured ratio is rounded.
    target, tolerance = study.settings.target, study.settings.tolerance
    lower_ratio = math.fsum((1.0, target, -tolerance))
    try:
        upper_ratio = math.fsum((1.0, target, tolerance))
    except OverflowError:
        upper_ratio = math.inf  # Every finite ratio is below this bound.
    for row in reference:
        failed = []
        if row.ratio <= 1 or not lower_ratio <= row.ratio <= upper_ratio:
            failed.append("slowdown")
        if row.drift > study.settings.drift:
            failed.append("drift")
        if failed:
            failures[row.family].append(dict(case=row.case, session=row.session, failed=failed, slowdown=row.ratio - 1, drift=row.drift))
    complete = len(reference) == study.settings.references * len(study.cases)
    verified = frozenset(family for family, reasons in failures.items() if complete and not reasons)
    eligible = verified if study.settings.qualification == "family" or verified == study.families else frozenset()
    return Qualification(verified, eligible, failures)


def _critical_value(confidence: float) -> float:
    """Return the two-sided normal critical value without losing a small tail or central probability."""
    z = -NormalDist().inv_cdf((1 - confidence) / 2)
    if confidence < 0.5:
        # Refine against the central probability directly. Forming the tail
        # via 1 - confidence can discard most of a tiny confidence level.
        derivative = math.sqrt(2 / math.pi) * math.exp(-z * z / 2)
        z += (confidence - math.erf(z / math.sqrt(2))) / derivative
    return z


def _rate(count: int, total: int, z: float) -> tuple[float | None, float, float]:
    """Return the observed rate and Wilson score bounds (doi:10.2307/2276774). An empty sample yields (None, 0.0, 1.0)."""
    if not total:
        return None, 0.0, 1.0
    p = count / total
    z2 = z**2
    if count == 0:
        return 0.0, 0.0, z2 / (total + z2)
    if count == total:
        # Even a perfect finite sample leaves a nonempty lower tail.
        return 1.0, min(math.nextafter(1.0, 0.0), total / (total + z2)), 1.0
    center = (count + z2 / 2) / (total + z2)
    half = z * math.sqrt(total * p * (1 - p) + z2 / 4) / (total + z2)
    return p, max(0.0, center - half), min(1.0, center + half)


def report(study: Study, rows: list[Result], completed: list[str]) -> dict[str, object]:
    """Summarize paired sessions by protocol and family, with decision rates, confidence bounds and the reference qualification."""
    qualification = qualify(study, rows)
    groups = defaultdict(list)
    for row in rows:
        groups[row.protocol, row.family, row.kind, row.session].append(row)
    z = _critical_value(study.settings.confidence)
    estimates = []
    for protocol in study.settings.protocols:
        for family in sorted(study.families):
            eligible = family in qualification.eligible
            rates = {}
            for kind in ("control", "slowdown"):
                sessions = [group for (p, f, k, _), group in groups.items() if (p, f, k) == (protocol, family, kind)]
                # Any false alarm counts against a control session. Detection requires every slowdown case to cross the threshold.
                session_detected = any if kind == "control" else all
                count = sum(session_detected(row.ratio > 1 and row.ratio >= 1 + study.settings.threshold for row in group) for group in sessions)
                rate, low, high = _rate(count, len(sessions), z)
                eligible &= len(sessions) == study.settings.trials and all(r.drift <= study.settings.drift for group in sessions for r in group)
                eligible &= high <= study.settings.false_alarm if kind == "control" else low >= study.settings.detection
                rates[kind] = dict(
                    count=count, sessions=len(sessions), rate=rate, lower=low, upper=high, wall_ns=sum(r.wall_ns for group in sessions for r in group)
                )
            estimates.append(dict(protocol=protocol, family=family, decision="meets-targets" if eligible else "inconclusive", rates=rates))
    return dict(
        reference_verified=qualification.verified == study.families,
        qualification=study.settings.qualification,
        families={
            family: dict(reference_verified=family in qualification.verified, eligible=family in qualification.eligible, failures=failures)
            for family, failures in sorted(qualification.failures.items())
        },
        planned_sessions=study.settings.sessions,
        completed_sessions=completed,
        estimates=estimates,
        pairs=[asdict(r) | {"artifact": f"unit-{r.session}.json"} for r in rows],
    )
