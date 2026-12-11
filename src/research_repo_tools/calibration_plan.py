"""Predeclared Criterion protocols, paired decisions and independent session order."""

import random
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from types import MappingProxyType
from typing import Literal

from research_repo_tools._parsed_values import typed_entries
from research_repo_tools.calibration_cargo import Cargo, environment
from research_repo_tools.calibration_series import Series
from research_repo_tools.command_timing import _argv, _deadline, _integer
from research_repo_tools.complete_runs import CompletePolicy, UniformCount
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
    """Criterion warm-up and measurement durations in seconds."""

    warmup: float
    measurement: float

    def __post_init__(self) -> None:
        for field in ("warmup", "measurement"):
            seconds = _positive(getattr(self, field), field)
            _nanoseconds(seconds)
            object.__setattr__(self, field, seconds)

    @classmethod
    def parse(cls, value: object) -> Windows:
        """Require positive durations that round to representable, nonzero nanoseconds."""
        table = _object(value, "protocol", {"warmup", "measurement"})
        return cls(_positive(table["warmup"], "warmup"), _positive(table["measurement"], "measurement"))


@dataclass(frozen=True, slots=True)
class RunnableCase:
    """A Criterion case and family with executable commands for both build arms."""

    id: str
    family: str
    baseline: tuple[str, ...]
    slowdown: tuple[str, ...]

    def __post_init__(self) -> None:
        _string(self.id, "case ID")
        _string(self.family, "family")
        object.__setattr__(self, "baseline", _argv(self.baseline))
        object.__setattr__(self, "slowdown", _argv(self.slowdown))


@dataclass(frozen=True, slots=True)
class CargoTargetCase:
    """A calibration case bound to a declared Cargo target alias before compilation."""

    id: str
    family: str
    target: str

    def __post_init__(self) -> None:
        _string(self.id, "case ID")
        _string(self.family, "family")
        _string(self.target, "Cargo target alias")


@dataclass(frozen=True, slots=True)
class NativeControl:
    """Arguments and environment for checking that the two native builds return the same result."""

    args: tuple[str, ...]
    env: Mapping[str, str]
    prefix: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "args", _strings(self.args, "native control arguments", nonempty=False))
        object.__setattr__(self, "env", MappingProxyType(environment(dict(self.env))))
        if self.prefix is not None and (not isinstance(self.prefix, str) or not self.prefix.strip() or any(ord(char) < 32 for char in self.prefix)):
            raise ValueError("native result-prefix must be a nonempty single-line string")

    def result(self, output: bytes, case: str) -> bytes:
        """Return stdout verbatim, or the bytes following the unique configured prefix for this case."""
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
    """One comparison with its case, protocol, control or slowdown condition, and execution order."""

    protocol: str
    case: RunnableCase
    kind: PairKind
    order: tuple[str, str]


@dataclass(frozen=True, slots=True)
class StudySettings:
    """Sampling policy, qualification thresholds and execution settings shared across sessions."""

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
    protocols: Mapping[str, Windows]
    reference: Windows
    inputs: tuple[str, ...]
    toolchain: tuple[str, ...]
    control: tuple[str, ...] | NativeControl
    qualification: Literal["study", "family"] = "study"
    series: Series | None = None

    def __post_init__(self) -> None:
        _integer(self.seed, "seed", 0, 2**63 - 1)
        _integer(self.references, "reference sessions", 2, 10000)
        _integer(self.trials, "trial sessions", 1, 10000)
        _integer(self.samples, "sample size", 10, 100000)
        _integer(self.resamples, "resamples", 1, 10**9)
        for field in ("target", "tolerance", "threshold", "drift", "confidence", "detection"):
            _positive(getattr(self, field), field)
        if type(self.false_alarm) not in (int, float):
            raise ValueError("max-false-alarm must be a rate")
        _deadline(self.timeout)
        if self.qualification not in ("study", "family"):
            raise ValueError("qualification must be study or family")
        object.__setattr__(self, "inputs", _strings(self.inputs, "calibration inputs"))
        object.__setattr__(self, "toolchain", _argv(self.toolchain))
        if not isinstance(self.control, NativeControl):
            object.__setattr__(self, "control", _argv(self.control))
        protocols = dict(self.protocols)
        if "reference" in protocols or len(protocols) < 2:
            raise ValueError("declare at least two protocols with names distinct from reference")
        if not isinstance(self.reference, Windows):
            raise ValueError("calibration reference requires timing windows")
        for name, window in protocols.items():
            _string(name, "protocol name")
            if not isinstance(window, Windows):
                raise ValueError("calibration protocols require timing windows")
            if _nanoseconds(window.measurement) >= _nanoseconds(self.reference.measurement) or _nanoseconds(window.warmup) > _nanoseconds(
                self.reference.warmup
            ):
                raise ValueError("reference runs require a longer measurement and at least as much warm-up as every protocol")
        if self.tolerance >= self.target:
            raise ValueError("reference tolerance must leave a strictly positive slowdown")
        if not 1 < 1 + self.confidence < 2 or not 0 <= self.false_alarm <= 1 or not 0 < self.detection <= 1:
            raise ValueError("invalid calibration confidence or rate target")
        object.__setattr__(self, "protocols", MappingProxyType(protocols))

    @property
    def sessions(self) -> tuple[str, ...]:
        """Return numbered reference sessions followed by numbered trials."""
        return tuple(f"{kind}-{i + 1}" for kind, count in (("reference", self.references), ("trial", self.trials)) for i in range(count))


