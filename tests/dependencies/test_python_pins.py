"""Shared update python dev pins behavior and regression cases."""

import subprocess
import tomllib
from pathlib import Path
from typing import cast

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet

from research_repo_tools import cli, dependencies
from tests.doubles import raises
from tests.fixtures import snapshot


def lock_text(**packages: str) -> str:
    """Use uv's real lock schema so rollback fixtures also exercise the guard."""
    return "version = 1\n" + "".join(
        f'[[package]]\nname="{name}"\nversion="{version}"\nsource={{registry="https://example.invalid/simple"}}\n' for name, version in packages.items()
    )


def project_text(*requirements: str, minimal: bool = False) -> str:
    """Return a project with a dev group and optional build and runtime metadata."""
    build = "" if minimal else '[build-system]\nrequires = ["setuptools>=83"]\n\n'
    runtime = "" if minimal else 'dependencies = ["packaging>=26"]\n'
    rendered = "\n".join(f'    "{requirement}",' for requirement in requirements)
    return f'{build}[project]\nname = "fixture"\nversion = "0.1.0"\nrequires-python = ">=3.15"\n{runtime}\n[dependency-groups]\ndev = [\n{rendered}\n]\n'


MIXED_PROJECT = project_text("pytest>=9.1", "ruff==0.16.2", "semgrep==1.172.0", "ty~=0.0.66")
MINIMAL_PROJECT = project_text("ruff==0.16.2", "semgrep==1.172.0", minimal=True)


def resolution_metadata(args: list[str]) -> dict[str, object]:
    """Read the resolver's PEP 723 input while its temporary file exists."""
    assert args[:2] == ["export", "--script"]
    lines = Path(args[2]).read_text(encoding="utf-8").splitlines()
    assert lines[0] == "# /// script" and lines[-1] == "# ///"
    return cast(dict[str, object], tomllib.loads("\n".join(line.removeprefix("# ") for line in lines[1:-1])))


@pytest.mark.parametrize("manifest", [MIXED_PROJECT, MINIMAL_PROJECT], ids=["mixed", "minimal"])
def test_parse_project_selects_only_exact_simple_dev_pins(manifest: str) -> None:
    python_version, pins = dependencies.parse_project(manifest)
    assert python_version == SpecifierSet(">=3.15")
    assert pins == [dependencies.DevPin("ruff", "0.16.2"), dependencies.DevPin("semgrep", "1.172.0")]


@pytest.mark.parametrize(
    "manifest",
    [
        pytest.param(project_text("ruff==0.16.2,!=0.16.3", "semgrep==1.172.*", "ty==0.0.66; python_version >= '3.15'"), id="compound-wildcard-marker"),
        pytest.param(project_text("pytest>=9.1", "ruff~=0.16"), id="ranges"),
        pytest.param(project_text("ruff>=0.16", minimal=True), id="minimal-range"),
    ],
)
def test_parse_project_leaves_non_exact_requirements_unmanaged(manifest: str) -> None:
    python_version, pins = dependencies.parse_project(manifest)
    assert python_version == SpecifierSet(">=3.15")
    assert pins == []


def test_local_extra_resolution_normalizes_both_sides_and_rejects_ambiguous_keys():
    text = (
        '[project]\nname="consumer"\n[project.optional-dependencies]\n"Support.Tools"=["pytest==9"]\n'
        '[dependency-groups]\ndev=["consumer[support_tools,Support-Tools]"]\n'
    )
    assert dependencies._resolution_requirements(text, []) == ["pytest==9"]
    with pytest.raises(ValueError, match=r"project\.optional-dependencies\.support-tools must be a requirement array"):
        dependencies._resolution_requirements(text.replace('"Support.Tools"', '"Other.Tools"'), [])
    ambiguous = text.replace("[dependency-groups]", "support_tools=[]\n[dependency-groups]")
    with pytest.raises(ValueError, match="duplicate normalized.*extra"):
        dependencies._resolution_requirements(ambiguous, [])


