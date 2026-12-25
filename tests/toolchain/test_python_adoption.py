"""Pinned Python migration, stale plans, and Windows-compatible rollback boundaries."""

import json
import subprocess
import tomllib
from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet

from research_repo_tools import _python_probe, config, python_baseline, semgrep_tool, toolchain
from research_repo_tools import python_adoption as adoption
from research_repo_tools._diagnostics import workflow_diagnostic
from tests.doubles import Recorder, deny_stat_once, raises
from tests.fixtures import VENV_PYTHON
from tests.toolchain.adoption_support import consumer as consumer
from tests.toolchain.adoption_support import snapshot


def test_workspace_msrv_preview_apply_and_rollback(consumer, monkeypatch, capsys):
    from research_repo_tools import cli, toolchain_config

    root, _ = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes().replace(b"inherit-python = true", b"inherit-python = true\r\ninherit-rust=true\r\ninherit-rust-msrv=true"))
    pin = root / "rust-toolchain.toml"
    original_pin = b"[toolchain]\r\nchannel='1.97.0' # compiler\r\ncomponents=['clippy']\r\nprofile='minimal'\r\n"
    pin.write_bytes(original_pin)
    member = root / "member/Cargo.toml"
    member.parent.mkdir()
    declaration = b"[package]\nname='member'\nversion='1.0.0'\nrust-version.workspace = true # inherit\n"
    member.write_bytes(declaration)
    cargo = root / "Cargo.toml"
    original_cargo = b"[workspace]\r\nmembers=['member']\r\n[workspace.package]\r\nrust-version = '1.78' # minimum\r\n"
    cargo.write_bytes(original_cargo)
    inventory = (*adoption.select_files(root), "Cargo.toml", "member/Cargo.toml", "rust-toolchain.toml")
    monkeypatch.setattr(adoption, "select_files", lambda *_args, **_kwargs: inventory)
    monkeypatch.setattr(toolchain_config, "shared_rust_channel", lambda: "1.101.0")
    args = ["--root", str(root), "toolchain", "adopt"]
    assert cli.main([*args, "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert "Would update: Cargo.toml" in preview and "+rust-version = '1.101.0' # minimum" in preview
    assert "Would update: rust-toolchain.toml" in preview and "+channel='1.101.0' # compiler" in preview
    assert cargo.read_bytes() == original_cargo and pin.read_bytes() == original_pin
    plan = adoption.plan_python_adoption(config.load(root=root))
    expected_cargo = original_cargo.replace(b"1.78", b"1.101.0")
    expected_cargo += b'\r\n[profile.dev]\r\ntrim-paths = "all"\r\n\r\n[profile.release]\r\ntrim-paths = "all"\r\n'
    expected_pin = original_pin.replace(b"1.97.0", b"1.101.0")

    def fail_after_publication(*_args, **_kwargs):
        assert cargo.read_bytes() == expected_cargo and pin.read_bytes() == expected_pin
        raise ValueError("failed environment sync")

    with monkeypatch.context() as failure:
        failure.setattr(adoption, "_sync", fail_after_publication)
        with pytest.raises(ValueError, match="failed environment sync"):
            adoption.apply_python_adoption(plan)
    assert cargo.read_bytes() == original_cargo and pin.read_bytes() == original_pin
    adoption.apply_python_adoption(plan)
    assert cargo.read_bytes() == expected_cargo and pin.read_bytes() == expected_pin
    assert member.read_bytes() == declaration
    assert not adoption.plan_python_adoption(config.load(root=root)).changed_paths


@pytest.mark.parametrize("extra", ["semgrep", "Semgrep"])
def test_adoption_verifies_semgrep_with_each_projects_interpreter(consumer, monkeypatch, extra):
    root, _ = consumer
    monkeypatch.setenv("RRT_SEMGREP_PROBE_TIMEOUT_SECONDS", "300")
    commands = Recorder(adoption.run_safe_command)
    monkeypatch.setattr(adoption, "run_safe_command", commands)
    manifest = root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes().replace(b"research-repo-tools==", f"research-repo-tools[{extra}]==".encode()))
    plan = adoption.plan_python_adoption(config.load(root=root))
    adoption.apply_python_adoption(plan)
    candidate, installed = [call for call in commands.calls if call.args[1] == _python_probe.command("semgrep")]
    assert tomllib.loads(manifest.read_text(encoding="utf-8"))["tool"]["uv"]["override-dependencies"] == list(semgrep_tool.constraints())
    assert candidate.kwargs["cwd"] != root and installed.kwargs["cwd"] == root
    for call in (candidate, installed):
        assert Path(call.args[0]) == call.kwargs["cwd"] / ".venv" / VENV_PYTHON
        assert call.kwargs["env"]["RRT_SEMGREP_PROBE_TIMEOUT_SECONDS"] == "300"
        assert call.kwargs["timeout"] > 300 + 30 + 30  # Probe, metadata and lock check.


def test_distribution_probe_distinguishes_editable_metadata_at_the_same_version(tmp_path, monkeypatch, capsys):
    metadata = tmp_path / "probe_sample-1.2.3.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_bytes(b"Metadata-Version: 2.1\nName: probe-sample\nVersion: 1.2.3\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    _python_probe.main(["distribution", "probe-sample"])
    assert capsys.readouterr().out == "1.2.3\n"
    origin = {"url": tmp_path.as_uri(), "dir_info": {"editable": True}}
    (metadata / "direct_url.json").write_bytes(json.dumps(origin).encode())
    _python_probe.main(["distribution", "probe-sample"])
    assert capsys.readouterr().out == "non-registry\n"


def test_semgrep_adoption_preserves_retry_guidance_in_terse_diagnostics(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_bytes(b'[dependency-groups]\ndev = ["research-repo-tools[semgrep]==0.1.7"]\n')
    message = "Semgrep version probe timed out after 30.0 seconds. Increase RRT_SEMGREP_PROBE_TIMEOUT_SECONDS and retry."
    monkeypatch.setattr(semgrep_tool, "verify", raises(RuntimeError(message)))

    def slow_scanner(command, args, **kwargs):
        assert args == _python_probe.command("semgrep")
        assert kwargs["check"] is False
        with pytest.raises(SystemExit) as child:
            _python_probe.main(["semgrep"])
        return subprocess.CompletedProcess([command, *args], 1, "", str(child.value))

    monkeypatch.setattr(adoption, "run_safe_command", slow_scanner)
    with pytest.raises(RuntimeError) as raised:
        adoption._check_tools(tmp_path, inherited=False)
    assert "Traceback" not in str(raised.value)
    assert message in workflow_diagnostic(str(raised.value), single_line=True)


def test_314_to_315_preview_preserves_sources_and_applies_complete_migration(consumer, monkeypatch):
    root, calls = consumer
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/unrelated/environment")
    before = snapshot(root)
    plan = adoption.plan_python_adoption(config.load(root=root))
    assert snapshot(root) == before
    assert plan.baseline.selected == "3.15"
    assert plan.notebook_group == "notebook"
    assert all(env["UV_PROJECT_ENVIRONMENT"] == str(cwd / ".venv") for _, _, cwd, env in calls)
    adoption.apply_python_adoption(plan)
    text = (root / "pyproject.toml").read_bytes()
    document = tomllib.loads(text.decode())
    assert SpecifierSet(document["project"]["requires-python"]) == SpecifierSet(">=3.13,>=3.15")
    assert document["dependency-groups"]["tooling"] == ["research-repo-tools==0.1.7"]
    assert document["dependency-groups"]["notebook"] == ["research-repo-tools[notebooks]==0.1.7"]
    assert document["dependency-groups"]["dev"] == [{"include-group": "tooling"}, "ruff==0.16.9"]
    assert document["tool"]["ruff"]["line-length"] == 100
    assert document["tool"]["ruff"]["lint"]["per-file-ignores"] == {"negative.py": ["F821"]}
    assert "target-version" not in document["tool"]["ruff"]
    assert "python-version" not in document["tool"]["ty"]["environment"]
    assert b"# retained comment\r\n" in text
    assert (root / ".python-version").read_bytes() == b"3.15\r\n"
    assert (root / "uv.lock").read_bytes() == b"new locked resolution\n"
    kernel = json.loads((root / ".venv/share/jupyter/kernels/research-repo-tools/kernel.json").read_bytes())
    assert Path(kernel["argv"][0]).is_relative_to(root / ".venv")
    after = snapshot(root)
    repeat = adoption.plan_python_adoption(config.load(root=root))
    assert not repeat.changed_paths
    adoption.apply_python_adoption(repeat)
    assert snapshot(root) == after
    assert python_baseline.drift(root) == ()


@pytest.mark.parametrize("final_table", [b"", b"\r\n[tool.uv.dependency-groups]"])
def test_installable_package_inherits_minimum_with_tooling_constraints(consumer, final_table):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes().replace(b"package = false", b"package = true").replace(b">=3.13", b">=3.12") + final_table)
    plan = adoption.plan_python_adoption(config.load(root=root))
    document = tomllib.loads(dict(plan.replacements)["pyproject.toml"].decode())
    assert SpecifierSet(document["project"]["requires-python"]) == SpecifierSet(">=3.12,>=3.15")
    assert document["tool"]["uv"]["dependency-groups"] == {
        "tooling": {"requires-python": ">=3.15"},
        "notebook": {"requires-python": ">=3.15"},
    }


@pytest.mark.parametrize(
    "constraint",
    [
        b'[tool.uv.dependency-groups]\r\n"Lint.Tools" = { requires-python = ">=3.15.1" } # retain\r\n',
        b'[tool.uv.dependency-groups."Lint.Tools"]\r\nrequires-python = ">=3.15.1" # retain\r\n',
    ],
)
def test_adoption_retains_uv_constraints_under_their_existing_group_name(consumer, constraint):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    original = manifest.read_bytes().replace(b"package = false", b"package = true").replace(b"tooling", b"lint_tools")
    manifest.write_bytes(original + b"\r\n" + constraint)
    plan = adoption.plan_python_adoption(config.load(root=root))
    edited = dict(plan.replacements)["pyproject.toml"]
    groups = tomllib.loads(edited.decode())["tool"]["uv"]["dependency-groups"]
    assert set(groups) == {"Lint.Tools", "notebook"}
    assert SpecifierSet(groups["Lint.Tools"]["requires-python"]) == SpecifierSet(">=3.15,>=3.15.1")
    assert b"# retain\r\n" in edited
    adoption.apply_python_adoption(plan)
    assert python_baseline.drift(root) == ()


@pytest.mark.parametrize("requirement,accepts_zero", [(">=3.13,!=3.15.1,<4", True), (">=3.15.2,<3.16", False)])
def test_resolution_and_sync_honor_project_patch_constraints(consumer, requirement, accepts_zero):
    root, calls = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes().replace(b">=3.13", requirement.encode()))
    plan = adoption.plan_python_adoption(config.load(root=root))
    adoption.apply_python_adoption(plan)
    repeat = adoption.plan_python_adoption(config.load(root=root))
    adoption.apply_python_adoption(repeat)
    requests = [args for _, args, _, _ in calls if args[0] in {"lock", "sync"}]
    assert any(args[0] == "lock" for args in requests)
    assert any(args[0] == "sync" and "--check" not in args for args in requests)
    assert any("--check" in args for args in requests)
    for args in requests:
        request = args[args.index("--python") + 1]
        if request[0].isdigit():
            request = f"=={request}{'.*' if request.count('.') == 1 else ''}"
        constraint = SpecifierSet(request)
        assert ("3.15.0" in constraint) is accepts_zero
        assert "3.15.2" in constraint
        assert "3.15.1" not in constraint
        assert "3.13.9" not in constraint
        assert "3.16.0" not in constraint
    assert (root / ".python-version").read_bytes() == b"3.15\r\n"


