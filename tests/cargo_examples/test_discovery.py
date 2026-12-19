"""Fail-closed Cargo metadata, configuration and artifact regressions."""

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from research_repo_tools import cargo_examples
from research_repo_tools.cargo_examples import discover_examples, run_examples
from tests.doubles import Recorder, expected_call, returns, scripted


@pytest.fixture
def metadata(tmp_path: Path) -> dict[str, Any]:
    return {
        "version": 1,
        "workspace_members": ["fixture-id"],
        "packages": [
            {
                "id": "fixture-id",
                "name": "fixture",
                "targets": [
                    {"name": "flat", "kind": ["example"], "crate_types": ["bin"], "src_path": str(tmp_path / "examples/flat.rs")},
                    {"name": "nested", "kind": ["example"], "crate_types": ["bin"], "src_path": str(tmp_path / "examples/nested/main.rs")},
                    {"name": "library", "kind": ["example"], "crate_types": ["rlib"], "src_path": str(tmp_path / "examples/lib.rs")},
                ],
            }
        ],
    }


def response(value: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["cargo"], 0, json.dumps(value), "")


@pytest.mark.parametrize(
    ("field", "value", "diagnostic"),
    [
        ("version", True, "metadata version must be integer 1"),
        ("version", 2, "metadata version must be integer 1"),
        ("workspace_members", [], "workspace_members must be an array with at least one entry"),
        ("workspace_members", ["unknown"], "workspace package identities are missing"),
        ("packages", [], "metadata packages must be a nonempty array"),
        ("packages", {}, "metadata packages must be a nonempty array"),
    ],
)
def test_malformed_metadata_fails_closed(tmp_path, metadata, monkeypatch, field, value, diagnostic):
    metadata[field] = value
    runner = Recorder(returns(response(metadata)))
    monkeypatch.setattr(cargo_examples, "run_command", runner)
    with pytest.raises(ValueError, match=diagnostic):
        discover_examples(tmp_path)
    assert runner.calls == [expected_call("cargo", ["metadata", "--locked", "--no-deps", "--format-version=1"], cwd=tmp_path, timeout=300)]


@pytest.mark.parametrize(
    ("stdout", "diagnostic"),
    [
        ("", "invalid Cargo metadata"),
        ("not json", "invalid Cargo metadata"),
        ("[]", "Cargo metadata must be a JSON object"),
        ('{"version":1,"version":1}', "duplicate JSON field: version"),
        ('{"version":NaN}', "finite JSON values"),
    ],
)
def test_invalid_json_never_becomes_empty_success(tmp_path, monkeypatch, stdout, diagnostic):
    monkeypatch.setattr(cargo_examples, "run_command", Recorder(returns(subprocess.CompletedProcess(["cargo"], 0, stdout, ""))))
    with pytest.raises(ValueError, match=diagnostic):
        discover_examples(tmp_path)


@pytest.mark.parametrize(
    ("field", "value", "diagnostic"),
    [
        ("kind", [], "Cargo target kind must be an array"),
        ("kind", "example", "Cargo target kind must be an array"),
        ("kind", ["example", "bin"], "kind/crate_types are ambiguous"),
        ("crate_types", None, "Cargo target crate_types must be an array"),
        ("crate_types", ["bin", "rlib"], "kind/crate_types are ambiguous"),
        ("crate_types", ["unknown"], "crate_types are unsupported"),
        ("name", "", "Cargo example name must be a nonempty string"),
        ("src_path", "relative.rs", "src_path must be absolute"),
        ("required-features", [1], "Cargo example required-features must be a nonempty string"),
    ],
)
def test_malformed_example_fails_closed(tmp_path, metadata, monkeypatch, field, value, diagnostic):
    metadata["packages"][0]["targets"][0][field] = value
    monkeypatch.setattr(cargo_examples, "run_command", Recorder(returns(response(metadata))))
    with pytest.raises(ValueError, match=diagnostic):
        discover_examples(tmp_path)