def test_included_local_extra_retains_group_selection_and_dependency_markers() -> None:
    text = """
[project]
name = "consumer"
[project.optional-dependencies]
"Support.Tools" = ["pytest==9; platform_machine == 'arm64'"]
[dependency-groups]
dev = ["pytest==9", {include-group="tooling"}]
tooling = ["consumer[support_tools]; sys_platform == 'darwin' or sys_platform == 'win32'"]
[tool.uv.dependency-groups]
tooling = {requires-python=">=3.15"}
"""
    _, pins = dependencies.parse_project(text)
    direct, included = map(Requirement, dependencies._resolution_requirements(text, pins))
    assert direct == Requirement("pytest>=9")
    assert included.name == "pytest" and included.specifier == SpecifierSet("==9")
    marker = included.marker
    assert marker is not None
    active = {"sys_platform": "darwin", "platform_machine": "arm64", "python_full_version": "3.15.0"}
    assert marker.evaluate(active)
    assert not marker.evaluate(active | {"sys_platform": "linux"})
    assert not marker.evaluate(active | {"platform_machine": "x86_64"})
    assert not marker.evaluate(active | {"python_full_version": "3.14.0"})


@pytest.mark.parametrize(("name", "include"), [("tooling", "tooling"), ("tooling-extra", "Tooling.Extra")])
def test_tooling_group_is_a_retained_constraint_not_an_upgrade_target(name, include):
    text = project_text("ruff==0.16.2").replace("dev = [", f'{name} = ["research-repo-tools==0.1.0", "ruff<0.17"]\ndev = [{{include-group="{include}"}},')
    _, pins = dependencies.parse_project(text)
    assert pins == [dependencies.DevPin("ruff", "0.16.2")]
    requirements = dependencies._resolution_requirements(text, pins)
    assert requirements == ["packaging>=26", "research-repo-tools==0.1.0", "ruff<0.17", "ruff>=0.16.2"]
    masked_groups = dependencies._masked_manifest(text, frozenset({"ruff"}))["dependency-groups"]
    assert isinstance(masked_groups, dict)
    assert masked_groups[name] == [
        "research-repo-tools==0.1.0",
        "ruff<0.17",
    ]


@pytest.mark.parametrize(
    ("groups", "error", "diagnostic"),
    [
        ('dev=[{include-group="absent"}]', TypeError, "dependency-groups.absent must be an array"),
        ('dev=[{include-group="tools"}]\ntools=[{include-group="dev"}]', ValueError, "dependency group cycle: dev -> tools -> dev"),
        ('dev=[{include-group="tools", extra=true}]\ntools=[]', TypeError, "dependency-groups.dev entries must be requirements or include-group tables"),
    ],
)
def test_invalid_dependency_group_includes_rejected(groups, error, diagnostic):
    text = '[project]\nrequires-python=">=3.15"\n[dependency-groups]\n' + groups
    with pytest.raises(error, match=diagnostic):
        dependencies.parse_project(text)


def test_parse_resolution_preserves_direct_order_and_ignores_transitives() -> None:
    pins = [dependencies.DevPin("ruff", "0.16.2"), dependencies.DevPin("semgrep", "1.172.0")]
    output = "packaging==26.3\nsemgrep==1.174.0\nruff==0.16.4\nmcp==1.29.0\n"
    assert dependencies.parse_resolution(output, pins) == [
        dependencies.DevPin("ruff", "0.16.4"),
        dependencies.DevPin("semgrep", "1.174.0"),
    ]


def test_parse_resolution_rejects_missing_direct_tool() -> None:
    pins = [dependencies.DevPin("semgrep", "1.172.0")]
    with pytest.raises(ValueError, match="uv resolver output omitted direct development tool: semgrep"):
        dependencies.parse_resolution("mcp==1.29.0\n", pins)