@pytest.mark.parametrize("existing_environment", [False, True])
def test_failed_sync_restores_old_declarations_and_environment(consumer, monkeypatch, existing_environment):
    root, _ = consumer
    if existing_environment:
        (root / ".venv").mkdir()
        (root / ".venv/pyvenv.cfg").write_bytes(b"previous usable interpreter")
        (root / ".venv/user-file").write_bytes(b"preserve this file")
    before = snapshot(root)
    plan = adoption.plan_python_adoption(config.load(root=root))

    def fail(*_args, **_kwargs):
        (root / ".venv").mkdir(exist_ok=True)
        (root / ".venv/partial").write_bytes(b"failed installation")
        raise subprocess.CalledProcessError(17, ["uv", "sync"])

    monkeypatch.setattr(adoption, "_sync", fail)
    with pytest.raises(subprocess.CalledProcessError):
        adoption.apply_python_adoption(plan)
    assert snapshot(root) == before
    assert not list(root.glob(".venv.rrt-backup-*"))


def test_failed_resolution_does_not_publish_anything(consumer, monkeypatch):
    root, _ = consumer
    before = snapshot(root)
    monkeypatch.setattr(adoption, "run_safe_command", lambda *_args, **_kwargs: (_ for _ in ()).throw(subprocess.CalledProcessError(1, ["uv", "lock"])))
    with pytest.raises(subprocess.CalledProcessError):
        adoption.plan_python_adoption(config.load(root=root))
    assert snapshot(root) == before


