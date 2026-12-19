"""Public update orchestration rejects bad inventories and isolates uv projects."""

import json
import subprocess
from pathlib import Path

import pytest

from research_repo_tools import cli, python_updates
from tests.doubles import deny_stat_once


def manifest(project: Path, *, projects: tuple[str, ...] = ()) -> Path:
    project.mkdir(parents=True, exist_ok=True)
    path = project / "pyproject.toml"
    path.write_text(
        '[project]\nname="fixture"\nversion="0.0.0"\nrequires-python=">=3.15"\n'
        "[dependency-groups]\ndev=[]\n"
        '[tool.uv]\nrequired-version="==0.13.4"\n'
        f"[tool.research-repo-tools.deps]\npython-projects={json.dumps(projects)}\n",
        encoding="utf-8",
        newline="\n",
    )
    (project / ".python-version").write_text("3.15\n", encoding="utf-8", newline="\n")
    return path


@pytest.mark.parametrize(
    "projects,diagnostic",
    [
        (("missing",), "existing file"),
        (("../outside",), "repository-relative"),
        (("/absolute",), "repository-relative"),
        (("C:/outside",), "repository-relative"),
        (("tooling\\scanner",), "repository-relative"),
        ((".",), "repository-relative"),
        (("scanner", "scanner"), "duplicate"),
        (("scanner", "Scanner"), "duplicate"),
    ],
)
def test_invalid_inventory_fails_before_any_update(tmp_path, monkeypatch, capsys, projects, diagnostic):
    path = manifest(tmp_path, projects=projects)
    manifest(tmp_path / "scanner")
    original = path.read_bytes()
    monkeypatch.setattr(python_updates.dependencies, "update_project_groups", lambda *args, **kwargs: pytest.fail("updated before preflight"))
    assert cli.main(["--root", str(tmp_path), "deps", "update-python", "--all-projects"]) == 1
    assert diagnostic in capsys.readouterr().err
    assert path.read_bytes() == original
    assert not (tmp_path / "uv.lock").exists()
    assert not (tmp_path / ".venv").exists()


def test_workspace_member_is_not_updated_as_an_independent_project(tmp_path, capsys):
    path = manifest(tmp_path, projects=("scanner",))
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write('[tool.uv.workspace]\nmembers=["scanner"]\n')
    manifest(tmp_path / "scanner")
    assert cli.main(["--root", str(tmp_path), "deps", "update-python", "--all-projects"]) == 1
    assert "workspace" in capsys.readouterr().err
    assert not (tmp_path / "uv.lock").exists()


@pytest.mark.parametrize(
    "source,diagnostic",
    [
        ("not valid toml", "Expected"),
        ("[dependency-groups]\ndev=[]\n", "[project] table"),
        ("[project]\nrequires-python=42\n", "must be a string"),
        ('[project]\nrequires-python=">=3.16,<3.15"\n', "no matching versions"),
        ("[project]\noptional-dependencies=[]\n", "project.optional-dependencies must be a table"),
        ("build-system=[]\n[project]\n", "build-system must be a table"),
        ('[project.optional-dependencies]\nprofile="package==1"\n', "project.optional-dependencies.profile must be a requirement array"),
        ('[project]\n[build-system]\nrequires=[{include-group="dev"}]\n', "build-system.requires contains an invalid requirement entry"),
        ('[project]\ndependencies=["example @ git+https://example.invalid/repository@main"]\n', "project.dependencies: example: Python pin updates"),
        (
            f'[project]\n[dependency-groups]\nbuild=["example @ git+https://example.invalid/repository@{"a" * 40}"]\n',
            "dependency-groups.build: example: Python pin updates",
        ),
    ],
)
def test_invalid_independent_manifest_identifies_project_before_update(tmp_path, monkeypatch, capsys, source, diagnostic):
    main = manifest(tmp_path, projects=("tooling/scanner",))
    scanner = manifest(tmp_path / "tooling/scanner")
    scanner.write_text(source, encoding="utf-8", newline="\n")
    original = main.read_bytes()
    monkeypatch.setattr(python_updates.dependencies, "update_project_groups", lambda *args, **kwargs: pytest.fail("updated before preflight"))
    assert cli.main(["--root", str(tmp_path), "deps", "update-python", "--all-projects"]) == 1
    error = capsys.readouterr().err
    assert "tooling/scanner:" in error
    assert diagnostic in error
    assert main.read_bytes() == original
    assert not (tmp_path / "uv.lock").exists()
    assert not (tmp_path / ".venv").exists()


def test_invalid_main_manifest_keeps_original_diagnostic(tmp_path, capsys):
    main = manifest(tmp_path)
    main.write_text("[project]\nrequires-python=42\n", encoding="utf-8", newline="\n")
    assert cli.main(["--root", str(tmp_path), "deps", "update-python", "--all-projects"]) == 1
    assert capsys.readouterr().err == "research-repo-tools: project.requires-python must be a string\n"


def test_invalid_requirement_reports_its_field_without_disclosing_source_credentials(tmp_path, capsys):
    manifest(tmp_path, projects=("scanner",))
    scanner = manifest(tmp_path / "scanner")
    requirement = 'backend @ git+ssh://user:fixture-secret@example.invalid/backend.git ; python_version => "3"'
    scanner.write_bytes(f"[project]\ndependencies={json.dumps([requirement])}\n".encode())
    assert cli.main(["--root", str(tmp_path), "deps", "update-python", "--all-projects"]) == 1
    diagnostic = capsys.readouterr().err
    assert "scanner: project.dependencies contains an invalid requirement" in diagnostic
    assert "fixture-secret" not in diagnostic
    assert not (tmp_path / "uv.lock").exists()