def test_empty_duplicate_and_library_only_discovery_are_rejected(tmp_path, metadata, monkeypatch):
    targets = metadata["packages"][0]["targets"]
    for inventory in ([], [targets[0], targets[0]], [targets[2]]):
        metadata["packages"][0]["targets"] = inventory
        monkeypatch.setattr(cargo_examples, "run_command", Recorder(returns(response(metadata))))
        with pytest.raises(ValueError, match="nonempty, unique"):
            discover_examples(tmp_path)


def test_workspace_selection_is_explicit_and_deterministic(tmp_path, metadata, monkeypatch):
    second = copy.deepcopy(metadata["packages"][0])
    second.update(id="second-id", name="second")
    metadata["packages"].append(second)
    metadata["workspace_members"].append("second-id")
    monkeypatch.setattr(cargo_examples, "run_command", Recorder(returns(response(metadata))))
    with pytest.raises(ValueError, match="select exactly one"):
        discover_examples(tmp_path)
    result = discover_examples(tmp_path, package="second")
    assert [example.name for example in result] == ["flat", "nested"]
    assert {example.package_id for example in result} == {"second-id"}
    with pytest.raises(ValueError, match="select exactly one"):
        discover_examples(tmp_path, package="absent")


@pytest.mark.parametrize(
    ("configuration", "diagnostic"),
    [
        ("schema=true", "schema must be integer 1"),
        ("schema=2", "schema must be integer 1"),
        ("schema=1\nunknown=true", "Cargo examples: required fields"),
        ("schema=1\ninclude=[]", "included examples must be an array"),
        ("schema=1\ntimeout=0", "example timeout must be a positive integer"),
        ("schema=1\nbuild-timeout=-1", "build timeout must be a positive integer"),
        ("schema=1\nmetadata-timeout=true", "metadata timeout must be a positive integer"),
        ("schema=1\nexclude=[1]", "excluded examples must be a nonempty string"),
        ("schema=1\nexclude=['flat','flat']", "excluded examples must contain unique strings"),
        ("schema=1\n[examples.flat]\nfeatures=['a,b']", "each Cargo feature as a separate name"),
        ("schema=1\n[examples.flat]\nno-default-features=1", "no-default-features must be boolean"),
        ("schema=1\n[examples.flat]\nexpect=['']", "example expected markers must be an array"),
        ("schema=1\n[examples.flat]\nexpect-stderr=['']", "example expected stderr markers must be an array"),
        ("schema=1\n[examples.flat]\nexpect-stderr='text'", "example expected stderr markers must be an array"),
        ("schema=1\n[examples.flat]\nexpect-stderr=[3]", "example expected stderr markers must be an array"),
        ("schema=1\n[examples.flat]\nargs=[3]", "example args must be an array"),
        ("schema=1\n[examples.flat]\nunknown=true", "example policy: required fields"),
    ],
)
def test_invalid_policy_fails_before_any_command(tmp_path, monkeypatch, configuration, diagnostic):
    (tmp_path / "examples.toml").write_text(configuration, encoding="utf-8", newline="\n")
    runner = Recorder()
    monkeypatch.setattr(cargo_examples, "run_command", runner)
    with pytest.raises(ValueError, match=diagnostic):
        run_examples(tmp_path, "examples.toml")
    assert not runner.calls


@pytest.mark.parametrize(
    ("selection", "diagnostic"),
    [
        ("include=['absent']", "unknown Cargo examples.*absent"),
        ("exclude=['absent']", "unknown Cargo examples.*absent"),
        ("exclude=['flat','nested']", "selection must not be empty"),
        ("[examples.absent]\nfeatures=['x']", "unknown Cargo examples.*absent"),
    ],
)
def test_unknown_or_empty_selection_fails_before_build(tmp_path, metadata, monkeypatch, selection, diagnostic):
    (tmp_path / "examples.toml").write_text("schema=1\n" + selection, encoding="utf-8", newline="\n")
    runner = Recorder(returns(response(metadata)))
    monkeypatch.setattr(cargo_examples, "run_command", runner)
    with pytest.raises(ValueError, match=diagnostic):
        run_examples(tmp_path, "examples.toml")
    assert len(runner.calls) == 1