def test_adoption_repins_runtime_extras_and_groups_with_rollback(consumer, monkeypatch):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    runtime = (
        b'dependencies = ["packaging>=26.3", "research-repo-tools==0.1.6"]\r\n'
        b"[project.optional-dependencies]\r\n"
        b"visual = [\"research-repo-tools[notebooks]==0.1.6; sys_platform == 'win32'\",\r\n"
        b"    \"research-repo-tools[notebooks]==0.1.6; sys_platform != 'win32'\"]\r\n"
    )
    manifest.write_bytes(manifest.read_bytes().replace(b"[dependency-groups]", runtime + b"[dependency-groups]"))
    before = snapshot(root)
    plan = adoption.plan_python_adoption(config.load(root=root))
    assert snapshot(root) == before
    document = tomllib.loads(dict(plan.replacements)["pyproject.toml"].decode())
    assert document["project"]["dependencies"] == ["packaging>=26.3", "research-repo-tools==0.1.7"]
    assert document["project"]["optional-dependencies"]["visual"] == [
        'research-repo-tools[notebooks]==0.1.7; sys_platform == "win32"',
        'research-repo-tools[notebooks]==0.1.7; sys_platform != "win32"',
    ]
    assert document["dependency-groups"]["tooling"] == ["research-repo-tools==0.1.7"]
    assert document["dependency-groups"]["dev"] == [{"include-group": "tooling"}, "ruff==0.16.9"]

    def fail(*_args, **_kwargs):
        assert manifest.read_bytes() == dict(plan.replacements)["pyproject.toml"]
        raise subprocess.CalledProcessError(1, ["uv", "sync"])

    with monkeypatch.context() as patch:
        patch.setattr(adoption, "_sync", fail)
        with pytest.raises(subprocess.CalledProcessError):
            adoption.apply_python_adoption(plan)
    assert snapshot(root) == before
    adoption.apply_python_adoption(plan)
    assert manifest.read_bytes() == dict(plan.replacements)["pyproject.toml"]


