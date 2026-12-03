"""Predeclared Criterion protocols, paired decisions and independent session order."""

import random
import tomllib
from dataclasses import dataclass
from fractions import Fraction

from research_repo_tools.command_timing import _argv, _deadline, _integer
from research_repo_tools.complete_runs import CompletePolicy
from research_repo_tools.criterion import _positive
from research_repo_tools.evidence import _object, _string, deterministic_json
from research_repo_tools.measurement import _strings


def _nanoseconds(seconds: float) -> int:
    # Duration::from_secs_f64 rounds the exact binary value to the nearest nanosecond.
    value = round(Fraction(seconds) * 1_000_000_000)
    if not 0 < value < 2**64 * 1_000_000_000:
        raise ValueError("Criterion windows must round to a nonzero representable Rust Duration")
    return value


@dataclass(frozen=True, slots=True)
class Windows:
    warmup: float
    measurement: float

    @classmethod
    def parse(cls, value: object) -> Windows:
        table = _object(value, "protocol", {"warmup", "measurement"})
        windows = cls(_positive(table["warmup"], "warmup"), _positive(table["measurement"], "measurement"))
        _nanoseconds(windows.warmup)
        _nanoseconds(windows.measurement)
        return windows


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    family: str
    baseline: tuple[str, ...]
    slowdown: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Pair:
    protocol: str
    case: Case
    kind: str
    order: tuple[str, str]


@dataclass(frozen=True, slots=True)
class Study:
    seed: int
    references: int
    trials: int
    samples: int
    resamples: int
    confidence: float
    target: float
    tolerance: float
    threshold: float
    drift: float
    false_alarm: float
    detection: float
    timeout: float
    protocols: dict[str, Windows]
    reference: Windows
    cases: tuple[Case, ...]
    inputs: tuple[str, ...]
    toolchain: tuple[str, ...]
    control: tuple[str, ...]
    qualification: str = "study"

    @property
    def families(self) -> frozenset[str]:
        return frozenset(case.family for case in self.cases)

    @property
    def sessions(self) -> tuple[str, ...]:
        return tuple(f"{kind}-{i + 1}" for kind, count in (("reference", self.references), ("trial", self.trials)) for i in range(count))

    def schedule(self, session: str, *, trial_families: frozenset[str] | None = None) -> list[Pair]:
        rng = random.Random(f"{self.seed}/{session}")
        reference = session.startswith("reference-")
        protocols = ("reference",) if reference else tuple(self.protocols)
        pairs = []
        for protocol in protocols:
            for case in self.cases:
                for kind in ("slowdown",) if reference else ("control", "slowdown"):
                    order = ("baseline", "comparison") if rng.randrange(2) else ("comparison", "baseline")
                    pairs.append(Pair(protocol, case, kind, order))
        rng.shuffle(pairs)
        # Project the original randomization onto eligible families only after
        # drawing every pair's order and shuffling the complete session.
        if not reference and trial_families is not None:
            return [pair for pair in pairs if pair.case.family in trial_families]
        return pairs

    def policy(self, case: Case) -> CompletePolicy:
        return CompletePolicy((case.id,), self.samples, ("median",), self.confidence)

    def windows(self, pair: Pair) -> Windows:
        return self.reference if pair.protocol == "reference" else self.protocols[pair.protocol]

    def verify_settings(self, pair: Pair, observed: object) -> None:
        windows = self.windows(pair)
        expected = {
            "case": pair.case.id,
            "warmup_ns": _nanoseconds(windows.warmup),
            "measurement_ns": _nanoseconds(windows.measurement),
            "sample_size": self.samples,
            "resamples": self.resamples,
            "confidence": self.confidence,
        }
        if deterministic_json(observed) != deterministic_json(expected):
            raise ValueError(f"effective Criterion settings for {pair.case.id} differ from the declared {pair.protocol} protocol")

    def argv(self, pair: Pair, arm: str) -> tuple[str, ...]:
        command = pair.case.slowdown if arm == "comparison" and pair.kind == "slowdown" else pair.case.baseline
        windows = self.windows(pair)
        return (
            *command,
            "--bench",
            "--noplot",
            "--warm-up-time",
            str(windows.warmup),
            "--measurement-time",
            str(windows.measurement),
            "--sample-size",
            str(self.samples),
            "--nresamples",
            str(self.resamples),
            "--confidence-level",
            str(self.confidence),
            "--exact",
            "--",
            pair.case.id,
        )


def parse(data: bytes) -> Study:
    declaration = tomllib.loads(data.decode("utf-8"))
    qualification = declaration.pop("qualification", "study")
    if qualification not in ("study", "family"):
        raise ValueError("qualification must be study or family")
    raw = _object(
        declaration,
        "calibration",
        {
            "schema",
            "seed",
            "reference-sessions",
            "trial-sessions",
            "sample-size",
            "resamples",
            "confidence",
            "target-slowdown",
            "reference-tolerance",
            "decision-threshold",
            "max-drift",
            "max-false-alarm",
            "min-detection",
            "timeout",
            "protocols",
            "reference",
            "cases",
            "inputs",
            "toolchain",
            "control",
        },
    )
    _integer(raw["schema"], "schema", 1, 1)
    protocols = {_string(k, "protocol name"): Windows.parse(v) for k, v in _object(raw["protocols"], "protocols").items()}
    if "reference" in protocols or len(protocols) < 2:
        raise ValueError("declare at least two protocols with names distinct from reference")
    reference = Windows.parse(raw["reference"])
    if any(
        _nanoseconds(p.measurement) >= _nanoseconds(reference.measurement) or _nanoseconds(p.warmup) > _nanoseconds(reference.warmup)
        for p in protocols.values()
    ):
        raise ValueError("reference runs require a longer measurement and at least as much warm-up as every protocol")
    cases = []
    rows = raw["cases"]
    if not isinstance(rows, list):
        raise ValueError("calibration cases must be an array of tables")
    for row in rows:
        case = _object(row, "case", {"id", "family", "baseline", "slowdown"})
        cases.append(Case(_string(case["id"], "case ID"), _string(case["family"], "family"), _argv(case["baseline"]), _argv(case["slowdown"])))
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("calibration requires unique case IDs")
    target, tolerance = (_positive(raw[key], key) for key in ("target-slowdown", "reference-tolerance"))
    if tolerance >= target:
        raise ValueError("reference tolerance must leave a strictly positive slowdown")
    confidence = _positive(raw["confidence"], "confidence")
    alarm = raw["max-false-alarm"]
    false_alarm = 0.0 if type(alarm) in (int, float) and alarm == 0 else _positive(alarm, "max-false-alarm")
    detection = _positive(raw["min-detection"], "min-detection")
    if not 1 < 1 + confidence < 2 or max(false_alarm, detection) > 1:
        raise ValueError("invalid calibration confidence or rate target")
    return Study(
        _integer(raw["seed"], "seed", 0, 2**63 - 1),
        _integer(raw["reference-sessions"], "reference sessions", 2, 10000),
        _integer(raw["trial-sessions"], "trial sessions", 1, 10000),
        _integer(raw["sample-size"], "sample size", 10, 100000),
        _integer(raw["resamples"], "resamples", 1, 10**9),
        confidence,
        target,
        tolerance,
        _positive(raw["decision-threshold"], "decision threshold"),
        _positive(raw["max-drift"], "max drift"),
        false_alarm,
        detection,
        _deadline(raw["timeout"]),
        protocols,
        reference,
        tuple(cases),
        _strings(raw["inputs"], "calibration inputs"),
        _argv(raw["toolchain"]),
        _argv(raw["control"]),
        qualification,
    )