@pytest.mark.parametrize("failure", [subprocess.CalledProcessError(17, ["cargo"], b"partial", b"error"), subprocess.TimeoutExpired(["cargo"], 1)])
def test_discovery_and_build_errors_are_preserved(tmp_path, metadata, monkeypatch, failure):
    (tmp_path / "examples.toml").write_text("schema=1", encoding="utf-8", newline="\n")
    for replies in ([failure], [response(metadata), failure]):
        monkeypatch.setattr(cargo_examples, "run_command", Recorder(scripted(replies)))
        with pytest.raises(type(failure)) as raised:
            run_examples(tmp_path, "examples.toml")
        assert raised.value is failure


@pytest.mark.parametrize(
    ("mode", "diagnostic"),
    [
        ("empty", "invalid Cargo build message"),
        ("malformed", "invalid Cargo build message"),
        ("wrong-package", "omitted executable examples.*flat"),
        ("relative", "executable must be absolute and unique"),
        ("duplicate", "executable must be absolute and unique"),
        ("no-executable", "Cargo example executable must be a nonempty string"),
    ],
)
def test_missing_or_malformed_build_artifacts_never_run(tmp_path, metadata, monkeypatch, mode, diagnostic):
    (tmp_path / "examples.toml").write_text("schema=1\ninclude=['flat']", encoding="utf-8", newline="\n")
    artifact = {
        "reason": "compiler-artifact",
        "package_id": "fixture-id",
        "target": metadata["packages"][0]["targets"][0],
        "executable": str(tmp_path / "native-binary.exe"),
    }
    if mode == "wrong-package":
        artifact["package_id"] = "foreign"
    if mode == "relative":
        artifact["executable"] = "native-binary.exe"
    if mode == "no-executable":
        artifact["executable"] = None
    stdout = json.dumps(artifact)
    if mode == "empty":
        stdout = ""
    if mode == "malformed":
        stdout = "not-json"
    if mode == "duplicate":
        stdout += "\n" + stdout
    monkeypatch.setattr(cargo_examples, "run_command", Recorder(scripted([response(metadata), subprocess.CompletedProcess(["cargo"], 0, stdout, "")])))
    execute = Recorder()
    monkeypatch.setattr(cargo_examples, "run_command_live", execute)
    with pytest.raises(ValueError, match=diagnostic):
        run_examples(tmp_path, "examples.toml")
    assert not execute.calls


@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
def test_unicode_separators_inside_cargo_json_are_not_record_boundaries(tmp_path, metadata, monkeypatch, separator):
    (tmp_path / "examples.toml").write_text("schema=1\ninclude=['flat']", encoding="utf-8", newline="\n")
    executable = tmp_path / f"directory{separator}name" / "flat"
    artifact = {
        "reason": "compiler-artifact",
        "package_id": "fixture-id",
        "target": metadata["packages"][0]["targets"][0],
        "executable": str(executable),
    }
    stdout = json.dumps(artifact, ensure_ascii=False) + '\n{"reason":"build-finished","success":true}\n'
    assert separator in stdout and stdout.count("\n") == 2
    monkeypatch.setattr(cargo_examples, "run_command", Recorder(scripted([response(metadata), subprocess.CompletedProcess(["cargo"], 0, stdout, "")])))
    execute = Recorder()
    monkeypatch.setattr(cargo_examples, "run_command_live", execute)
    run_examples(tmp_path, "examples.toml")
    assert execute.calls[-1].args[0] == executable
    assert len(execute.calls) == 1