def test_adoption_rejects_direct_runtime_source_before_resolving(consumer):
    root, calls = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(
        manifest.read_bytes().replace(
            b"[dependency-groups]",
            b'dependencies = ["research-repo-tools @ https://example.invalid/tool.whl"]\r\n[dependency-groups]',
        )
    )
    before = snapshot(root)
    with pytest.raises(ValueError, match=r"adoption cannot repin.*project\.dependencies"):
        adoption.plan_python_adoption(config.load(root=root))
    assert not calls and snapshot(root) == before


def test_stale_plan_fails_before_installs_or_replacement(consumer, monkeypatch):
    root, _ = consumer
    plan = adoption.plan_python_adoption(config.load(root=root))
    (root / "README.md").write_bytes(b"new user work")
    before = snapshot(root)
    monkeypatch.setattr(toolchain.Runtime, "sync", lambda _: pytest.fail("installed before stale-input rejection"))
    with pytest.raises(ValueError, match="source changed"):
        adoption.apply_python_adoption(plan)
    assert snapshot(root) == before


def test_inaccessible_environment_never_enters_rebuild(tmp_path, monkeypatch):
    environment = tmp_path / ".venv"
    environment.mkdir()
    original = environment / "pyvenv.cfg"
    original.write_bytes(b"original")
    deny_stat_once(monkeypatch, environment)
    with pytest.raises(PermissionError, match="metadata unavailable"), adoption._rebuild_environment(environment):
        pytest.fail("rebuild started before establishing environment ownership")
    assert original.read_bytes() == b"original"


