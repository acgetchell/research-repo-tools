"""Measurement models exercise real child output and source staleness without Git writes."""

import subprocess
from pathlib import Path

import pytest

from research_repo_tools import measurement
from research_repo_tools.criterion import ConfidenceInterval, Estimate, Sample, parse_sample, serialize_sample
from research_repo_tools.evidence import Provenance
from research_repo_tools.release_assets import package_baseline, read_baseline


def test_source_changes_reject_measurement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "source").write_bytes(b"before")
    monkeypatch.setattr(measurement, "resolve_revision", lambda *args: "a" * 40)

    def changed(*args, **kwargs):
        (tmp_path / "source").write_bytes(b"after")
        path = tmp_path / "target/criterion/example/new/estimates.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(b'{"median":{"point_estimate":1}}')
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(measurement, "run_command_live", changed)
    config = measurement.MeasurementConfig(("benchmark",), ("source",), ("source",))
    with pytest.raises(ValueError, match="changed"):
        measurement.measure_checkout(tmp_path, config, "v1.0.0", mode="tag")


def test_sample_and_baseline_round_trip_preserve_bounds_and_unknown_provenance(tmp_path: Path) -> None:
    sample = Sample((("name", Estimate(2, ConfidenceInterval(1, 4, 0.95))), ("second", Estimate(8))), statistic="mean", unit="us")
    source = Provenance("a" * 40, context=(("release", "v1.0.0"),))
    assert parse_sample(serialize_sample(sample)) == sample
    first, second = tmp_path / "first.tar.gz", tmp_path / "second.tar.gz"
    package_baseline(sample, source, first)
    package_baseline(sample, source, second)
    assert first.read_bytes() == second.read_bytes()
    assert read_baseline(first) == (sample, source)
