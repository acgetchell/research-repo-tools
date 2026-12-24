"""Release-series declarations and selection from authenticated published tag trees."""

import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from research_repo_tools.evidence import _digest, _object, _string, deterministic_json, sha256
from research_repo_tools.release_discovery import _stable_history, _tag_version, normalize_tag
from research_repo_tools.release_pairs import ReleasePair
lazy from research_repo_tools.suite_measurement import SuiteMeasurementPlan


@dataclass(frozen=True, slots=True)
class BenchmarkSeries:
    """Consumer-owned scientific identity, inaugural tag and exact workload IDs by suite."""

    name: str
    first: str
    workloads: tuple[tuple[str, tuple[str, ...]], ...]

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9-]*", self.name) or normalize_tag(self.first) != self.first:
            raise ValueError("benchmark series requires a stable lowercase ID and canonical first release")
        from research_repo_tools.measurement import _strings

        workloads = tuple((_string(name, "series suite name"), tuple(sorted(_strings(group, name)))) for name, group in self.workloads)
        suites = [name for name, _ in workloads]
        cases = [case for _, group in workloads for case in group]
        if not suites or len(set(suites)) != len(suites) or len(set(cases)) != len(cases):
            raise ValueError("benchmark series requires nonempty unique suites and workload IDs")
        object.__setattr__(self, "workloads", tuple(sorted(workloads)))

    @property
    def declaration(self) -> str:
        """Return the stable path that identifies this series across release trees."""
        return f"benchmark-series/{self.name}.toml"

    def document(self) -> dict[str, Any]:
        """Serialize the stable identity and exact workload inventory in canonical order."""
        return {"id": self.name, "first-release": self.first, "workloads": {name: list(group) for name, group in self.workloads}}

    @classmethod
    def parse(cls, value: object) -> BenchmarkSeries:
        """Read the series declaration used in measurement configuration and retained evidence."""
        from research_repo_tools.measurement import _strings

        raw = _object(value, "benchmark-series", {"id", "first-release", "workloads"})
        workloads = _object(raw["workloads"], "series workload inventory")
        return cls(
            _string(raw["id"], "series ID"),
            _string(raw["first-release"], "first release"),
            tuple((name, _strings(group, name)) for name, group in workloads.items()),
        )


@dataclass(frozen=True, slots=True)
class PublishedWorkloads:
    """A tagged inventory and its suite contracts, bound to the historical digest."""

    series: BenchmarkSeries
    contracts: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        contracts = tuple(sorted((key, _string(value, "suite contract")) for key, value in self.contracts))
        if tuple(name for name, _ in contracts) != tuple(name for name, _ in self.series.workloads):
            raise ValueError("historical contracts differ from the series inventory")
        object.__setattr__(self, "contracts", contracts)

    def document(self) -> dict[str, Any]:
        """Return the exact input to the series contract hash."""
        return {"series": self.series.document(), "contracts": dict(self.contracts)}

    @property
    def digest(self) -> str:
        """Bind the inventory to the previously published contract."""
        return sha256(deterministic_json(self.document()))

    @classmethod
    def parse(cls, value: object) -> PublishedWorkloads:
        """Read a retained predecessor inventory."""
        raw = _object(value, "historical workload declaration", {"series", "contracts"})
        contracts = _object(raw["contracts"], "historical contracts")
        return cls(BenchmarkSeries.parse(raw["series"]), tuple((k, _string(v, "suite contract")) for k, v in contracts.items()))