def test_windows_locked_environment_rename_leaves_prior_state(consumer, monkeypatch):
    root, _ = consumer
    (root / ".venv").mkdir()
    (root / ".venv/pyvenv.cfg").write_bytes(b"previous usable interpreter")
    before = snapshot(root)
    plan = adoption.plan_python_adoption(config.load(root=root))
    original = Path.rename

    def locked(path, target):
        if path == root / ".venv":
            raise PermissionError("Windows process holds the environment open")
        return original(path, target)

    monkeypatch.setattr(Path, "rename", locked)
    with pytest.raises(PermissionError):
        adoption.apply_python_adoption(plan)
    assert snapshot(root) == before


def test_ordinary_drift_check_does_not_resolve_or_install(consumer, monkeypatch):
    root, calls = consumer
    before = snapshot(root)
    with pytest.raises(ValueError, match="shared Python drift.*toolchain adopt"):
        python_baseline.check(root)
    assert not calls and snapshot(root) == before


@pytest.mark.parametrize("target", ["py316", "future"])
def test_incompatible_targets_fail_before_resolution(consumer, monkeypatch, target):
    root, _calls = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes().replace(b"py313", target.encode()))
    before = snapshot(root)
    with pytest.raises(ValueError, match="incompatible"):
        adoption.plan_python_adoption(config.load(root=root))
    assert snapshot(root) == before


def test_new_inputs_reject_stale_plan(consumer, monkeypatch):
    root, _calls = consumer
    plan = adoption.plan_python_adoption(config.load(root=root))
    (root / "new.py").write_bytes(b"new_source = True\n")
    monkeypatch.setattr(adoption, "select_files", lambda *_args, **_kwargs: (*plan.inventory, "new.py"))
    with pytest.raises(ValueError, match="inventory changed"):
        adoption.apply_python_adoption(plan)


def test_candidate_preserves_executable_build_helpers(consumer, monkeypatch):
    root, _ = consumer
    helper = root / "build-helper.sh"
    helper.write_bytes(b"#!/bin/sh\nexit 0\n")
    helper.chmod(0o755)
    inventory = adoption.select_files(root)
    monkeypatch.setattr(adoption, "select_files", lambda *_args, **_kwargs: (*inventory, helper.name))
    execute = adoption.run_safe_command

    def check_candidate(command, args, **kwargs):
        if args[0] == "lock":
            candidate = kwargs["cwd"] / helper.name
            assert candidate.read_bytes() == helper.read_bytes()
            assert candidate.stat().st_mode & 0o111 == helper.stat().st_mode & 0o111
        return execute(command, args, **kwargs)

    monkeypatch.setattr(adoption, "run_safe_command", check_candidate)
    adoption.plan_python_adoption(config.load(root=root))


def test_windows_junction_environment_rejected_before_mutation(consumer, monkeypatch):
    root, _ = consumer
    environment = root / ".venv"
    environment.mkdir()
    (environment / "pyvenv.cfg").write_bytes(b"external interpreter")
    plan = adoption.plan_python_adoption(config.load(root=root))
    before = snapshot(root)
    original = Path.is_junction
    monkeypatch.setattr(Path, "is_junction", lambda path: path == environment or original(path))
    with pytest.raises(ValueError, match="regular project virtual environment"):
        adoption.apply_python_adoption(plan)
    assert snapshot(root) == before
