"""Score independent paired sessions against their predeclared calibration plan."""

import base64
import json
import math
from collections import defaultdict
from dataclasses import asdict, dataclass
from statistics import NormalDist, median

from research_repo_tools.calibration_plan import Study
from research_repo_tools.complete_runs import _parse_complete_sample
from research_repo_tools.criterion import _positive
from research_repo_tools.evidence import _object


@dataclass(frozen=True, slots=True)
class Result:
    session: str
    protocol: str
    family: str
    case: str
    kind: str
    ratio: float
    drift: float
    wall_ns: int


def results(study: Study, session: str, record: dict[str, object], identity: str) -> list[Result]:
    """Verify order, policy and raw inventory before extracting any outcome."""
    if record.get("session") != session or record.get("identity") != identity:
        raise ValueError("session or calibration settings differ")
    proofs = _object(record.get("control_outputs"), "result controls", {case.id for case in study.cases})
    if any(not isinstance(proof, str) or not base64.b64decode(proof, validate=True).strip() for proof in proofs.values()):
        raise ValueError("missing calibration result control")
    observed = record.get("observations")
    if not isinstance(observed, list):
        raise ValueError("expected ordered calibration observations")
    schedule = study.schedule(session)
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
            elapsed = item.get("elapsed_ns")
            if type(elapsed) is not int or elapsed <= 0:
                raise ValueError("invalid calibration wall time")
            wall += elapsed
            sample = _parse_complete_sample(item.get("sample"))
            if sample.policy != study.policy(pair.case):
                raise ValueError("observed Criterion settings differ from calibration plan")
            (case,) = sample.cases
            points[arm] = case.estimate("median").point
            raw = json.loads(case.sample)
            costs = [t / n for t, n in zip(raw["times"], raw["iters"], strict=True)]
            half = len(costs) // 2
            drift_ratio = _positive(median(costs[-half:]) / median(costs[:half]), "calibration drift ratio")
            drifts.append(abs(drift_ratio - 1))
        ratio = _positive(points["comparison"] / points["baseline"], "calibration median ratio")
        rows.append(Result(session, pair.protocol, pair.case.family, pair.case.id, pair.kind, ratio, max(drifts), wall))
    return rows


def references_verified(study: Study, rows: list[Result]) -> bool:
    reference = [r for r in rows if r.protocol == "reference"]
    return len(reference) == study.references * len(study.cases) and all(
        study.target - study.tolerance <= r.ratio - 1 <= study.target + study.tolerance and r.drift <= study.drift for r in reference
    )


def _rate(count: int, total: int, z: float) -> tuple[float | None, float, float]:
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
    verified = references_verified(study, rows)
    groups = defaultdict(list)
    for row in rows:
        groups[row.protocol, row.family, row.kind, row.session].append(row)
    z = NormalDist().inv_cdf((1 + study.confidence) / 2)
    estimates = []
    for protocol in study.protocols:
        for family in sorted({case.family for case in study.cases}):
            eligible = verified
            rates = {}
            for kind in ("control", "slowdown"):
                sessions = [group for (p, f, k, _), group in groups.items() if (p, f, k) == (protocol, family, kind)]
                count = sum((any if kind == "control" else all)(r.ratio > 1 and r.ratio >= 1 + study.threshold for r in group) for group in sessions)
                rate, low, high = _rate(count, len(sessions), z)
                eligible &= len(sessions) == study.trials and all(r.drift <= study.drift for group in sessions for r in group)
                eligible &= high <= study.false_alarm if kind == "control" else low >= study.detection
                rates[kind] = dict(
                    count=count, sessions=len(sessions), rate=rate, lower=low, upper=high, wall_ns=sum(r.wall_ns for group in sessions for r in group)
                )
            estimates.append(dict(protocol=protocol, family=family, decision="meets-targets" if eligible else "inconclusive", rates=rates))
    return dict(
        reference_verified=verified,
        planned_sessions=study.sessions,
        completed_sessions=completed,
        estimates=estimates,
        pairs=[asdict(r) | {"artifact": f"unit-{r.session}.json"} for r in rows],
    )
