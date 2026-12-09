"""Predeclared Criterion protocols, paired decisions and independent session order."""

import random
import tomllib
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from research_repo_tools.calibration_cargo import Cargo, environment
from research_repo_tools.calibration_series import Series
from research_repo_tools.command_timing import _argv, _deadline, _integer
from research_repo_tools.complete_runs import CompletePolicy
from research_repo_tools.criterion import _positive
from research_repo_tools.evidence import _object, _string, deterministic_json
from research_repo_tools.measurement import _strings
from research_repo_tools.publication_config import _table
from research_repo_tools.release_policy import _relative_path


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
class RunnableCase:
    id: str
    family: str
    baseline: tuple[str, ...]
    slowdown: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.baseline or not self.slowdown or not self.baseline[0] or not self.slowdown[0]:
            raise ValueError("runnable calibration cases require an executable in both arms")


@dataclass(frozen=True, slots=True)
class CargoTargetCase:
    id: str
    family: str
    target: str


@dataclass(frozen=True, slots=True)
class NativeControl:
    args: tuple[str, ...]
    env: dict[str, str]
    prefix: str | None

    def result(self, output: bytes, case: str) -> bytes:
        if self.prefix is None:
            return output
        prefix = self.prefix.replace("{case}", case).encode()
        matches = [line[len(prefix) :] for line in output.splitlines() if line.startswith(prefix)]
        if len(matches) != 1:
            raise ValueError(f"expected one native result line for {case}")
        return matches[0]


type PairKind = Literal["control", "slowdown"]


@dataclass(frozen=True, slots=True)
class Pair:
    protocol: str
    case: RunnableCase
    kind: PairKind
    order: tuple[str, str]


@dataclass(frozen=True, slots=True)
class StudySettings:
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
    inputs: tuple[str, ...]
    toolchain: tuple[str, ...]
    control: tuple[str, ...] | NativeControl
    qualification: Literal["study", "family"] = "study"
    series: Series | None = None

    @property
    def sessions(self) -> tuple[str, ...]:
        return tuple(f"{kind}-{i + 1}" for kind, count in (("reference", self.references), ("trial", self.trials)) for i in range(count))


@dataclass(frozen=True, slots=True)
class CargoStudy:
    settings: StudySettings
    cargo: Cargo
    cases: tuple[CargoTargetCase, ...]

    @property
    def targets(self) -> set[str]:
        return {case.target for case in self.cases}

    def bind_artifacts(self, artifacts: object) -> Study:
        arms = _object(artifacts, "Cargo artifacts", {"baseline", "slowdown"})
        commands = {
            name: {key: (_relative_path(_string(path, "Cargo executable")),) for key, path in _object(targets, "built targets", self.targets).items()}
            for name, targets in arms.items()
        }
        cases = tuple(RunnableCase(case.id, case.family, commands["baseline"][case.target], commands["slowdown"][case.target]) for case in self.cases)
        return Study(self.settings, cases, self.cargo)


@dataclass(frozen=True, slots=True)
class Study:
    settings: StudySettings
    cases: tuple[RunnableCase, ...]
    cargo: Cargo | None = None

    @property
    def families(self) -> frozenset[str]:
        return frozenset(case.family for case in self.cases)

    def schedule(self, session: str, *, trial_families: frozenset[str] | None = None) -> list[Pair]:
        rng = random.Random(f"{self.settings.seed}/{session}")
        reference = session.startswith("reference-")
        protocols = ("reference",) if reference else tuple(self.settings.protocols)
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

    def policy(self, case: RunnableCase) -> CompletePolicy:
        return CompletePolicy((case.id,), self.settings.samples, ("median",), self.settings.confidence)

    def windows(self, pair: Pair) -> Windows:
        return self.settings.reference if pair.protocol == "reference" else self.settings.protocols[pair.protocol]

    def verify_settings(self, pair: Pair, observed: object) -> None:
        windows = self.windows(pair)
        expected = {
            "case": pair.case.id,
            "warmup_ns": _nanoseconds(windows.warmup),
            "measurement_ns": _nanoseconds(windows.measurement),
            "sample_size": self.settings.samples,
            "resamples": self.settings.resamples,
            "confidence": self.settings.confidence,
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
            str(self.settings.samples),
            "--nresamples",
            str(self.settings.resamples),
            "--confidence-level",
            str(self.settings.confidence),
            "--exact",
            "--",
            pair.case.id,
        )


def parse(data: bytes) -> Study | CargoStudy:
    declaration = tomllib.loads(data.decode("utf-8"))
    cargo = Cargo.parse(declaration.pop("cargo")) if "cargo" in declaration else None
    series = Series.parse(declaration.pop("series")) if "series" in declaration else None
    native = None
    if "native-control" in declaration:
        if "control" in declaration:
            raise ValueError("select one native-control or custom control")
        settings = _table(declaration.pop("native-control"), "native-control", {"args"}, {"env", "result-prefix"})
        prefix = settings.get("result-prefix")
        if "result-prefix" in settings and (not isinstance(prefix, str) or not prefix.strip() or any(ord(char) < 32 for char in prefix)):
            raise ValueError("native result-prefix must be a nonempty single-line string")
        native = NativeControl(
            _strings(settings["args"], "native control arguments", nonempty=False),
            environment(settings.get("env", {})),
            prefix if isinstance(prefix, str) else None,
        )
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
        }
        | (set() if native else {"control"}),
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
    rows = raw["cases"]
    if not isinstance(rows, list):
        raise ValueError("calibration cases must be an array of tables")
    runnable: list[RunnableCase] = []
    targets: list[CargoTargetCase] = []
    for row in rows:
        case = _object(row, "case", {"id", "family"} | ({"target"} if cargo else {"baseline", "slowdown"}))
        case_id, family = _string(case["id"], "case ID"), _string(case["family"], "family")
        if cargo:
            target = _string(case["target"], "Cargo target alias")
            if target not in cargo.targets:
                raise ValueError(f"undeclared Cargo target {target}")
            targets.append(CargoTargetCase(case_id, family, target))
        else:
            runnable.append(RunnableCase(case_id, family, _argv(case["baseline"]), _argv(case["slowdown"])))
    if not rows or len({case.id for case in targets or runnable}) != len(rows):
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
    settings = StudySettings(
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
        _strings(raw["inputs"], "calibration inputs"),
        _argv(raw["toolchain"]),
        native if native is not None else _argv(raw["control"]),
        qualification,
        series,
    )
    return CargoStudy(settings, cargo, tuple(targets)) if cargo else Study(settings, tuple(runnable))
