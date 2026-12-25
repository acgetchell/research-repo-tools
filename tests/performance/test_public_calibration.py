"""Run the installed calibration contracts in the source suite."""

import json
from dataclasses import replace

import pytest

from research_repo_tools.calibration import _environment
from research_repo_tools.calibration_cargo import Cargo
from research_repo_tools.calibration_series import Series
from tests.doubles import Recorder, expected_call, returns, scripted, substitute


def test_cargo_environment_preserves_msvc_discovery_and_isolates_build_storage(monkeypatch):
    discovery = {"ProgramFiles": "programs", "ProgramFiles(x86)": "programs-x86", "ProgramData": "visual-studio-state", "RUSTUP_TOOLCHAIN": "stable"}
    discovery["CARGO_NET_GIT_FETCH_WITH_CLI"] = "true"
    for key, value in discovery.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("CARGO_TARGET_DIR", "caller-build")
    native = {k.upper(): v for k, v in _environment(cargo=True).items()}
    prebuilt = {k.upper() for k in _environment(cargo=False)}
    for key, value in discovery.items():
        assert native[key.upper()] == value
        assert key.upper() not in prebuilt
    assert "CARGO_TARGET_DIR" not in native


def test_session_cooldown_and_consecutive_readiness(tmp_path):
    policy = Series.parse(
        {
            "reference-cooldown": 45,
            "trial-cooldown": 30,
            "interval": 2,
            "consecutive": 2,
            "readiness": [{"command": ["sensor"], "matches": "^quiet$"}],
        }
    )
    for name, cooldown in (("reference-1", []), ("reference-2", [expected_call(45)]), ("trial-1", [expected_call(30)])):
        with (
            substitute("research_repo_tools.calibration_series.capture", Recorder(scripted([b"quiet", b"busy", b"quiet", b"quiet"]))) as probe,
            substitute("research_repo_tools.calibration_series.time.sleep", Recorder()) as sleep,
        ):
            readings = policy.prepare(tmp_path, name, {})
            assert len(probe.calls) == 4
            assert sleep.calls == [*cooldown, expected_call(2), expected_call(2), expected_call(2)]
            assert readings == [["quiet"], ["quiet"]]
            policy.verify(readings)
            with pytest.raises(ValueError, match="host readiness"):
                policy.verify([["busy"], ["quiet"]])


def test_readiness_deadline_is_shared_by_all_probes(tmp_path):
    probes = [{"command": [name], "matches": "quiet"} for name in ("temperature", "load")]
    policy = Series.parse({"readiness": probes, "timeout": 5})
    with (
        substitute("research_repo_tools.calibration_series.time.monotonic", scripted([100, 101, 105])),
        substitute("research_repo_tools.calibration_series.capture", Recorder(returns(b"quiet"))) as capture,
        pytest.raises(ValueError, match="host readiness timed out before reference-1"),
    ):
        policy.prepare(tmp_path, "reference-1", {})
    assert capture.calls == [expected_call(tmp_path, ("temperature",), {}, 4)]


@pytest.mark.parametrize("invalid", ["duplicate", "outside"])
def test_cargo_rejects_ambiguous_or_external_artifacts(tmp_path, invalid):
    build = tmp_path / "build"
    (build / "baseline").mkdir(parents=True)
    executable = build / "baseline" / "bench"
    executable.touch()
    outside = tmp_path / "foreign-bench"
    outside.touch()
    reported = [executable, executable] if invalid == "duplicate" else [outside]
    metadata = {"version": 1, "workspace_members": ["fixture-id"], "packages": [{"name": "fixture", "id": "fixture-id"}]}
    message = {"reason": "compiler-artifact", "package_id": "fixture-id", "target": {"kind": ["bench"], "name": "control"}}
    artifacts = b"\n".join(json.dumps({**message, "executable": str(path)}).encode() for path in reported)
    cargo = Cargo.parse(
        {
            "target": "x86_64-unknown-linux-gnu",
            "targets": {"case": {"package": "fixture", "bench": "control", "default-features": False}},
            "baseline": {},
            "slowdown": {},
        }
    )
    with (
        substitute("research_repo_tools.calibration_cargo.resolve_executable", returns(tmp_path / "rustc")),
        substitute("research_repo_tools.calibration_cargo.capture", Recorder(scripted([json.dumps(metadata).encode(), artifacts]))) as capture,
        pytest.raises(ValueError, match="one executable in its isolated baseline build for fixture/control"),
    ):
        cargo.build(tmp_path, build, {}, {"case"})
    command = capture.calls[-1].args[1]
    assert command[command.index("--target") + 1] == cargo.triple
    assert "--no-default-features" in command


def test_cargo_validates_the_complete_workspace_and_both_arms_before_building(tmp_path):
    cargo = Cargo.parse({"targets": {"case": {"package": "fixture", "bench": "control"}}, "baseline": {}, "slowdown": {}})
    metadata = {"version": 1, "workspace_members": ["one", "two"], "packages": [{"name": "fixture", "id": "one"}, {"name": "fixture", "id": "two"}]}
    with (
        substitute("research_repo_tools.calibration_cargo.resolve_executable", returns(tmp_path / "rustc")),
        substitute("research_repo_tools.calibration_cargo.capture", Recorder(returns(json.dumps(metadata).encode()))) as capture,
    ):
        with pytest.raises(ValueError, match="duplicate Cargo workspace package name"):
            cargo.build(tmp_path, tmp_path / "build", {}, {"case"})
        assert [c.args[1][1] for c in capture.calls] == ["metadata"]
        capture.calls.clear()
        arms = dict(cargo.arms)
        arms["slowdown"] = replace(arms["slowdown"], env={"CARGO_TARGET_DIR": "other"})
        invalid = replace(cargo, arms=arms)
        arms.clear()
        with pytest.raises(ValueError, match="isolated storage"):
            invalid.build(tmp_path, tmp_path / "build", {}, {"case"})
        assert not capture.calls
        assert not (tmp_path / "build").exists()