@pytest.mark.parametrize("failure", [None, "root-pins", "root-lock", "scanner-pins", "scanner-lock"])
def test_update_isolates_environments_and_stops_on_failure(tmp_path, monkeypatch, failure):
    manifest(tmp_path, projects=("tooling/scanner", "tooling/later"))
    for name in ("scanner", "later"):
        manifest(tmp_path / "tooling" / name)
    monkeypatch.setattr(python_updates.toolchain.Runtime, "inspect", lambda self: [])
    monkeypatch.setattr(
        python_updates.toolchain.Runtime,
        "project_environment",
        lambda self: {
            "UV_PYTHON": "/other/python",
            "VIRTUAL_ENV": "/other/venv",
            "UV_PROJECT_ENVIRONMENT": "/other/venv",
            "UV_CONFIG_FILE": "/other/config",
            "UV_OFFLINE": "1",
            "PATH": "managed-tools",
        },
    )
    calls = []

    def pins(path, **kwargs):
        assert kwargs["env"] == {"UV_OFFLINE": "1", "PATH": "managed-tools"}
        label = ("root" if path.parent == tmp_path else path.parent.name) + "-pins"
        calls.append(label)
        if failure == label:
            raise ValueError("injected candidate failure")
        return {}

    def run(command, args, *, cwd, env, timeout):
        relative = cwd.relative_to(tmp_path).as_posix()
        label = ("root" if relative == "." else cwd.name) + "-" + args[0]
        calls.append(label)
        assert command == "uv"
        assert args[-4:] == ["--directory", str(cwd), "--project", str(cwd)]
        assert env == {
            "UV_OFFLINE": "1",
            "PATH": "managed-tools",
            "UV_PROJECT_ENVIRONMENT": str(cwd / ".venv"),
        }
        assert ("--group" in args) == (relative == "." and args[0] == "sync")
        assert timeout > 0
        if args[0] == "lock":
            (cwd / "uv.lock").write_text("version=1\npackage=[]\n", encoding="utf-8", newline="\n")
        if label == failure:
            raise subprocess.CalledProcessError(23, [command, *args])

    monkeypatch.setattr(python_updates.dependencies, "update_project_groups", pins)
    monkeypatch.setattr(python_updates, "run_command_live", run)
    assert cli.main(["--root", str(tmp_path), "deps", "update-python", "--all-projects"]) == (0 if failure is None else 1)
    expected = ["root-pins", "root-lock", "scanner-pins", "scanner-lock", "later-pins", "later-lock", "root-sync", "scanner-sync", "later-sync"]
    assert calls == (expected if failure is None else expected[: expected.index(failure) + 1])


@pytest.mark.parametrize("scenario", ["new", "existing", "inaccessible", "interrupted"])
def test_sync_failure_cleans_new_environment_or_reports_failed_recovery(tmp_path, monkeypatch, capsys, scenario):
    path = manifest(tmp_path)
    lock = tmp_path / "uv.lock"
    lock.write_bytes(b"version=1\npackage=[]\n")
    original = path.read_bytes(), lock.read_bytes()
    environment = tmp_path / ".venv"
    if scenario != "new":
        environment.mkdir()
        (environment / "pyvenv.cfg").write_bytes(b"original environment\n")
    monkeypatch.setattr(python_updates.toolchain.Runtime, "inspect", lambda self: [])
    monkeypatch.setattr(python_updates.toolchain.Runtime, "project_environment", lambda self: {})
    monkeypatch.setattr(python_updates.dependencies, "update_project_groups", lambda *args, **kwargs: {})
    syncs = []
    interruption = KeyboardInterrupt("stopped during restore")

    def run(command, args, **kwargs):
        if args[0] == "lock":
            lock.write_bytes(b"version=1\npackage=[]\n# candidate\n")
        else:
            syncs.append(args)
            if scenario == "interrupted" and len(syncs) == 2:
                raise interruption
            environment.mkdir(exist_ok=True)
            (environment / "partial.txt").write_bytes(b"partial installation\n")
            raise subprocess.CalledProcessError(23, [command, *args], stderr="injected sync failure")

    monkeypatch.setattr(python_updates, "run_command_live", run)
    args = ["--root", str(tmp_path), "deps", "update-python", "--all-projects"]
    if scenario == "inaccessible":
        deny_stat_once(monkeypatch, environment)
    if scenario == "interrupted":
        with pytest.raises(BaseExceptionGroup) as caught:
            cli.main(args)
        primary, recovery = caught.value.exceptions
        assert isinstance(primary, subprocess.CalledProcessError) and primary.stderr == "injected sync failure"
        assert recovery is interruption
        assert f"failed to restore Python environment {environment}" in recovery.__notes__
    else:
        assert cli.main(args) == 1
    assert (path.read_bytes(), lock.read_bytes()) == original
    assert len(syncs) == {"inaccessible": 0, "new": 1, "existing": 2, "interrupted": 2}[scenario]
    if scenario == "new":
        assert not environment.exists()
    else:
        assert (environment / "pyvenv.cfg").read_bytes() == b"original environment\n"
    errors = capsys.readouterr().err
    if scenario == "inaccessible":
        assert "metadata unavailable" in errors
    elif scenario != "interrupted":
        assert "injected sync failure" in errors
    if scenario == "existing":
        assert "failed to restore Python environment" in errors
        assert str(environment) in errors
