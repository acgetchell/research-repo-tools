"""Public toolchain adoption, setup consistency and rollback across installed distributions."""

import tomllib

import pytest

from research_repo_tools import cli, files, python_adoption, semgrep_tool, toolchain, toolchain_config
from research_repo_tools.toml_source import string_literal
from tests.doubles import returns
from tests.fixtures import snapshot
from tests.toolchain.adoption_support import consumer as consumer


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("multiline, trailing", [(False, False), (False, True), (True, False), (True, True)])
def test_semgrep_adoption_preserves_override_layout(consumer, capsys, newline, multiline, trailing):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8").replace('"ruff==0.16.9"', '"research-repo-tools[semgrep]==0.1.6"')
    missing = [string_literal(item) for item in semgrep_tool.constraints() if not item.startswith(("wcmatch==", "mcp=="))]
    entries = [
        "'WCMatch == 13.0.2'",
        "\"wheel==0.48.0 ; sys_platform == 'win32'\"",
        "'PyJWT>=2.10'",
        '"mcp==1.30.0"',
    ]
    comma = "," if trailing else ""
    if multiline:
        entries[0] += ",  # advisory [retain] until upstream lifts its pin"
        prefix = "[\n\t" + entries[0] + "\n\t" + ",\n\t".join(entries[1:])
        original = prefix + comma + " # last item\n]"
        expected = prefix + ", # last item\n\t" + ",\n\t".join(missing) + comma + "\n]"
    else:
        prefix = "[ " + ", ".join(entries)
        original = prefix + comma + " ]"
        expected = prefix + ", " + ", ".join(missing) + comma + " ]"
    text = text.replace("package = false", f"package = false\noverride-dependencies = {original} # policy")
    manifest.write_bytes(text.replace("\n", newline).encode())
    before = snapshot(root)
    command = ["--root", str(root), "toolchain", "adopt"]
    assert cli.main([*command, "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert snapshot(root) == before
    if multiline:
        assert all(f"+\t{item}" in preview for item in missing)
        assert "-\t'WCMatch" not in preview
    else:
        assert f"+override-dependencies = {expected} # policy" in preview
    assert cli.main([*command, "--apply"]) == 0
    assert f"override-dependencies = {expected} # policy\n".replace("\n", newline).encode() in manifest.read_bytes()
    groups = tomllib.loads(manifest.read_bytes().decode())["dependency-groups"]
    assert groups["tooling"] == ["research-repo-tools==0.1.7"]
    assert groups["dev"] == [{"include-group": "tooling"}, "research-repo-tools[semgrep]==0.1.7"]
    after = snapshot(root)
    capsys.readouterr()
    assert cli.main([*command, "--dry-run"]) == 0
    assert "Would update" not in capsys.readouterr().out
    assert cli.main([*command, "--apply"]) == 0
    assert snapshot(root) == after


@pytest.mark.parametrize("first", ["", "'WCMatch == 13.0.2'"])
def test_semgrep_adoption_preserves_an_inline_opening_and_comment(first):
    header = '[dependency-groups]\r\ndev = ["research-repo-tools[semgrep]==0.1.6"]\r\n[tool.uv]\r\n'
    original = f"{header}override-dependencies = [{first}  # keep\r\n]\r\n"
    result = semgrep_tool.adopt_manifest(original)
    prefix = first + "," if first else ""
    assert result.startswith(f"{header}override-dependencies = [{prefix}  # keep\r\n    ")
    assert "\n" not in result.replace("\r\n", "")
    assert semgrep_tool.adopt_manifest(result) == result


def test_semgrep_conflict_rejects_before_resolution(consumer, capsys):
    root, calls = consumer
    manifest = root / "pyproject.toml"
    text = manifest.read_bytes().replace(b"ruff==0.16.9", b"research-repo-tools[semgrep]==0.1.6")
    manifest.write_bytes(text.replace(b"package = false", b'package = false\r\noverride-dependencies=["wcmatch==1"]'))
    before = snapshot(root)
    assert cli.main(["--root", str(root), "toolchain", "adopt", "--apply"]) == 1
    assert "wcmatch==1 conflicts with the shared Semgrep override" in capsys.readouterr().err
    assert not calls and snapshot(root) == before


@pytest.mark.parametrize(
    "command",
    [
        ["setup"],
        ["toolchain", "check"],
        ["toolchain", "python-check"],
        ["python", "check"],
        ["toolchain", "adopt", "--dry-run"],
        ["toolchain", "adopt", "--apply"],
    ],
)
def test_missing_tooling_include_rejects_before_sync(consumer, monkeypatch, capsys, command):
    root, calls = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(
        b'[project]\nname="consumer"\nrequires-python=">=3.15"\n[tool.uv]\nrequired-version="==0.12.19"\n'
        b'[dependency-groups]\ntooling=["research-repo-tools[python-tools]==0.1.7"]\ndev=["research-repo-tools[python-tools,semgrep]==0.1.7"]\n'
    )
    (root / ".python-version").write_bytes(b"3.15\n")
    monkeypatch.setattr(toolchain.Runtime, "inspect", returns([]))
    before = snapshot(root)
    assert cli.main(["--root", str(root), *command]) == 1
    assert '{include-group = "tooling"}' in capsys.readouterr().err
    assert not calls and snapshot(root) == before


def test_dev_only_consumer_can_adopt_and_check(consumer, monkeypatch):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    text = manifest.read_bytes().replace(b'tooling = ["research-repo-tools==0.1.6"]', b"")
    manifest.write_bytes(text.replace(b'{include-group="tooling"}', b'"research-repo-tools[semgrep]==0.1.6"'))
    command = ["--root", str(root), "toolchain"]
    assert cli.main([*command, "adopt", "--apply"]) == 0
    monkeypatch.setattr(toolchain.Runtime, "inspect", returns([]))
    assert cli.main([*command, "check"]) == 0
    assert "tooling" not in tomllib.loads(manifest.read_bytes().decode())["dependency-groups"]


def _write_rust_inputs(root, monkeypatch, sources):
    for name, payload in sources.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    inventory = (*python_adoption.select_files(root), *sources)
    monkeypatch.setattr(python_adoption, "select_files", lambda *_args, **_kwargs: inventory)
    monkeypatch.setattr(toolchain_config, "shared_rust_channel", lambda: "1.98.0")


@pytest.fixture
def helper_project(consumer, monkeypatch):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes().replace(b"inherit-python = true", b'inherit-rust=true\ninherit-rust-msrv=true\nrust-msrv-projects=["helper"]'))
    _write_rust_inputs(
        root,
        monkeypatch,
        {
            "rust-toolchain.toml": b"[toolchain]\nchannel='1.97.0'\n",
            "dependency-sources.toml": b'schema=1\n[projects.helper]\necosystem="cargo"\ndirectory="helper"\n',
            "Cargo.toml": b"[package]\nrust-version='1.97'\n",
            "helper/Cargo.toml": b"[package]\nrust-version='1.97'\n[workspace]\n",
        },
    )
    return consumer


@pytest.mark.parametrize("mirror", ["clippy.toml", ".clippy.toml", "helper/clippy.toml", "helper/.clippy.toml"])
def test_adoption_rejects_non_file_clippy_inputs_before_resolution(helper_project, capsys, mirror):
    root, calls = helper_project
    (root / mirror).mkdir()
    before = snapshot(root)
    assert cli.main(["--root", str(root), "toolchain", "adopt", "--dry-run"]) == 1
    assert f"requires a regular {mirror} without links" in capsys.readouterr().err
    assert not calls and (root / mirror).is_dir() and snapshot(root) == before


@pytest.mark.parametrize("mirror", ["clippy.toml", "helper/.clippy.toml"])
def test_adoption_checks_ignored_clippy_settings(helper_project, capsys, mirror):
    root, calls = helper_project
    path = root / mirror
    path.write_bytes(b"msrv='1.78'\r\n")
    assert mirror not in python_adoption.select_files(root)
    before = snapshot(root)
    command = ["--root", str(root), "toolchain", "adopt", "--apply"]
    assert cli.main(command) == 1
    assert f"{mirror} msrv='1.78' conflicts with Rust 1.98.0" in capsys.readouterr().err
    assert not calls and snapshot(root) == before

    aligned = b"msrv='1.98' # local\r\n"
    path.write_bytes(aligned)
    assert cli.main(command) == 0
    assert path.read_bytes() == aligned
    assert b"rust-version='1.98.0'" in (root / "helper/Cargo.toml").read_bytes()


@pytest.mark.parametrize(
    "name, phase",
    [
        ("helper/Cargo.toml", "install"),
        ("helper/Cargo.toml", "stage"),
        ("helper/.clippy.toml", "install"),
        ("clippy.toml", "install"),
        ("new.py", "install"),
    ],
)
def test_adoption_preserves_edits_before_publication(helper_project, monkeypatch, capsys, name, phase):
    root, calls = helper_project
    (root / ".venv").mkdir()
    (root / ".venv/pyvenv.cfg").write_bytes(b"previous interpreter\n")
    (root / "clippy.toml").write_bytes(b"msrv='1.98'\n")
    inventory = python_adoption.select_files(root)
    assert "clippy.toml" not in inventory and "helper/.clippy.toml" not in inventory
    before = snapshot(root)
    edit = before.get(name, b"") + b"# local change\r\n"

    def edit_input():
        (root / name).write_bytes(edit)
        if name == "new.py":
            monkeypatch.setattr(python_adoption, "select_files", returns((*inventory, name)))

    if phase == "install":
        monkeypatch.setattr(toolchain.Runtime, "sync", lambda _: edit_input())
    else:
        stage = files._stage_writes

        def stage_then_edit(writes):
            result = stage(writes)
            edit_input()
            return result

        monkeypatch.setattr(files, "_stage_writes", stage_then_edit)

    assert cli.main(["--root", str(root), "toolchain", "adopt", "--apply"]) == 1
    expected = "source inventory changed" if name == "new.py" else f"{name}: source changed"
    assert expected in capsys.readouterr().err
    assert snapshot(root) == {**before, name: edit}
    assert all(cwd != root for _, _, cwd, _ in calls)


def test_secondary_msrv_adoption_and_rollback(consumer, monkeypatch, capsys):
    root, _ = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(
        manifest.read_bytes().replace(
            b"inherit-python = true", b'inherit-python = true\r\ninherit-rust=true\r\ninherit-rust-msrv=true\r\nrust-msrv-projects=["diagnostic","member"]'
        )
    )
    sources = {
        "dependency-sources.toml": (
            b'schema=1\n[projects.root]\necosystem="cargo"\n'
            b'[projects.diagnostic]\necosystem="cargo"\ndirectory="tools/diagnostic"\ncargo-owner="root"\n'
            b'[projects.member]\necosystem="cargo"\ndirectory="member"\n'
            b'[projects.legacy]\necosystem="cargo"\ndirectory="legacy"\ncargo-owner="root"\n'
        ),
        "rust-toolchain.toml": b"[toolchain]\nchannel='1.97.0'\n",
        "Cargo.toml": b"[package]\nrust-version.workspace=true\n[workspace]\nmembers=['member']\n[workspace.package]\nrust-version='1.78' # minimum\n",
        "member/Cargo.toml": b"[package]\nrust-version.workspace = true # inherited\n",
        "tools/diagnostic/Cargo.toml": b'[package]\r\nrust-version = "1.78" # keep\r\n[workspace]\r\n',
        "tools/diagnostic/clippy.toml": b"too-many-arguments-threshold = 8\n",
        "legacy/Cargo.toml": b"[package]\nrust-version='1.70'\n[workspace]\n",
    }
    _write_rust_inputs(root, monkeypatch, sources)
    command = ["--root", str(root), "toolchain", "adopt"]
    before = snapshot(root)
    assert cli.main([*command, "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert preview.count("Would update: Cargo.toml") == 1
    assert "Would update: tools/diagnostic/Cargo.toml" in preview
    assert '+rust-version = "1.98.0" # keep' in preview
    assert "Would update: legacy/" not in preview and "Would update: member/" not in preview
    assert snapshot(root) == before
    expected = {name: data.replace(b"1.78", b"1.98.0").replace(b"1.97.0", b"1.98.0") for name, data in sources.items()}
    sync = python_adoption._sync

    def fail_after_publication(uv, cwd, *args, **kwargs):
        if cwd == root:
            assert {name: (root / name).read_bytes() for name in sources} == expected
            raise ValueError("failed environment sync")
        return sync(uv, cwd, *args, **kwargs)

    with monkeypatch.context() as failure:
        failure.setattr(python_adoption, "_sync", fail_after_publication)
        assert cli.main([*command, "--apply"]) == 1
        assert "failed environment sync" in capsys.readouterr().err
    assert snapshot(root) == before
    assert cli.main([*command, "--apply"]) == 0
    assert {name: (root / name).read_bytes() for name in sources} == expected
    assert cli.main([*command, "--dry-run"]) == 0
    assert "Would update" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "settings, expected",
    [
        ('rust-msrv-projects=["helper"]', "requires inherit-rust-msrv"),
        ('inherit-rust-msrv=true\nrust-msrv-projects=["helper","helper"]', "distinct, nonempty project names"),
        ('inherit-rust-msrv=true\nrust-msrv-projects=[" "]', "distinct, nonempty project names"),
        ('inherit-rust-msrv=true\nrust-msrv-projects=["helper"]', "requires a tracked dependency-sources.toml"),
    ],
)
def test_secondary_msrv_requires_opt_in_and_declared_projects(consumer, monkeypatch, capsys, settings, expected):
    root, calls = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(manifest.read_bytes().replace(b"inherit-python = true", f"inherit-rust=true\n{settings}".encode()))
    _write_rust_inputs(root, monkeypatch, {"rust-toolchain.toml": b"[toolchain]\nchannel='1.97.0'\n"})
    before = snapshot(root)
    assert cli.main(["--root", str(root), "toolchain", "adopt", "--apply"]) == 1
    assert expected in capsys.readouterr().err
    assert not calls and snapshot(root) == before


@pytest.mark.parametrize(
    "project, expected",
    [
        ("absent", "secondary Cargo project"),
        ("python", "secondary Cargo project"),
        ("root", "secondary Cargo project"),
        ("missing", "missing/Cargo.toml"),
        ("member", "workspace.package.rust-version"),
        ("helper", "helper/clippy.toml msrv"),
        ("invalid", "invalid/.clippy.toml msrv must be a string"),
    ],
)
def test_invalid_msrv_selection_and_clippy_conflict_fail_before_resolution(consumer, monkeypatch, capsys, project, expected):
    root, calls = consumer
    manifest = root / "pyproject.toml"
    manifest.write_bytes(
        manifest.read_bytes().replace(b"inherit-python = true", f'inherit-rust=true\ninherit-rust-msrv=true\nrust-msrv-projects=["{project}"]'.encode())
    )
    sources = {
        "dependency-sources.toml": (
            b'schema=1\n[projects.root]\necosystem="cargo"\n[projects.python]\necosystem="python"\n'
            b'[projects.member]\necosystem="cargo"\ndirectory="member"\n'
            b'[projects.missing]\necosystem="cargo"\ndirectory="missing"\n'
            b'[projects.helper]\necosystem="cargo"\ndirectory="helper"\n'
            b'[projects.invalid]\necosystem="cargo"\ndirectory="invalid"\n'
        ),
        "rust-toolchain.toml": b"[toolchain]\nchannel='1.97.0'\n",
        "Cargo.toml": b"[package]\nrust-version='1.97'\n[workspace]\nmembers=['member']\n",
        "member/Cargo.toml": b"[package]\nrust-version.workspace = true\n",
        "helper/Cargo.toml": b"[package]\nrust-version='1.97'\n[workspace]\n",
        "helper/clippy.toml": b"msrv='1.97' # keep\n",
        "invalid/Cargo.toml": b"[package]\nrust-version='1.97'\n[workspace]\n",
        "invalid/.clippy.toml": b"msrv=197\n",
    }
    _write_rust_inputs(root, monkeypatch, sources)
    before = snapshot(root)
    assert cli.main(["--root", str(root), "toolchain", "adopt", "--apply"]) == 1
    assert expected in capsys.readouterr().err
    assert not calls and snapshot(root) == before