@pytest.mark.parametrize(
    ("original", "existing_lock", "requirements"),
    [
        pytest.param(MIXED_PROJECT, True, ["packaging>=26", "pytest>=9.1", "ruff>=0.16.2", "semgrep>=1.172.0", "ty~=0.0.66"], id="mixed-locked"),
        pytest.param(MINIMAL_PROJECT, False, ["ruff>=0.16.2", "semgrep>=1.172.0"], id="minimal-unlocked"),
    ],
)
def test_update_dev_pins_applies_one_exact_transaction_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, original: str, existing_lock: bool, requirements: list[str]
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_bytes(original.encode())
    uv_lock = tmp_path / "uv.lock"
    if existing_lock:
        uv_lock.write_bytes(lock_text(ruff="0.16.2", semgrep="1.172.0").encode())

    updated = original.replace("ruff==0.16.2", "ruff==0.16.4").replace("semgrep==1.172.0", "semgrep==1.174.0")
    updated_lock = lock_text(ruff="0.16.4", semgrep="1.174.0").encode()
    target = ["--directory", str(tmp_path), "--project", str(tmp_path)]
    calls: list[str] = []

    def fake_run(command: str, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command == "uv"
        assert kwargs == {"cwd": tmp_path, "env": None, "timeout": 300}
        calls.append(args[0])
        if args[0] == "export":
            assert args == ["export", "--script", args[2], "--format", "requirements.txt", "--no-header", "--no-annotate", "--no-hashes", *target]
            assert resolution_metadata(args) == {"requires-python": ">=3.15", "dependencies": requirements}
            output = "ruff==0.16.4\nsemgrep==1.174.0\nmcp==1.29.0\n"
        else:
            assert args == ["add", "--dev", "--no-sync", "ruff==0.16.4", "semgrep==1.174.0", *target]
            pyproject.write_bytes(updated.encode())
            uv_lock.write_bytes(updated_lock)
            output = ""
        return subprocess.CompletedProcess([command, *args], 0, stdout=output, stderr="")

    monkeypatch.setattr(dependencies, "run_safe_command", fake_run)
    assert dependencies.update_dev_pins(pyproject) == {"ruff": ("0.16.2", "0.16.4"), "semgrep": ("1.172.0", "1.174.0")}
    assert calls == ["export", "add"]
    expected = {"pyproject.toml": updated.encode(), "uv.lock": updated_lock}
    assert snapshot(tmp_path) == expected

    requirements = [raw.replace("ruff>=0.16.2", "ruff>=0.16.4").replace("semgrep>=1.172.0", "semgrep>=1.174.0") for raw in requirements]
    assert dependencies.update_dev_pins(pyproject) == {}
    assert calls == ["export", "add", "export"]
    assert snapshot(tmp_path) == expected


def test_update_dev_pins_rolls_back_collateral_manifest_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pyproject = tmp_path / "pyproject.toml"
    original = project_text("pytest>=9.1", "ruff==0.16.2")
    pyproject.write_text(original, encoding="utf-8", newline="\n")

    def mutate_unmanaged_requirement(command: str, args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["export", "--script"]:
            return subprocess.CompletedProcess([command, *args], 0, stdout="ruff==0.16.4\n", stderr="")
        pyproject.write_text(original.replace("ruff==0.16.2", "ruff==0.16.4").replace("pytest>=9.1", "pytest>=9.2"), encoding="utf-8", newline="\n")
        return subprocess.CompletedProcess([command, *args], 0, stdout="", stderr="")

    monkeypatch.setattr(dependencies, "run_safe_command", mutate_unmanaged_requirement)
    with pytest.raises(ValueError, match="changed non-target manifest content"):
        dependencies.update_dev_pins(pyproject)
    assert pyproject.read_text(encoding="utf-8") == original


def test_resolver_failure_leaves_manifest_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pyproject = tmp_path / "pyproject.toml"
    original = project_text("pytest>=9.1", "ruff==0.16.2")
    pyproject.write_text(original, encoding="utf-8", newline="\n")

    error = subprocess.CalledProcessError(1, ["uv", "export"], stderr="resolver conflict")
    monkeypatch.setattr(dependencies, "run_safe_command", raises(error))
    with pytest.raises(subprocess.CalledProcessError):
        dependencies.update_dev_pins(pyproject)
    assert pyproject.read_text(encoding="utf-8") == original


def test_main_skips_uv_when_group_has_no_exact_pins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(project_text("pytest>=9.1", "ruff~=0.16"), encoding="utf-8", newline="\n")

    monkeypatch.setattr(dependencies, "run_safe_command", raises(AssertionError("uv must not run without exact pins")))
    assert dependencies.main(["--pyproject", str(pyproject)]) == 0
    assert capsys.readouterr().out == "No exact direct Python development-tool pins to update.\n"


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [pytest.param(None, "resolver conflict", id="stderr"), pytest.param("actionable resolver conflict", "", id="stdout-fallback")],
)
def test_main_reports_uv_diagnostics_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stdout: str | None, stderr: str
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(project_text("semgrep==1.172.0"), encoding="utf-8", newline="\n")
    error = subprocess.CalledProcessError(1, ["uv", "export"], output=stdout, stderr=stderr)
    monkeypatch.setattr(dependencies, "run_safe_command", raises(error))
    assert dependencies.main(["--pyproject", str(pyproject)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"failed to update Python development-tool pins: {stderr or stdout}\n"


def test_update_dev_pins_rejects_nonstandard_manifest_before_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "release-tools.toml"
    original = project_text("ruff==0.16.2")
    manifest.write_text(original, encoding="utf-8", newline="\n")

    monkeypatch.setattr(dependencies, "run_safe_command", raises(AssertionError("uv must not discover a sibling project for a nonstandard manifest")))
    with pytest.raises(ValueError, match="conventional pyproject\\.toml"):
        dependencies.update_dev_pins(manifest)
    assert manifest.read_text(encoding="utf-8") == original


def test_update_dev_pins_rejects_uv_workspace_member_before_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root_manifest = tmp_path / "pyproject.toml"
    root_manifest.write_text('[tool.uv.workspace]\nmembers = ["member"]\n', encoding="utf-8", newline="\n")
    root_lock = tmp_path / "uv.lock"
    root_lock.write_bytes(b"workspace lock\n")
    member = tmp_path / "member"
    member.mkdir()
    member_manifest = member / "pyproject.toml"
    member_manifest.write_text(project_text("ruff==0.16.2"), encoding="utf-8", newline="\n")

    monkeypatch.setattr(dependencies, "run_safe_command", raises(AssertionError("uv must not run for a workspace member")))
    with pytest.raises(TypeError, match="must not select a uv workspace member"):
        dependencies.update_dev_pins(member_manifest)
    assert root_lock.read_bytes() == b"workspace lock\n"
    assert member_manifest.read_text(encoding="utf-8") == project_text("ruff==0.16.2")


def test_main_reports_resolver_timeout_and_leaves_project_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    original = project_text("ruff==0.16.2")
    pyproject.write_text(original, encoding="utf-8", newline="\n")

    def timed_out(_command: str, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        timeout = kwargs.get("timeout")
        if not isinstance(timeout, int | float):
            msg = "expected a finite subprocess timeout"
            raise TypeError(msg)
        raise subprocess.TimeoutExpired(["uv", *args], timeout)

    monkeypatch.setattr(dependencies, "run_safe_command", timed_out)
    assert dependencies.main(["--pyproject", str(pyproject)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "timed out after 300 seconds" in captured.err
    assert pyproject.read_text(encoding="utf-8") == original


@pytest.fixture
def timed_out_add(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Simulate uv add timing out after both files have been modified."""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_bytes(project_text("ruff==0.16.2").encode())
    uv_lock = tmp_path / "uv.lock"
    uv_lock.write_bytes(lock_text(ruff="0.16.2").encode())

    def time_out_after_mutation(command: str, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["export", "--script"]:
            return subprocess.CompletedProcess([command, *args], 0, stdout="ruff==0.16.4\n", stderr="")
        assert args[0] == "add"
        pyproject.write_bytes(project_text("ruff==0.16.4").encode())
        uv_lock.write_bytes(b"partially updated\n")
        timeout = kwargs["timeout"]
        assert isinstance(timeout, int | float)
        raise subprocess.TimeoutExpired(["uv", *args], timeout)

    monkeypatch.setattr(dependencies, "run_safe_command", time_out_after_mutation)
    return pyproject


def test_main_rolls_back_manifest_and_lock_after_uv_add_timeout(timed_out_add: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = snapshot(timed_out_add.parent)
    assert dependencies.main(["--pyproject", str(timed_out_add)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "timed out after 300 seconds" in captured.err
    assert snapshot(timed_out_add.parent) == before


def test_update_dev_pins_rolls_back_manifest_and_lock_after_timeout(timed_out_add: Path) -> None:
    before = snapshot(timed_out_add.parent)
    with pytest.raises(subprocess.TimeoutExpired):
        dependencies.update_dev_pins(timed_out_add)
    assert snapshot(timed_out_add.parent) == before


def test_main_rejects_symlinked_lock_without_mutating_link_or_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    original_manifest = project_text("ruff==0.16.2")
    pyproject.write_text(original_manifest, encoding="utf-8", newline="\n")
    lock_target = tmp_path / "shared.lock"
    original_lock = lock_text(ruff="0.16.2").encode()
    lock_target.write_bytes(original_lock)
    uv_lock = tmp_path / "uv.lock"
    try:
        uv_lock.symlink_to(lock_target.name)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("symlink creation is unavailable on this runner")
        raise
    original_link = uv_lock.readlink()

    monkeypatch.setattr(dependencies, "run_safe_command", raises(AssertionError("uv must not run with a symlinked lockfile")))
    assert dependencies.main(["--pyproject", str(pyproject)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "uv.lock must not be a symbolic link" in captured.err
    assert uv_lock.is_symlink()
    assert uv_lock.readlink() == original_link
    assert uv_lock.samefile(lock_target)
    assert lock_target.read_bytes() == original_lock
    assert pyproject.read_text(encoding="utf-8") == original_manifest


@pytest.mark.parametrize("failed_file", ["pyproject.toml", "uv.lock"])
def test_failed_update_retains_recovery_bytes_after_rollback_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failed_file: str
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(project_text("ruff==0.16.2"), encoding="utf-8", newline="\n")
    lock = tmp_path / "uv.lock"
    lock.write_bytes(lock_text(ruff="0.16.2").replace("\n", "\r\n").encode())
    originals = {path: path.read_bytes() for path in (pyproject, lock)}

    def fail_update(command: str, args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["export", "--script"]:
            return subprocess.CompletedProcess([command, *args], 0, stdout="ruff==0.16.4\n", stderr="")
        pyproject.write_text("partial manifest\n", encoding="utf-8", newline="\n")
        lock.write_text("partial lock\n", encoding="utf-8", newline="\n")
        msg = "primary update failure"
        raise OSError(msg)

    original_replace = Path.replace

    def fail_restore(source: Path, target: Path) -> Path:
        if target == tmp_path / failed_file:
            raise PermissionError("rollback failure")
        return original_replace(source, target)

    monkeypatch.setattr(dependencies, "run_safe_command", fail_update)
    monkeypatch.setattr(Path, "replace", fail_restore)
    assert dependencies.main(["--pyproject", str(pyproject)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "primary update failure" in captured.err
    assert "rollback failure" in captured.err
    assert "Traceback" not in captured.err
    retained = set(tmp_path.iterdir()) - originals.keys()
    assert len(retained) == 1
    backup = retained.pop()
    assert backup.read_bytes() == originals[tmp_path / failed_file]
    assert str(backup) in captured.err
    for path, payload in originals.items():
        if path.name != failed_file:
            assert path.read_bytes() == payload


@pytest.mark.parametrize("executable", ["custom-uv", "./tools/uv"])
@pytest.mark.parametrize("explicit_root", [False, True])
def test_update_python_uses_selected_uv_for_resolution_and_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, executable: str, explicit_root: bool
) -> None:
    root = tmp_path / "consumer"
    root.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    manifest = root / "pyproject.toml"
    manifest.write_text(project_text("ruff==0.16.2"), encoding="utf-8", newline="\n")
    settings = (elsewhere if explicit_root else root) / "tools.toml"
    settings.write_text(f'[deps]\nuv="{executable}"\n', encoding="utf-8", newline="\n")
    calls = []

    def run(command: str, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs["cwd"] == root
        calls.append((command, args[0]))
        if args[0] == "add":
            manifest.write_text(project_text("ruff==0.16.4"), encoding="utf-8", newline="\n")
            manifest.with_name("uv.lock").write_text(lock_text(ruff="0.16.4"), encoding="utf-8", newline="\n")
        return subprocess.CompletedProcess([command, *args], 0, "ruff==0.16.4\n", "")

    monkeypatch.setattr(dependencies, "run_safe_command", run)
    monkeypatch.chdir(elsewhere)
    args = ["--config", str(settings)] + (["--root", str(root)] if explicit_root else [])
    assert cli.main([*args, "deps", "update-python"]) == 0
    selected = str(root / "tools/uv") if executable.startswith(".") else executable
    assert calls == [(selected, "export"), (selected, "add")]
    assert manifest.read_text(encoding="utf-8") == project_text("ruff==0.16.4")


def test_resolve_latest_pins_keeps_ranged_constraints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(project_text("pytest>=9.1", "ruff==0.16.2", "ruff<0.17"), encoding="utf-8", newline="\n")
    calls: list[tuple[str, list[str], dict[str, object]]] = []

    def fake_run(command: str, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert resolution_metadata(args)["dependencies"] == ["packaging>=26", "pytest>=9.1", "ruff>=0.16.2", "ruff<0.17"]
        calls.append((command, args, kwargs))
        return subprocess.CompletedProcess([command, *args], 0, stdout="ruff==0.16.4\n", stderr="")

    monkeypatch.setattr(dependencies, "run_safe_command", fake_run)
    resolved = dependencies.resolve_latest_pins([dependencies.DevPin("ruff", "0.16.2")], SpecifierSet(">=3.15"), tmp_path)
    assert resolved == [dependencies.DevPin("ruff", "0.16.4")]
    assert len(calls) == 1
    assert calls[0][2] == {"cwd": tmp_path, "env": None, "timeout": dependencies.UV_RESOLVE_TIMEOUT_SECONDS}
    assert not Path(calls[0][1][2]).exists()


def test_resolution_retains_project_and_compound_constraints_on_managed_distributions() -> None:
    manifest = project_text("packaging==26.2", "packaging<27", "packaging!=26.4; python_version >= '3.15'", "ruff==0.16.2,!=0.16.3")
    _python, pins = dependencies.parse_project(manifest)
    assert dependencies._resolution_requirements(manifest, pins) == [
        "packaging>=26",
        "packaging>=26.2",
        "packaging<27",
        "packaging!=26.4; python_version >= '3.15'",
        "ruff==0.16.2,!=0.16.3",
    ]


def test_symlinked_lock_is_rejected_before_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(project_text("ruff==0.16.2"), encoding="utf-8", newline="\n")
    retained = tmp_path / "retained.lock"
    retained.write_bytes(b"must not change\n")
    lock = tmp_path / "uv.lock"
    try:
        lock.symlink_to(retained)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip("symlink creation is unavailable on this runner")
        raise
    original = manifest.read_bytes()
    original_link = lock.readlink()
    assert lock.samefile(retained)
    monkeypatch.setattr(dependencies, "run_safe_command", raises(AssertionError("uv ran before rejecting a symlink")))
    with pytest.raises(ValueError, match="symbolic link"):
        dependencies.update_dev_pins(manifest)
    assert manifest.read_bytes() == original
    assert retained.read_bytes() == b"must not change\n"
    assert lock.is_symlink()
    assert lock.readlink() == original_link and lock.samefile(retained)


def test_update_dev_pins_removes_new_lock_after_failed_transaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pyproject = tmp_path / "pyproject.toml"
    original_manifest = project_text("ruff==0.16.2")
    pyproject.write_text(original_manifest, encoding="utf-8", newline="\n")
    uv_lock = tmp_path / "uv.lock"

    def fail_after_creating_lock(command: str, args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["export", "--script"]:
            return subprocess.CompletedProcess([command, *args], 0, stdout="ruff==0.16.4\n", stderr="")
        pyproject.write_text(original_manifest.replace("ruff==0.16.2", "ruff==0.16.4"), encoding="utf-8", newline="\n")
        uv_lock.write_text("partially created\n", encoding="utf-8", newline="\n")
        raise subprocess.CalledProcessError(1, [command, *args], stderr="injected failure")

    monkeypatch.setattr(dependencies, "run_safe_command", fail_after_creating_lock)
    with pytest.raises(subprocess.CalledProcessError, match="returned non-zero exit status 1"):
        dependencies.update_dev_pins(pyproject)
    assert pyproject.read_text(encoding="utf-8") == original_manifest
    assert not uv_lock.exists()


@pytest.mark.parametrize("requires", [">=3.15.1", ">=3.15,<3.16", ">=3.15,!=3.15.1", "~=3.15.1", "==3.15.*"])
def test_resolver_receives_complete_python_constraints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requires: str) -> None:
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(project_text("ruff==0.16.2").replace(">=3.15", requires), encoding="utf-8", newline="\n")
    constraints, pins = dependencies.parse_project(manifest.read_text())
    sources: list[Path] = []

    def run(command: str, args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert resolution_metadata(args)["requires-python"] == str(SpecifierSet(requires))
        sources.append(Path(args[2]))
        return subprocess.CompletedProcess([command, *args], 0, "ruff==0.16.4\n", "")

    monkeypatch.setattr(dependencies, "run_safe_command", run)
    assert dependencies.resolve_latest_pins(pins, constraints, tmp_path) == [dependencies.DevPin("ruff", "0.16.4")]
    assert sources and all(not path.exists() for path in sources)


@pytest.mark.parametrize("requires", ["42", '"invalid"', '">=3.16,<3.15"'])
def test_invalid_python_constraints_fail_before_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, requires: str) -> None:
    manifest = tmp_path / "pyproject.toml"
    manifest.write_text(project_text("ruff==0.16.2").replace('">=3.15"', requires), encoding="utf-8", newline="\n")
    original = manifest.read_bytes()
    monkeypatch.setattr(dependencies, "run_safe_command", raises(AssertionError("uv ran with invalid Python constraints")))

    assert cli.main(["--root", str(tmp_path), "deps", "update-python"]) == 1
    assert manifest.read_bytes() == original
    assert not manifest.with_name("uv.lock").exists()
