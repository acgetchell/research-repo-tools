"""Prepared benchmark trees and measurements for complete performance runs."""

import shutil
import sys
from pathlib import Path

from research_repo_tools.common_measurement import CommonHarnessPlan, measure_prepared_pair
from research_repo_tools.evidence import Evidence
from research_repo_tools.measurement import load_measurement
from research_repo_tools.release_pairs import ReleasePair
from research_repo_tools.toml_source import string_literal
from tests.doubles import substitute
from tests.fixtures import FIXTURES


def fixture(root: Path) -> CommonHarnessPlan:
    """Write a runnable two-phase benchmark checkout and load its measurement plan."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "src").mkdir(exist_ok=True)
    (root / "src/point.txt").write_bytes(b"5")
    (root / "Cargo.toml").write_bytes(b'[package]\nname="fixture"\nversion="1.1.0"\n')
    (root / "Cargo.lock").write_bytes(b'[[package]]\nname="reference"\nversion="2.0.0"\n')
    (root / "rust-toolchain.toml").write_bytes(b'[toolchain]\nchannel="1.90.0"\n')
    shutil.copyfile(FIXTURES / "performance_benchmark.py", root / "bench.py")
    python = string_literal(sys.executable)
    config = f"""schema=2
sources=["src/*.txt", "Cargo.toml"]
harness=["bench.py", "Cargo.lock", "Cargo.toml", "rust-toolchain.toml"]
sample-count=3
[probes]
python=[{python}, "--version"]
[dependencies]
reference="Cargo.lock"
[phases.baseline]
command=[{python}, "bench.py"]
gate=[{python}, "bench.py", "--gate"]
expected=["library / 2", "reference / 2"]
environment={{PHASE="baseline"}}
[phases.current]
command=[{python}, "bench.py"]
gate=[{python}, "bench.py", "--gate"]
expected=["library / 2"]
environment={{PHASE="current"}}
[[series]]
name="Library baseline"
phase="baseline"
rows={{"size 2"="library / 2"}}
[[series]]
name="Library current"
phase="current"
rows={{"size 2"="library / 2"}}
[[series]]
name="Reference reused"
phase="baseline"
rows={{"size 2"="reference / 2"}}
"""
    (root / "benchmark.toml").write_text(config, encoding="utf-8", newline="\n")
    plan = load_measurement(root, "benchmark.toml")
    assert isinstance(plan, CommonHarnessPlan)
    return plan


def measured(parent: Path, *, point: bytes = b"10", same_label: bool = False) -> Evidence:
    """Measure two prepared trees using the current harness and deterministic revision identities."""
    current, baseline = parent / "current", parent / "baseline"
    plan = fixture(current)
    shutil.copytree(current, baseline)
    (baseline / "src/point.txt").write_bytes(point)
    shutil.copyfile(FIXTURES / "must_not_run.py", baseline / "bench.py")
    (baseline / "Cargo.lock").write_bytes(b'[[package]]\nname="reference"\nversion="1.0.0"\n')
    (baseline / "Cargo.toml").write_bytes(b'[package]\nname="fixture"\nversion="1.0.0"\n')
    with substitute("research_repo_tools.measurement.resolve_revision", lambda root, ref: ("a" if root.name == "baseline" else "b") * 40):
        return measure_prepared_pair(baseline, current, plan, ReleasePair("v1.1.0", "v1.1.0" if same_label else "v1.0.0"))