@dataclass(frozen=True, slots=True)
class SeriesHistory:
    """Frozen selection evidence including every stable release and its tagged declaration."""

    declaration: str
    # Records are in descending numeric version order: release, provider ID, commit, matching contract.
    releases: tuple[tuple[str, int, str, str | None], ...]
    policy: str = "paired"
    previous: PublishedWorkloads | None = None

    def __post_init__(self) -> None:
        from research_repo_tools.publication import _publication_name
        from research_repo_tools.release_assets import _sha

        _publication_name(self.declaration)
        tags = []
        ids = set()
        records = []
        for tag, identifier, commit, contract in self.releases:
            if normalize_tag(_string(tag, "series history tag")) != tag or type(identifier) is not int or identifier <= 0 or identifier in ids:
                raise ValueError("invalid or duplicate series history release")
            ids.add(identifier)
            tags.append(_tag_version(tag))
            _sha(commit)
            if contract is not None:
                _digest(contract, "series workload contract")
            records.append((tag, identifier, commit, contract))
        if tags != sorted(set(tags), reverse=True):
            raise ValueError("duplicate or unordered series history")
        object.__setattr__(self, "releases", tuple(records))
        if self.policy not in ("paired", "current-only", "compatible"):
            raise ValueError("invalid series history policy")
        digest = next((contract for _, _, _, contract in self.releases if contract is not None), None)
        if self.policy == "compatible" and digest is not None:
            if self.previous is None or self.previous.digest != digest:
                raise ValueError("predecessor inventory differs from historical contract")
        elif self.previous is not None:
            raise ValueError("unexpected predecessor inventory")

    @property
    def current_only(self) -> bool:
        """Whether this selection must omit the historical phase."""
        return self.policy == "current-only" or self.predecessor is None

    def document(self) -> dict[str, Any]:
        """Return the release records in descending numeric version order."""
        return {
            "declaration": self.declaration,
            "releases": [list(item) for item in self.releases],
            **({"history-policy": self.policy} if self.policy != "paired" else {}),
            **({"previous": self.previous.document()} if self.previous is not None else {}),
        }

    def context_value(self) -> str:
        """Encode a selection for a single-line provenance context value."""
        return json.dumps(self.document(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def parse(cls, value: object) -> SeriesHistory:
        """Decode the release IDs, commits, and workload digests recorded at selection."""
        raw = _object(value, "series history")
        policy = _string(raw.get("history-policy", "paired"), "history policy")
        extras = {"history-policy"} if policy != "paired" else set()
        _object(raw, "series history", {"declaration", "releases"} | extras | ({"previous"} if "previous" in raw else set()))
        rows = raw["releases"]
        if not isinstance(rows, list) or any(not isinstance(row, list) or len(row) != 4 for row in rows):
            raise ValueError("invalid series history records")
        return cls(
            _string(raw["declaration"], "measurement declaration"),
            tuple((row[0], row[1], row[2], row[3]) for row in rows),
            policy,
            PublishedWorkloads.parse(raw["previous"]) if "previous" in raw else None,
        )

    @property
    def predecessor(self) -> tuple[str, str] | None:
        """Return the newest tag declaring this series and its commit, regardless of comparison eligibility."""
        return next(((tag, commit) for tag, _, commit, contract in self.releases if contract is not None), None)

    def omission(self, name: str, contract: str, series: BenchmarkSeries) -> str | None:
        """Select a historical acquisition unit only when it has comparable work."""
        if self.previous is None:
            return None
        previous = dict(self.previous.contracts)
        if name not in previous:
            return "new suite"
        if previous[name] != contract:
            return "semantic contract changed"
        if not set(dict(self.previous.series.workloads)[name]).intersection(dict(series.workloads)[name]):
            return "no shared workloads"
        return None

    def selection(self, plan: SuiteMeasurementPlan, current: str) -> SeriesBaseline | SeriesPair:
        """Resolve the prospective acquisition from this history and the declared workload contract."""
        series = plan.benchmark_series
        if series is None or self.declaration != series.declaration:
            raise ValueError("series history differs from its stable declaration path")
        if plan.history_policy != self.policy:
            raise ValueError("series history policy differs from the declaration")
        if self.previous is not None and (self.previous.series.name, self.previous.series.first) != (series.name, series.first):
            raise ValueError("predecessor series identity differs")
        plan.validate_release(current)
        current_version, first_version = _tag_version(current), _tag_version(series.first)
        expected = series_contract(plan)
        for tag, _, _, contract in self.releases:
            version = _tag_version(tag)
            if version >= current_version:
                raise ValueError("series candidate must be newer than published stable history")
            if contract is not None and (version < first_version or self.policy == "paired" and contract != expected):
                raise ValueError(f"series identity or workload contract changed at {tag}")
        if previous := self.predecessor:
            if not any(tag == series.first and contract is not None for tag, _, _, contract in self.releases):
                raise ValueError("series inaugural release missing from compatible history")
            if self.current_only:
                return SeriesBaseline(current, self)
            if self.previous is None:
                plan.validate_release(previous[0])
            else:
                for suite in plan.suites:
                    if suite.available(previous[0]) and self.omission(suite.name, suite.contract, series) is None:
                        suite.measurement.measurement.validate_release(previous[0])
            return SeriesPair(current, previous[0], self)
        if current != series.first:
            raise ValueError("no compatible predecessor for an established series; refusing an implicit reset")
        return SeriesBaseline(current, self)


@dataclass(frozen=True, slots=True)
class SeriesBaseline:
    """A current measurement with a verified series history and no historical execution."""

    current: str
    history: SeriesHistory

    @property
    def baseline(self) -> None:
        """Return None because this selection requests no historical checkout."""
        return None


@dataclass(frozen=True, slots=True)
class SeriesPair(ReleasePair):
    """A release pair bound to the series declaration in published tag history."""

    history: SeriesHistory


def series_contract(plan: SuiteMeasurementPlan) -> str:
    """Hash the series inventory and semantic suite contracts shared across releases."""
    if plan.benchmark_series is None:
        raise ValueError("measurement requires an explicit benchmark series")
    return PublishedWorkloads(plan.benchmark_series, tuple((s.name, s.contract) for s in plan.suites)).digest


def _tagged_contract(root: Path, commit: str, declaration: str, name: str) -> PublishedWorkloads | None:
    from research_repo_tools.source_exports import _git
    from research_repo_tools.suite_measurement import parse_suite_plan

    # A successful exact tree listing distinguishes an absent declaration from a missing Git object.
    listing = _git(root, "--literal-pathspecs", "ls-tree", "-z", commit, "--", declaration)
    if not listing:
        return None
    meta, _, path = listing.removesuffix(b"\0").partition(b"\t")
    if path != declaration.encode() or not re.fullmatch(rb"100(?:644|755) blob [0-9a-f]{40,64}", meta):
        raise ValueError("invalid historical benchmark declaration tree entry")
    raw = tomllib.loads(_git(root, "cat-file", "blob", meta.split()[-1].decode("ascii")).decode("utf-8"))
    plan = parse_suite_plan(raw)
    if plan.benchmark_series is None or plan.benchmark_series.name != name:
        raise ValueError("historical series identity differs from the declaration path")
    return PublishedWorkloads(plan.benchmark_series, tuple((s.name, s.contract) for s in plan.suites))


def _read_history(root: Path, declaration: str, plan: SuiteMeasurementPlan, read: Callable[[str], object]) -> SeriesHistory:
    from research_repo_tools.release_assets import _resolve_tag_commit

    series = plan.benchmark_series
    if series is None:
        raise ValueError("measurement requires an explicit benchmark series")
    if declaration != series.declaration:
        raise ValueError(f"series identity requires the stable declaration path {series.declaration}")
    rows = []
    previous = None
    for release, identifier in _stable_history(read, canonical=True):
        commit = _resolve_tag_commit(release.tag, read)
        contract = _tagged_contract(root, commit, declaration, series.name)
        if contract is not None:
            if contract.series.first != series.first:
                raise ValueError("historical series identity changed inaugural release")
            if plan.history_policy == "compatible" and previous is None:
                previous = contract
        rows.append((release.tag, identifier, commit, contract.digest if contract else None))
    return SeriesHistory(declaration, tuple(rows), plan.history_policy, previous)


def select_series(root: Path, declaration: str, plan: SuiteMeasurementPlan, current: str, read: Callable[[str], object]) -> SeriesBaseline | SeriesPair:
    """Apply the history policy to choose a pair or a current-only acquisition, including a series debut."""
    return _read_history(root, declaration, plan, read).selection(plan, current)


def verify_series_history(
    root: Path, frozen: SeriesHistory, plan: SuiteMeasurementPlan, repository: str, tag: str, commit: str, read: Callable[[str], object]
) -> int | None:
    """Require the acquisition history plus, after publication, the exact immutable candidate. Return its provider ID when present."""
    from research_repo_tools.release_assets import _require_response_identity

    frozen.selection(plan, tag)
    observed = _read_history(root, frozen.declaration, plan, read)
    if observed == frozen:
        return None
    if not observed.releases or observed.releases[1:] != frozen.releases:
        raise ValueError("published benchmark series history changed since preparation")
    current, identifier, revision, contract = observed.releases[0]
    if (current, revision, contract) != (tag, commit, series_contract(plan)):
        raise ValueError("published benchmark series history changed: tag, commit or workload contract differs from the candidate")
    release = _object(read(f"releases/tags/{tag}"), "published series release")
    _require_response_identity(release, repository, tag, identifier)
    if release.get("draft") is not False or release.get("prerelease") is not False or release.get("immutable") is not True:
        raise ValueError("published benchmark series candidate must be an immutable stable release")
    return identifier