@dataclass(frozen=True, slots=True)
class CargoStudy:
    """A study whose target aliases still need executables from both Cargo builds."""

    settings: StudySettings
    cargo: Cargo
    cases: tuple[CargoTargetCase, ...]

    def __post_init__(self) -> None:
        cases = typed_entries(self.cases, CargoTargetCase, "calibration cases")
        if not cases or len({case.id for case in cases}) != len(cases):
            raise ValueError("calibration requires unique case IDs")
        for case in cases:
            if case.target not in self.cargo.targets:
                raise ValueError(f"undeclared Cargo target {case.target}")
        object.__setattr__(self, "cases", cases)

    @property
    def targets(self) -> set[str]:
        """Return the distinct target aliases needed to run the declared cases."""
        return {case.target for case in self.cases}

    def bind_artifacts(self, artifacts: object) -> Study:
        """Bind root-relative executables from both build arms to each case in declaration order."""
        arms = _object(artifacts, "Cargo artifacts", {"baseline", "slowdown"})
        commands = {
            name: {key: (_relative_path(_string(path, "Cargo executable")),) for key, path in _object(targets, "built targets", self.targets).items()}
            for name, targets in arms.items()
        }
        cases = tuple(RunnableCase(case.id, case.family, commands["baseline"][case.target], commands["slowdown"][case.target]) for case in self.cases)
        return Study(self.settings, cases, self.cargo)


@dataclass(frozen=True, slots=True)
class Study:
    """A calibration study with executable cases and a reproducible session schedule."""

    settings: StudySettings
    cases: tuple[RunnableCase, ...]
    cargo: Cargo | None = None

    def __post_init__(self) -> None:
        cases = typed_entries(self.cases, RunnableCase, "calibration cases")
        if not cases or len({case.id for case in cases}) != len(cases):
            raise ValueError("calibration requires unique case IDs")
        object.__setattr__(self, "cases", cases)

    @property
    def families(self) -> frozenset[str]:
        """Return the distinct family names represented by the cases."""
        return frozenset(case.family for case in self.cases)

    def schedule(self, session: str, *, trial_families: frozenset[str] | None = None) -> list[Pair]:
        """Randomize pairs from the study seed and session name, then filter trials to the requested families."""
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
        """Require one median estimate for the case at the declared sample count and confidence level."""
        return CompletePolicy((case.id,), sampling=UniformCount(self.settings.samples), statistics=("median",), confidence_level=self.settings.confidence)

    def windows(self, pair: Pair) -> Windows:
        """Return the reference or trial timing windows selected by this pair."""
        return self.settings.reference if pair.protocol == "reference" else self.settings.protocols[pair.protocol]

    def verify_settings(self, pair: Pair, observed: object) -> None:
        """Reject observed timing windows or sampling settings that differ from this pair's declaration."""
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
        """Build the literal Criterion command for one arm, selecting the slowdown executable only for a slowdown comparison."""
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
    """Parse a UTF-8 TOML calibration declaration into a runnable study or one awaiting Cargo artifacts."""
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
    reference = Windows.parse(raw["reference"])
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
            targets.append(CargoTargetCase(case_id, family, target))
        else:
            runnable.append(RunnableCase(case_id, family, _argv(case["baseline"]), _argv(case["slowdown"])))
    target, tolerance = (_positive(raw[key], key) for key in ("target-slowdown", "reference-tolerance"))
    confidence = _positive(raw["confidence"], "confidence")
    alarm = raw["max-false-alarm"]
    false_alarm = 0.0 if type(alarm) in (int, float) and alarm == 0 else _positive(alarm, "max-false-alarm")
    detection = _positive(raw["min-detection"], "min-detection")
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
