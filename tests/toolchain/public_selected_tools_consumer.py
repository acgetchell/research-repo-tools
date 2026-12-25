"""Selected tool contracts, repeated from isolated wheel and sdist installs."""

import contextlib
import hashlib
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest
import yaml

from research_repo_tools import changelog, cli, config, prebuilt_tools, python_tools, registry, toolchain, toolchain_config
from research_repo_tools.release_assets import GitHubRelease
from research_repo_tools.toolchain_config import RUSTUP_VERSION, BinaryTool, executable

if __name__ == "__main__":
    # Python -I omits the test tree when the workflow runs this file by path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.doubles import Recorder, attribute, raises, returns, substitute, temporary_mapping

if __name__ == "__main__":
    sys.path.pop(0)


TRIM_PROFILES = b'\n[profile.dev]\ntrim-paths = "all"\n\n[profile.release]\ntrim-paths = "all"\n'


def test_profile_insertion_targets_only_the_requested_table():
    from research_repo_tools.toml_source import set_table_string

    decoy = "[package.metadata]\ndev = { debug = false }\n"
    profile = "[profile]\ndev = { debug = true }\n"
    updated = set_table_string(decoy + profile, "profile.dev", "trim-paths", "all")
    assert updated.startswith(decoy)
    assert tomllib.loads(updated)["profile"]["dev"] == {"debug": True, "trim-paths": "all"}
    with pytest.raises(ValueError, match="expected a table"):
        set_table_string("profile.dev = false\n", "profile.dev", "trim-paths", "all")


def test_flat_table_edits_treat_dots_as_part_of_the_table_name():
    from research_repo_tools.toml_source import replace_flat_table_string

    text = '["a.b"]\r\nversion = "old" # keep this\r\n'
    assert replace_flat_table_string(text, "a.b", "version", "new") == text.replace('"old"', '"new"')


@pytest.mark.parametrize(
    "source",
    [
        b"profile.dev.debug = false\r\nprofile.release = { lto = true } # optimizer\r\n",
        b"[profile]\r\ndev.debug = false\r\nrelease = { lto = true } # optimizer\r\n",
        b"profile = { dev = { debug = false }, release.lto = true } # optimizer\r\n",
    ],
)
def test_profile_defaults_preserve_dotted_and_inline_options(source):
    cargo = source + b"[package.metadata]\r\nscore=nan\r\nprofile.dev.debug=true\r\n"
    originals = {"rust-toolchain.toml": b"[toolchain]\nchannel='1.101.0'\n", "Cargo.toml": cargo}
    changes = toolchain_config.rust_adoption_changes(originals, "1.101.0", inherit_msrv=False)
    updated = changes["Cargo.toml"]
    assert b"# optimizer\r\n" in updated and updated.endswith(cargo[len(source) :])
    assert b"\n" not in updated.replace(b"\r\n", b"")
    assert tomllib.loads(updated.decode())["profile"] == {"dev": {"debug": False, "trim-paths": "all"}, "release": {"lto": True, "trim-paths": "all"}}
    assert toolchain_config.rust_adoption_changes(originals | changes, "1.101.0", inherit_msrv=False) == {}


@pytest.mark.parametrize(
    ("cargo", "message"),
    [
        (b"[package]\nrust-version='1.101.0-beta'\n", "invalid Cargo rust-version"),
        (b"[profile]\ndev=false\n", "profile.dev must be a table"),
        (b"[profile.release]\ntrim-paths=true\n", "profile.release.trim-paths must be a string"),
    ],
)
def test_rust_adoption_rejects_malformed_profile_settings(cargo, message):
    originals = {"rust-toolchain.toml": b"[toolchain]\nchannel='1.101.0'\n", "Cargo.toml": cargo}
    with pytest.raises(ValueError, match=message):
        toolchain_config.rust_adoption_changes(originals, "1.101.0", inherit_msrv=False)


def test_profile_defaults_check_both_root_minimums_and_the_supplier():
    cargo = b"[package]\nrust-version='1.101'\n[workspace.package]\nrust-version='1.100.1'\n"
    inputs = {"rust-toolchain.toml": b"[toolchain]\nchannel='1.101.0'\n", "Cargo.toml": cargo}
    with pytest.raises(ValueError, match=r"workspace\.package\.rust-version=.*1\.100\.1"):
        toolchain_config.rust_adoption_changes(inputs, "1.101.0", inherit_msrv=False)
    with pytest.raises(ValueError, match="supplier with Rust 1.101"):
        toolchain_config.rust_adoption_changes(inputs, "1.100.1", inherit_msrv=True)
    compatible = cargo.replace(b"1.100.1", b"1.101.0")
    changes = toolchain_config.rust_adoption_changes(inputs | {"Cargo.toml": compatible}, "1.101.0", inherit_msrv=False)
    assert changes == {"Cargo.toml": compatible + TRIM_PROFILES}


def test_inherited_root_msrv_updates_only_the_workspace_owner():
    cargo = (
        b"[package]\nrust-version.workspace=true\n[package.metadata]\nrust-version='1.78'\nscore=nan\n"
        b"[workspace.package]\nrust-version='1.78' # shared minimum\n"
    )
    originals = {"rust-toolchain.toml": b"[toolchain]\nchannel='1.101.0'\n", "Cargo.toml": cargo}
    changes = toolchain_config.rust_adoption_changes(originals, "1.101.0", inherit_msrv=True)
    assert changes == {"Cargo.toml": cargo.replace(b"'1.78' # shared", b"'1.101.0' # shared") + TRIM_PROFILES}
    assert toolchain_config.rust_adoption_changes(originals | changes, "1.101.0", inherit_msrv=True) == {}


@pytest.mark.parametrize(
    ("pin", "cargo", "error"),
    [
        (None, b"", "requires a tracked rust-toolchain.toml"),
        (b"[toolchain]\nchannel='1.80.0'", None, "requires a tracked Cargo.toml"),
        (b"[toolchain]\nchannel='1.80.0'", b"[package]\nrust-version.workspace=true", "requires a declared"),
        (b"[toolchain]\nchannel='1.80.0'", b"[workspace.package]\nrust-version=78", "rust-version must be a string"),
    ],
)
def test_msrv_adoption_rejects_missing_or_invalid_owners(pin, cargo, error):
    with pytest.raises(ValueError, match=error):
        toolchain_config.rust_adoption_changes({"rust-toolchain.toml": pin, "Cargo.toml": cargo}, "1.101.0", inherit_msrv=True)


class SelectedTools:
    """Inert installer/process boundary; all selection and verification stays real."""

    def __init__(self, root, *, workflow_manifest=None):
        self.root = root
        self.workflow_manifest = workflow_manifest
        self.plan = toolchain_config.load(config.load(root=root))
        self.runtime = toolchain.Runtime(self.plan)
        self.calls = []
        self.fail = None

    def add(self, path, output):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(output.encode("utf-8"))
        path.chmod(0o700)

    def manager(self, runtime):
        self.add(runtime.rustup, f"rustup {RUSTUP_VERSION}")

    def binary_install(self, tool, host, path, **kwargs):
        assert tool.name == "gitleaks", f"unselected binary installation: {tool.name}"
        assert host == self.runtime.host
        assert "GH_TOKEN" not in kwargs["env"] and "GITHUB_TOKEN" not in kwargs["env"]
        self.calls.append((tool.name, ["install"], kwargs))
        if self.fail == "install":
            raise OSError("inert installation failure")
        self.add(path, f"{tool.version}\n")

    def run(self, command, args, **kwargs):
        self.calls.append((str(command), args, kwargs))
        path = Path(command)
        if kwargs.get("check") is not False:
            assert "GH_TOKEN" not in kwargs["env"] and "GITHUB_TOKEN" not in kwargs["env"]
        if path == self.runtime.rustup:
            if args[:2] == ["toolchain", "install"]:
                assert args == ["toolchain", "install", "1.101.0", "--profile", "minimal", "--no-self-update"]
                for name in ("rustc", "cargo"):
                    self.add(executable(path.parent, name), f"{name} 1.101.0")
                return subprocess.CompletedProcess([], 0, "", "")
            if args[:1] == ["which"]:
                selected = executable(path.parent, args[-1])
                if not selected.exists():
                    raise subprocess.CalledProcessError(1, [command, *args], stderr="not installed")
                return subprocess.CompletedProcess([], 0, str(selected), "")
            if args[:4] == ["run", "1.101.0", "cargo", "install"]:
                assert args[-1] == "zizmor", f"unselected Cargo install: {args}"
                assert "--locked" in args and "=1.23.1" in args
                assert args[args.index("--target-dir") + 1] == str(self.runtime.build_home / self.runtime.host / "1.101.0")
                if self.fail == "install":
                    raise subprocess.CalledProcessError(17, [command, *args], stderr="inert install failure")
                self.add(executable(Path(args[args.index("--root") + 1]) / "bin", "zizmor"), "zizmor 1.23.1")
                return subprocess.CompletedProcess([], 0, "", "")
        if args == ["--version"] or (path == executable(path.parent, "gitleaks") and args == ["version"]):
            assert any(path == executable(path.parent, name) for name in ("rustup", "rustc", "cargo", "zizmor", "gitleaks")), f"unselected probe: {command}"
            return subprocess.CompletedProcess([], 0, "wrong version" if self.fail == "probe" else path.read_text(encoding="utf-8"), "")
        if args[:2] == ["release", "workflow"] and Path(command).stem == "research-repo-tools":
            with temporary_mapping(os.environ, kwargs["env"], clear=True):
                status = cli.main(args)
            return subprocess.CompletedProcess([], status, "", "")
        if path == executable(self.runtime.rustup.parent, "cargo") and args[0] in {"fetch", "package", "publish"}:
            assert "--locked" in args
            assert kwargs["env"]["SDKROOT"] == "native fixture"
            assert kwargs["env"]["CARGO_HOME"] == str(self.runtime.manager / "cargo")
            if self.workflow_manifest is not None:
                manifest = Path(kwargs["cwd"]) / args[args.index("--manifest-path") + 1]
                if args[0] == "fetch":
                    assert manifest.is_file()
                    with (Path(os.environ["RUNNER_TEMP"]) / "fetched.jsonl").open("ab") as stream:
                        stream.write((json.dumps(manifest.relative_to(self.root).as_posix()) + "\n").encode())
                else:
                    assert manifest == self.workflow_manifest
                    assert tomllib.loads(manifest.read_text(encoding="utf-8"))["package"]["name"] == "sample"
                    assert args[args.index("--package") + 1] == "sample"
            if args[0] == "fetch":
                assert kwargs["env"]["CARGO_NET_GIT_FETCH_WITH_CLI"] == "true"
                assert "--package" not in args and "CARGO_REGISTRY_TOKEN" not in kwargs["env"]
                return subprocess.CompletedProcess([], 0, "", "")
            if args[0] == "publish":
                assert args[args.index("--registry") + 1] == "crates-io"
            if "--target-dir" in args:
                assert "CARGO_REGISTRY_TOKEN" not in kwargs["env"]
                target = Path(args[args.index("--target-dir") + 1]) / "package"
                target.mkdir(parents=True, exist_ok=True)
                (target / "sample-1.2.3.crate").write_bytes(b"fixture crate bytes")
            else:
                assert kwargs["env"]["CARGO_REGISTRY_TOKEN"] == "inert oidc token"
                (self.root / "published").write_bytes(b"one inert upload\n")
            return subprocess.CompletedProcess([], 101 if self.fail == "publish" else 0, "", "")
        raise AssertionError(f"unexpected or unrelated command: {command} {args}")

    def patches(self, stack):
        stack.enter_context(attribute(toolchain, "run_safe_command", self.run))
        stack.enter_context(attribute(prebuilt_tools, "run_safe_command", self.run))
        stack.enter_context(attribute(prebuilt_tools, "install", self.binary_install))
        stack.enter_context(attribute(toolchain.Runtime, "_install_rustup", lambda runtime: self.manager(runtime)))
        for name in ("uv_status", "python_status", "shell_status"):
            stack.enter_context(attribute(toolchain.Runtime, name, raises(AssertionError(f"selected operation probed {name}"))))
        stack.enter_context(attribute(python_tools, "check", raises(AssertionError("selected operation checked unrelated Python tools"))))


def catalog(root):
    (root / "pyproject.toml").write_bytes(
        b'[project]\nname="sample"\nversion="1.2.3"\nrequires-python=">=3.15"\n[tool.uv]\nrequired-version="==0.12.19"\n'
        b'[dependency-groups]\ntooling=["research-repo-tools==0.3.0"]\ndev=["pytest==9.0.2"]\n'
        b'[tool.research-repo-tools.toolchain.cargo]\nzizmor="1.23.1"\ntectonic="0.15.0"\ncargo-llvm-cov="0.6.21"\n'
        b'[tool.research-repo-tools.toolchain.binaries]\ngitleaks="8.30.1"\nosv-scanner="2.6.0"\n'
    )
    (root / ".python-version").write_bytes(b"3.15\r\n")
    (root / "rust-toolchain.toml").write_bytes(
        b'[toolchain]\nchannel="1.101.0"\nprofile="default"\ncomponents=["llvm-tools-preview"]\ntargets=["wasm32-unknown-unknown"]\n'
    )
    (root / "uv.lock").write_bytes(b'version = 1\r\n[[package]]\r\nname="sample"\r\nversion="1.2.3"\r\nsource={editable="."}\r\n')


class TestSelectedTools:
    @pytest.fixture(autouse=True)
    def prepare_selected_tools(self, resources):
        directory = resources.enter_context(tempfile.TemporaryDirectory(prefix="selected tools café "))
        self.root = Path(directory).resolve()
        catalog(self.root)
        self.before = {p: p.read_bytes() for p in self.root.iterdir()}
        resources.enter_context(
            temporary_mapping(
                os.environ,
                {
                    "RESEARCH_REPO_TOOLS_HOME": str(self.root / "managed home"),
                    "RESEARCH_REPO_TOOLS_CARGO_BUILD_HOME": str(self.root / "build cache"),
                    "GH_TOKEN": "inert lookup token",
                    "GITHUB_TOKEN": "inert token",
                    "SDKROOT": "native fixture",
                    "CARGO_REGISTRY_TOKEN": "inert oidc token",
                },
            )
        )
        self.tools = SelectedTools(self.root)
        stack = resources.enter_context(contextlib.ExitStack())
        self.tools.patches(stack)

    def invoke(self, action, selected, *args):
        options = [part for name in selected for part in ("--tool", name)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return cli.main(["--root", str(self.root), "toolchain", action, *options, *args])

    def test_cli_cargo_binary_and_multiple_selections_share_checked_environment(self, subtests, monkeypatch):
        monkeypatch.delenv("CARGO_NET_GIT_FETCH_WITH_CLI", raising=False)
        for names in (("gitleaks",), ("zizmor",), ("cargo",), ("zizmor", "gitleaks")):
            with subtests.test(names=names):
                self.tools.calls.clear()
                assert self.invoke("sync", names) == 0
                assert self.invoke("check", names, "--json") == 0
                target = self.root / "command file"
                target.write_bytes(b"PREVIOUS=value\n")
                assert self.invoke("export", names, "--file", target.name) == 0
                payload = target.read_bytes()
                assert b"\r" not in payload
                assert payload.startswith(b"PREVIOUS=value\nRESEARCH_REPO_TOOLS_HOME=")
                exported = dict(line.split("=", 1) for line in payload.decode("utf-8").splitlines())
                assert "UV_PYTHON_INSTALL_DIR" not in exported
                assert "GITHUB_TOKEN" not in exported
                assert ("RUSTUP_TOOLCHAIN" in exported) == (names != ("gitleaks",))
                assert exported.get("CARGO_NET_GIT_FETCH_WITH_CLI") == (None if names == ("gitleaks",) else "true")
                assert "tectonic" not in exported["PATH"]
                assert "osv-scanner" not in exported["PATH"]
                executable_name = "gitleaks" if "gitleaks" in names else "zizmor" if "zizmor" in names else "cargo"
                assert self.invoke("run", names, "--", executable_name, "version" if executable_name == "gitleaks" else "--version") == 0
                assert self.tools.calls[-1][2]["env"].get("CARGO_NET_GIT_FETCH_WITH_CLI") == exported.get("CARGO_NET_GIT_FETCH_WITH_CLI")
                if names == ("gitleaks",):
                    assert not any("rustup" in command for command, _, _ in self.tools.calls)
                self.tools.calls.clear()
                assert self.invoke("sync", names) == 0
                assert not any("install" in args for _, args, _ in self.tools.calls)
        assert {path: path.read_bytes() for path in self.before} == self.before
        assert not (self.root / ".venv").exists()

    def test_managed_cargo_respects_explicit_transport_without_changing_parent(self, monkeypatch):
        runtime = toolchain.Runtime(self.tools.plan, tools=["cargo"])
        monkeypatch.delenv("CARGO_NET_GIT_FETCH_WITH_CLI", raising=False)
        assert runtime.setup_environment()["CARGO_NET_GIT_FETCH_WITH_CLI"] == "true"
        assert "CARGO_NET_GIT_FETCH_WITH_CLI" not in os.environ
        monkeypatch.setenv("CARGO_NET_GIT_FETCH_WITH_CLI", "false")
        assert runtime.environment()["CARGO_NET_GIT_FETCH_WITH_CLI"] == "false"

    def test_api_binary_and_multiple_selections_freeze_names_and_export_verified_paths(self, subtests):
        for names, expected in ((("gitleaks",), ["gitleaks"]), (("zizmor", "gitleaks"), ["rustup", "rustc", "cargo", "zizmor", "gitleaks"])):
            with subtests.test(names=names):
                selected = list(names)
                runtime = toolchain.Runtime(self.tools.plan, tools=selected)
                selected.clear()
                runtime.sync()
                assert Counter([(status.name, status.ok) for status in runtime.inspect()]) == Counter([(name, True) for name in expected])
                output = self.root / "api export"
                runtime.export_environment(output)
                assert str(runtime.binary_path(runtime.plan.binaries[0]).parent) in runtime.environment()["PATH"].split(os.pathsep)
                assert "osv-scanner" not in output.read_text(encoding="utf-8")
                output.unlink()

    def test_cli_json_reports_only_selection_and_required_rust_tools(self, subtests):
        for name, expected in (("gitleaks", {"gitleaks"}), ("zizmor", {"rustup", "rustc", "cargo", "zizmor"})):
            with subtests.test(name=name):
                assert self.invoke("sync", [name]) == 0
                with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr:
                    assert cli.main(["--root", str(self.root), "toolchain", "check", "--tool", name, "--json"]) == 0
                statuses = json.loads(stdout.getvalue())
                assert {status["name"] for status in statuses} == expected
                assert len(statuses) == len(expected)
                assert stderr.getvalue() == ""
                for status in statuses:
                    assert set(status) == {"name", "required", "actual", "path", "ok"}
                    assert status["ok"] is True
                    assert Path(status["path"]).is_absolute()
                    assert Path(status["path"]).is_file()

    def test_inherited_channel_drift_is_reported_only_for_rust_selections(self, subtests):
        with (self.root / "pyproject.toml").open("ab") as manifest:
            manifest.write(b"\n[tool.research-repo-tools.toolchain]\ninherit-rust=true\n")
        for name, status in (("gitleaks", 0), ("cargo", 1)):
            with subtests.test(name=name), attribute(toolchain_config, "shared_rust_channel", returns("1.101.1")):
                assert self.invoke("sync", [name]) == 0
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    assert cli.main(["--root", str(self.root), "toolchain", "check", "--tool", name, "--json"]) == status
                failed = [(row["name"], row["required"], row["actual"]) for row in json.loads(out.getvalue()) if not row["ok"]]
                assert failed == ([("rust-toolchain.toml", "1.101.1", "1.101.0")] if name == "cargo" else [])

    def test_profile_drift_requires_rust_inheritance_and_a_rust_selection(self):
        cargo = self.root / "Cargo.toml"
        original = b'[workspace]\n[profile.dev]\ntrim-paths="object"\n'
        cargo.write_bytes(original)
        assert self.invoke("sync", ["cargo", "gitleaks"]) == 0
        args = ["--root", str(self.root), "toolchain", "check", "--json", "--tool"]
        assert cli.main([*args, "cargo"]) == 0
        with (self.root / "pyproject.toml").open("ab") as manifest:
            manifest.write(b"\n[tool.research-repo-tools.toolchain]\ninherit-rust=true\n")
        with attribute(toolchain_config, "shared_rust_channel", returns("1.101.0")):
            assert cli.main([*args, "gitleaks"]) == 0
            with contextlib.redirect_stdout(io.StringIO()) as out:
                assert cli.main([*args, "cargo"]) == 1
            failed = [row for row in json.loads(out.getvalue()) if not row["ok"]]
            assert [(row["name"], row["required"], row["actual"]) for row in failed] == [
                ("Cargo.toml profile.dev.trim-paths", "all", "object"),
                ("Cargo.toml profile.release.trim-paths", "all", "missing"),
            ]
            assert cargo.read_bytes() == original
            cargo.write_bytes(b"[workspace]\n" + TRIM_PROFILES)
            assert cli.main([*args, "cargo"]) == 0
            cargo.unlink()
            assert cli.main([*args, "cargo"]) == 0
            cargo.mkdir()
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                assert cli.main([*args, "cargo"]) == 1
            assert "regular Cargo.toml" in errors.getvalue()

    @pytest.mark.parametrize("owner", ["package", "workspace.package"])
    def test_retained_minimum_blocks_adoption_and_profile_drift(self, owner):
        with (self.root / "pyproject.toml").open("ab") as manifest:
            manifest.write(b"\n[tool.research-repo-tools.toolchain]\ninherit-rust=true\n")
        assert self.invoke("sync", ["cargo"]) == 0
        args = ["--root", str(self.root), "toolchain", "check", "--tool", "cargo", "--json"]
        original = f'[{owner}]\nrust-version="1.100.1"\n'.encode()
        cargo = self.root / "Cargo.toml"
        cargo.write_bytes(original)
        inputs = {"rust-toolchain.toml": (self.root / "rust-toolchain.toml").read_bytes(), "Cargo.toml": original}
        with pytest.raises(ValueError, match="1.101.*inherit-rust-msrv = true"):
            toolchain_config.rust_adoption_changes(inputs, "1.101.0", inherit_msrv=False)
        with attribute(toolchain_config, "shared_rust_channel", returns("1.101.0")), contextlib.redirect_stdout(io.StringIO()) as out:
            assert cli.main(args) == 1
        failed = [row for row in json.loads(out.getvalue()) if not row["ok"]]
        assert [(row["name"], row["actual"]) for row in failed] == [(f"Cargo.toml {owner}.rust-version", "1.100.1")]
        assert "1.101" in failed[0]["required"] and "inherit-rust-msrv = true" in failed[0]["required"]
        assert cargo.read_bytes() == original
        changes = toolchain_config.rust_adoption_changes(inputs, "1.101.0", inherit_msrv=True)
        assert changes["Cargo.toml"] == original.replace(b"1.100.1", b"1.101.0") + TRIM_PROFILES

    def test_msrv_drift_with_an_aligned_compiler(self):
        with (self.root / "pyproject.toml").open("ab") as manifest:
            manifest.write(b"\n[tool.research-repo-tools.toolchain]\ninherit-rust=true\ninherit-rust-msrv=true\n")
        cargo = self.root / "Cargo.toml"
        assert self.invoke("sync", ["cargo"]) == 0
        args = ["--root", str(self.root), "toolchain", "check", "--tool", "cargo", "--json"]
        with attribute(toolchain_config, "shared_rust_channel", returns("1.101.0")):
            cargo.write_bytes(b'[package]\nrust-version="1.78"\n' + TRIM_PROFILES)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                assert cli.main(args) == 1
            failed = [row for row in json.loads(out.getvalue()) if not row["ok"]]
            assert [(row["name"], row["required"], row["actual"]) for row in failed] == [("Cargo.toml package.rust-version", "1.101.0", "1.78")]
            cargo.write_bytes(b'[package]\nrust-version="1.101.0"\n' + TRIM_PROFILES)
            assert cli.main(args) == 0

    def test_selected_secondary_msrv_and_clippy_drift(self):
        with (self.root / "pyproject.toml").open("ab") as manifest:
            manifest.write(b'\n[tool.research-repo-tools.toolchain]\ninherit-rust=true\ninherit-rust-msrv=true\nrust-msrv-projects=["helper"]\n')
        (self.root / "dependency-sources.toml").write_bytes(b'schema=1\n[projects.helper]\necosystem="cargo"\ndirectory="tools/check"\n')
        (self.root / "Cargo.toml").write_bytes(b'[package]\nrust-version="1.101.0"\n' + TRIM_PROFILES)
        cargo = self.root / "tools/check/Cargo.toml"
        cargo.parent.mkdir(parents=True)
        cargo.write_bytes(b'[package]\nrust-version="1.78"\n')
        (self.root / ".clippy.toml").write_bytes(b'msrv="1.77" # explicit\n')
        assert self.invoke("sync", ["cargo"]) == 0
        args = ["--root", str(self.root), "toolchain", "check", "--tool", "cargo", "--json"]
        with attribute(toolchain_config, "shared_rust_channel", returns("1.101.0")):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                assert cli.main(args) == 1
            assert {(row["name"], row["actual"]) for row in json.loads(out.getvalue()) if not row["ok"]} == {
                ("tools/check/Cargo.toml package.rust-version", "1.78"),
                (".clippy.toml msrv", "1.77"),
            }
            cargo.write_bytes(b'[package]\nrust-version="1.101.0"\n')
            (self.root / ".clippy.toml").write_bytes(b'msrv="1.101"\n')
            assert cli.main(args) == 0
            cargo.with_name("clippy.toml").mkdir()
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                assert cli.main(args) == 1
            assert "requires a regular tools/check/clippy.toml" in errors.getvalue()

    def test_api_selection_and_run_preserve_native_environment_exit_and_credentials(self, subtests):
        runtime = toolchain.Runtime(self.tools.plan, tools=["cargo"])
        runtime.sync()
        assert Counter([(status.name, status.ok) for status in runtime.inspect()]) == Counter([("rustup", True), ("rustc", True), ("cargo", True)])
        assert runtime.plan.rust == toolchain_config.RustToolchain("1.101.0", (), (), "minimal")
        self.tools.fail = "publish"
        for command in (["cargo", "publish", "--locked", "--registry", "crates-io"], ("--", "cargo", "publish", "--locked", "--registry", "crates-io")):
            with subtests.test(command=command):
                assert toolchain.run_command(runtime, command) == 101
        run = self.tools.calls[-1]
        assert run[2]["env"]["GH_TOKEN"] == "inert lookup token"
        assert run[2]["env"]["CARGO_REGISTRY_TOKEN"] == "inert oidc token"
        assert not run[2]["check"]
        assert run[2]["timeout"] is None

    def test_command_vector_is_validated_before_managed_tool_probes(self, subtests):
        runtime = toolchain.Runtime(self.tools.plan, tools=["cargo"])
        with attribute(runtime, "inspect", Recorder()) as inspect:
            for command in (["cargo", "deny"], ("cargo", "deny"), ("--", "cargo", "upgrade")):
                with subtests.test(command=command), pytest.raises(ValueError, match="requires an exact"):
                    toolchain.run_command(runtime, command)
            with pytest.raises(TypeError, match="sequence of individual arguments"):
                toolchain.run_command(runtime, "cargo")
            with pytest.raises(TypeError, match="without NUL"):
                toolchain.run_command(runtime, ("cargo", "bad\0arg"))
            assert not inspect.calls

    def test_api_sync_and_export_preserve_unicode_paths_with_ascii_diagnostics(self, subtests):
        runtime = toolchain.Runtime(self.tools.plan, tools=["zizmor", "gitleaks"])
        output = self.root / "unicode export"
        for action in ("sync", "export"):
            if action == "export":
                runtime.sync()
            with subtests.test(action=action), io.BytesIO() as buffer:
                with io.TextIOWrapper(buffer, encoding="ascii", errors="strict", newline="\n") as stream, contextlib.redirect_stderr(stream):
                    if action == "sync":
                        runtime.sync()
                    else:
                        runtime.export_environment(output)
                        assert str(self.root).encode("utf-8") in output.read_bytes()
                        assert str(self.root).encode("ascii", errors="backslashreplace") not in output.read_bytes()
                    assert stream.errors == "strict"
                    stream.flush()
                    assert str(self.root).encode("ascii", errors="backslashreplace") in buffer.getvalue()
        assert Counter([(status.name, status.ok) for status in runtime.inspect()]) == Counter(
            [(name, True) for name in ("rustup", "rustc", "cargo", "zizmor", "gitleaks")]
        )

    def test_selected_cli_keeps_python_declarations_without_probing_inherited_tools(self):
        manifest = self.root / "pyproject.toml"
        text = manifest.read_text(encoding="utf-8").replace('dev=["pytest==9.0.2"]', 'dev=[{include-group="tooling"}]')
        text = python_tools.adopt_manifest(text).replace(
            "[tool.research-repo-tools.toolchain.cargo]",
            "[tool.research-repo-tools.toolchain]\ninherit-python-tools=true\n[tool.research-repo-tools.toolchain.cargo]",
        )
        manifest.write_text(text, encoding="utf-8", newline="\n")
        assert self.invoke("sync", ["gitleaks"]) == 0
        assert self.invoke("check", ["gitleaks"]) == 0
        assert self.invoke("export", ["gitleaks"], "--file", "inherited output") == 0
        assert self.invoke("run", ["gitleaks"], "--", "gitleaks", "version") == 0

    def test_invalid_selections_reject_before_discovery_or_effects(self, subtests):
        for names in ([], "zizmor", [""], ["zizmor", "zizmor"], ["unknown"], ["cargo-upgrade"], ["zizmor", "missing"], [None], {"zizmor"}, iter(())):
            with subtests.test(names=names), attribute(toolchain, "host_target", raises(AssertionError("discovery before validation"))):
                with pytest.raises(ValueError):
                    toolchain.Runtime(self.tools.plan, tools=names)  # ty: ignore[invalid-argument-type]
        cargo = self.tools.plan.cargo
        for plan, names in (
            (replace(self.tools.plan, binaries=(BinaryTool("zizmor", "1.0.0"),)), ["zizmor"]),
            (replace(self.tools.plan, cargo=(*cargo, cargo[-1])), [cargo[-1].package]),
            (replace(self.tools.plan, rust=None), ["cargo"]),
            (replace(self.tools.plan, rust=None), ["zizmor"]),
        ):
            with subtests.test(names=names), pytest.raises(ValueError):
                toolchain.Runtime(plan, tools=names)
        assert self.tools.calls == []
        assert not self.tools.runtime.base.exists()
        assert self.invoke("sync", ["gitleaks", "missing"]) == 1
        assert not self.tools.runtime.base.exists()

    def test_failed_install_probe_or_export_never_emits_unverified_environment(self, subtests):
        output = self.root / "export output"
        output.write_bytes(b"RETAINED=yes\r\n")
        for name in ("zizmor", "gitleaks"):
            with subtests.test(name=name):
                self.tools.fail = "install"
                assert self.invoke("sync", [name]) == 1
                assert self.invoke("export", [name], "--file", str(output)) == 1
                assert output.read_bytes() == b"RETAINED=yes\r\n"
                self.tools.fail = None
                assert self.invoke("sync", [name]) == 0
                self.tools.fail = "probe"
                assert self.invoke("export", [name], "--file", str(output)) == 1
                assert output.read_bytes() == b"RETAINED=yes\r\n"
        self.tools.fail = None
        with temporary_mapping(os.environ, {"PATH": os.environ["PATH"] + "\nunsafe=value"}):
            assert self.invoke("export", ["gitleaks"], "--file", str(output)) == 1
        assert output.read_bytes() == b"RETAINED=yes\r\n"
        directory = self.root / "directory"
        directory.mkdir()
        assert self.invoke("export", ["gitleaks"], "--file", str(directory)) == 1


def cargo_workflow_fixture(arguments):
    """Run the real installed CLI; bootstrap and provider transports are inert."""
    root = Path.cwd()
    with (root / "calls.jsonl").open("ab") as stream:
        stream.write((json.dumps(arguments) + "\n").encode("utf-8"))
    if arguments[:1] == ["sync"]:
        assert arguments == ["sync", "--locked", "--managed-python", "--only-group", "tooling"]
        return
    runner = Path(os.environ["RUNNER_TEMP"])
    bundle = runner / "runtime-bundle"
    destination = runner / "release-tools"
    if arguments == ["--version"]:
        print("uv 0.13.12")
        return
    if arguments[:6] == ["run", "--locked", "--no-sync", "research-repo-tools", "release", "runtime"]:
        if arguments[6] == "record":
            assert arguments[7:] == ["--consumer", "--project", ".", "--output", bundle.as_posix()]
            bundle.mkdir()
            package = {"name": "fixture", "version": "1", "sha256": "a" * 64}
            abi = "cpython-315t-x86_64-linux-gnu" if os.environ["FIXTURE_RUNTIME_PYTHON"].endswith("t") else "cpython-315-x86_64-linux-gnu"
            (bundle / "runtime.json").write_bytes(json.dumps({"context": {"python": "3.15.1", "abi": abi}, "packages": [package]}).encode())
            (bundle / "requirements.txt").write_bytes(b"fixture==1 --hash=sha256:" + b"a" * 64 + b"\n")
        else:
            assert arguments[6:] == [
                "install",
                "--policy",
                (bundle / "runtime.json").as_posix(),
                "--sha256",
                hashlib.sha256((bundle / "runtime.json").read_bytes()).hexdigest(),
                "--directory",
                (runner / "test-runtime").as_posix(),
            ]
        return
    if arguments[:1] == ["venv"]:
        assert arguments == ["venv", "--no-config", "--managed-python", "--python", os.environ["FIXTURE_RUNTIME_PYTHON"], destination.as_posix()]
        (destination / "bin").mkdir(parents=True)
        return
    if arguments[:2] == ["pip", "sync"]:
        assert arguments[2:] == [
            "--offline",
            "--no-config",
            "--no-cache",
            "--no-index",
            "--no-build",
            "--require-hashes",
            "--strict",
            "--link-mode",
            "copy",
            "--find-links",
            bundle.as_posix(),
            "--python",
            (destination / "bin/python").as_posix(),
            (bundle / "requirements.txt").as_posix(),
        ]
        assert (bundle / "requirements.txt").read_bytes() == b"fixture==1 --hash=sha256:" + b"a" * 64 + b"\n"
        launcher = destination / "bin/research-repo-tools"
        launcher.write_bytes(b'#!/bin/sh\nexec "$FIXTURE_PYTHON" -I -X utf8 "$FIXTURE_SCRIPT" --cargo-workflow-fixture direct "$@"\n')
        launcher.chmod(0o700)
        verifier = destination / "bin/python"
        verifier.write_bytes(b'#!/bin/sh\ntest "$1 $2 $3 $4 $5 $6 $7" = "-I -B -m research_repo_tools release runtime verify"\n')
        verifier.chmod(0o700)
        return
    if arguments[:1] == ["direct"]:
        request = arguments[1:]
    else:
        assert arguments[:4] == ["run", "--locked", "--no-sync", "research-repo-tools"]
        request = arguments[4:]
    fixture = SelectedTools(root, workflow_manifest=root / os.environ["FIXTURE_CARGO_MANIFEST"])
    fixture.fail = "publish" if os.environ.get("FIXTURE_UPLOAD_TIMEOUT", "") else None
    sha = "a" * 40
    retained_crate = b"fixture crate bytes"
    checksum = hashlib.sha256(retained_crate).hexdigest()
    release = GitHubRelease(
        "example/package",
        "v1.2.3",
        91,
        False,
        True,
        False,
        (("sample-1.2.3.crate", 15, len(retained_crate), checksum),),
        asset_states=((15, "uploaded"),),
    )
    remote = {
        "": {"full_name": "example/package", "default_branch": "main"},
        "branches/main": {"name": "main", "protected": True},
        f"compare/{sha}...main": {"status": "identical"},
        f"commits/{sha}/check-runs?filter=latest&per_page=100": [
            {
                "total_count": 1,
                "check_runs": [{"id": 7, "name": "native", "app": {"id": 15368}, "head_sha": sha, "status": "completed", "conclusion": "success"}],
            }
        ],
    }

    def registry_read(url):
        assert url == "https://crates.io/api/v1/crates/sample/1.2.3"
        if (root / "published").exists():
            return {"version": {"crate": "sample", "num": "1.2.3", "yanked": False, "checksum": checksum}}
        return registry._NOT_FOUND

    def check_dependencies(*args, **kwargs):
        assert not (root / "published").exists(), "post-upload recovery rescanned dependencies"
        return ()

    with contextlib.ExitStack() as stack:
        fixture.patches(stack)
        # Bootstrap is inert here. Installed dependency provenance has its own
        # consumer suite; this fixture owns shell composition and tool selection.
        stack.enter_context(substitute("research_repo_tools.dependency_provenance.check_release_dependencies", check_dependencies))
        stack.enter_context(substitute("research_repo_tools.release_publishing.run_git_command", returns(subprocess.CompletedProcess([], 0, sha, ""))))
        workflow_file = root / "tooling/release-workflow.toml"
        policy = workflow_file.read_bytes() if workflow_file.is_file() else None
        stack.enter_context(substitute("research_repo_tools.release_workflow._released_workflow_policy", returns(policy)))
        stack.enter_context(substitute("research_repo_tools.release_publishing.require_release_checkout", returns(None)))
        stack.enter_context(substitute("research_repo_tools.release_publishing._remote_commit", returns(sha)))
        stack.enter_context(substitute("research_repo_tools.release_publishing._api", lambda root, repo, endpoint, **kw: remote[endpoint]))
        stack.enter_context(substitute("research_repo_tools.release_publishing.lookup_release", returns(release)))
        stack.enter_context(attribute(registry, "_json", registry_read))
        stack.enter_context(substitute("research_repo_tools.release_assets._release_by_id", returns(release)))
        stack.enter_context(substitute("research_repo_tools.release_assets._remote_commit", returns(sha)))
        # The installed published-event suite exercises workflow, jobs, artifact,
        # receipt and their races. This suite exercises the runner commands.
        stack.enter_context(substitute("research_repo_tools.registry_dispatch._receive_event", returns(({}, lambda: None))))
        stack.enter_context(substitute("research_repo_tools.registry_dispatch._native_files", returns({"sample-1.2.3.crate": retained_crate})))
        stack.enter_context(substitute("research_repo_tools.dependency_builds.prepare_dependency_builds", returns(())))
        sys.argv = ["research_repo_tools", *request]
        runpy.run_module("research_repo_tools", run_name="__main__")


def cargo_workflow_project(root, layout):
    """Write the checkout and signed evidence policy used by the workflow shell fixture."""
    catalog(root)
    with (root / "pyproject.toml").open("ab") as stream:
        stream.write(
            b'\n[tool.research-repo-tools.publishing]\nregistry="crates-io"\npackage="sample"\nrepository="example/package"\n'
            b'required-checks=[{name="native", app-id=15368}]\n'
        )
    crate = root if layout == "root" else root / "crates" / "selected crate"
    crate.mkdir(parents=True, exist_ok=True)
    version = 'version="1.2.3"'
    if layout == "workspace":
        (root / "Cargo.toml").write_bytes(b'[workspace]\nmembers=["crates/*"]\ndefault-members=["crates/decoy"]\n[workspace.package]\nversion="1.2.3"\n')
        decoy = root / "crates/decoy"
        decoy.mkdir()
        (decoy / "Cargo.toml").write_bytes(b'[package]\nname="decoy"\nversion.workspace=true\n')
        version = "version.workspace=true"
    (crate / "Cargo.toml").write_bytes(f'[package]\nname="sample"\n{version}\n'.encode())
    if layout != "root":
        project = "." if layout == "workspace" else "crates/selected crate"
        helper = root / "tools/independent helper"
        helper.mkdir(parents=True)
        (helper / "Cargo.toml").write_bytes(b'[package]\nname="helper"\nversion="0.1.0"\n[workspace]\n')
        (root / "dependency-sources.toml").write_bytes(
            f'schema=1\n[projects.release]\necosystem="cargo"\ndirectory="{project}"\n'
            '[projects.helper]\necosystem="cargo"\ndirectory="tools/independent helper"\n'.encode()
        )
    tooling = root / "tooling"
    tooling.mkdir()
    from research_repo_tools.release_evidence import CargoArchivePolicy
    from tests.fixtures.release_evidence import SOURCE, interface_policy

    native = CargoArchivePolicy(
        SOURCE.validation, SOURCE.package, SOURCE.artifact_prefix, SOURCE.signing_job, package_kind="cargo", path_in_vcs=crate.relative_to(root).as_posix()
    )
    policy = interface_policy(tooling, native)
    if layout == "workspace":
        (tooling / "release-workflow.toml").write_bytes(b'schema=1\nnative-policy="tooling/evidence.toml"\n')
    else:
        policy.rename(tooling / "release-evidence.toml")
    (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Reviewed notes.\n")
    return crate / "Cargo.toml"


def native_cargo_dry_run(directory, arguments):
    """Invoke the shell's dry-run arguments with the fixture's native Cargo and Git settings."""
    assert arguments[:2] == ["cargo", "publish"] and "--dry-run" in arguments
    selected = json.loads((directory / "native-cargo.json").read_bytes())
    environment = {name: value for name, value in os.environ.items() if not name.upper().startswith(("GIT_", "CARGO_"))}
    environment.update(selected["environment"])
    (directory / "cargo-arguments.json").write_bytes(json.dumps(arguments).encode())
    return subprocess.run([selected["cargo"], *arguments[1:]], env=environment, timeout=120).returncode


class TestCargoWorkflowShell:
    def test_cargo_target_owner_replay_and_conflicting_manifest(self):
        with tempfile.TemporaryDirectory(prefix="cargo target café ") as directory:
            root = Path(directory).resolve()
            manifest = cargo_workflow_project(root, "workspace")
            arguments = ["--root", str(root), "release", "cargo-target"]
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                assert cli.main(arguments) == 0
            assert json.loads(output.getvalue()) == {"manifest": "./crates/selected crate/Cargo.toml", "package": "sample"}
            manifest.write_bytes(b'[package]\nname="unexpected"\nversion="1.2.3"\n')
            command_file = root / "github-env"
            command_file.write_bytes(b"EXISTING=value\n")
            error = io.StringIO()
            with contextlib.redirect_stderr(error):
                assert cli.main([*arguments, "--github-env", str(command_file)]) == 1
            assert "must declare the configured Cargo package sample" in error.getvalue()
            assert command_file.read_bytes() == b"EXISTING=value\n"

    def test_exact_checkout_dry_run_archive_matches_immutable_release(self, resources, subtests, git_mutations_allowed):
        for layout in ("root", "nested"):
            with subtests.test(layout=layout):
                self.check_native_archive(resources, layout)

    def check_native_archive(self, resources, layout):
        from research_repo_tools.process import get_safe_executable
        from research_repo_tools.release_publishing import _compare_crate

        with tempfile.TemporaryDirectory(prefix="Cargo dry run café ") as directory:
            base = Path(directory).resolve()
            source, checkout, index = (base / name for name in ("source", "checkout", "index"))
            source.mkdir()
            manifest = cargo_workflow_project(source, layout)
            crate = manifest.parent
            (crate / "src").mkdir()
            (source / ".gitattributes").write_bytes(b"* -text\n")
            index.mkdir()
            (index / "config.json").write_bytes(b'{"dl":"https://fixture.invalid/dl","api":"https://fixture.invalid/api"}')
            manifest.write_bytes(b'[package]\nname="sample"\nversion="1.2.3"\nedition="2021"\n')
            (crate / "src/lib.rs").write_bytes(b"// published crate\n")
            from tests.fixture_environment import cargo_environment, git_environment
            from tests.fixtures import commit_fixture_tree, fixture_git_text

            env = git_environment(cargo_environment(base / "cache"))
            # Keep the shipped --registry crates-io argument. Only Git's index transport is redirected.
            upstream = "https://github.com/rust-lang/crates.io-index"
            git_config = base / "fixture.gitconfig"
            env.update(
                CARGO_REGISTRIES_CRATES_IO_PROTOCOL="git",
                CARGO_NET_GIT_FETCH_WITH_CLI="true",
                GIT_ALLOW_PROTOCOL="file",
                GIT_CONFIG_GLOBAL=str(git_config),
                FIXTURE_PYTHON=Path(sys.executable).as_posix(),
                FIXTURE_SCRIPT=Path(__file__).resolve().as_posix(),
                GITHUB_ENV=(base / "env").as_posix(),
                RUNNER_TEMP=base.as_posix(),
                MSYS2_ARG_CONV_EXCL="*",
            )
            # Preserve Windows-native paths across Git Bash. The isolated Git/Cargo
            # settings come from the fixture, and no ambient credentials are saved.
            native_paths = {"PATH", "HOME", "USERPROFILE", "TMP", "TEMP", "TMPDIR", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN"}
            native_env = {name: value for name, value in env.items() if name.upper() in native_paths or name.upper().startswith(("GIT_", "CARGO_"))}
            (base / "native-cargo.json").write_bytes(json.dumps({"cargo": get_safe_executable("cargo"), "environment": native_env}).encode())
            resources.enter_context(temporary_mapping(os.environ, env, clear=True))

            def run(cwd, *command):
                result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="backslashreplace", timeout=120)
                assert result.returncode == 0, f"{command[0]} in {cwd}\n{result.stdout}{result.stderr}"
                return result.stdout.strip()

            git = partial(fixture_git_text, env=env)
            git(base, "config", "--file", str(git_config), f"url.{index.as_posix()}.insteadOf", upstream)
            run(crate, "cargo", "generate-lockfile", "--offline")
            for repository in (source, index):
                git(repository, "init", "-q")
                commit_fixture_tree(repository, "Fixture", env=env)
            commit = git(source, "rev-parse", "HEAD")
            assert git(base, "ls-remote", upstream, "HEAD").split() == [git(index, "rev-parse", "HEAD"), "HEAD"]
            git(source, "tag", "-a", "v1.2.3", "-m", "Release")
            git(base, "clone", "--no-checkout", str(source), str(checkout))
            git(checkout, "checkout", "--detach", "v1.2.3")
            outputs = base / "candidate"
            retained = base / "retained"
            run(crate, "cargo", "package", "--locked", "--offline", "--target-dir", str(retained))
            steps = yaml.safe_load(changelog.template("publish-crates.yml", owner="example", repository="package"))["jobs"]["verify"]["steps"]
            commands = [step["run"] for step in steps if "run" in step]
            # Run real Cargo inside the rendered shell step; propagate its status.
            launcher = """uv() {
  [ "$1 $2 $3 $4" = "run --locked --no-sync research-repo-tools" ] || return 2
  shift 4
  if [ "$1" = "toolchain" ]; then
    [ "$1 $2 $3 $4 $5 $6" = "toolchain run --tool cargo -- cargo" ] || return 2
    shift 5
    "$FIXTURE_PYTHON" -I -X utf8 "$FIXTURE_SCRIPT" --native-cargo-dry-run "$RUNNER_TEMP" "$@"
  else
    "$FIXTURE_PYTHON" -I -X utf8 -m research_repo_tools "$@"
  fi
}
"""
            shell = get_safe_executable("sh")
            run(checkout, shell, "-eu", "-c", launcher + next(cmd for cmd in commands if "cargo-target" in cmd))
            selected = dict(line.split("=", 1) for line in (base / "env").read_text(encoding="utf-8").splitlines())
            assert selected == {"RRT_CARGO_MANIFEST": "./" + manifest.relative_to(source).as_posix(), "RRT_CARGO_PACKAGE": "sample"}
            env.update(selected)
            run(checkout, shell, "-eu", "-c", launcher + next(cmd for cmd in commands if "cargo publish --dry-run" in cmd))
            arguments = json.loads((base / "cargo-arguments.json").read_bytes())
            assert arguments[:2] == ["cargo", "publish"]
            assert "--dry-run" in arguments
            assert arguments[arguments.index("--registry") + 1] == "crates-io"
            assert arguments[arguments.index("--manifest-path") + 1] == selected["RRT_CARGO_MANIFEST"]
            assert arguments[arguments.index("--package") + 1] == "sample"
            assert Path(arguments[arguments.index("--target-dir") + 1]) == outputs
            name = "sample-1.2.3.crate"
            archives = [path for path in (outputs / "package").rglob(name) if path.is_file()]
            assert archives, "Cargo must retain its actual dry-run archive"
            archive = archives[0]
            original = (retained / "package" / name).read_bytes()
            assert archive.read_bytes() == original
            release = GitHubRelease(
                "example/package",
                "v1.2.3",
                91,
                False,
                True,
                False,
                ((name, 15, len(original), hashlib.sha256(original).hexdigest()),),
                asset_states=((15, "uploaded"),),
            )
            settings = config.load(root=checkout)
            with (
                substitute("research_repo_tools.release_publishing._remote_commit", returns(commit)),
                substitute("research_repo_tools.release_publishing.lookup_release", Recorder(returns(release))) as observe,
            ):
                _compare_crate(settings, "v1.2.3", outputs)
                observe.action = returns(replace(release, assets=(), asset_states=()))
                with pytest.raises(ValueError, match="requires an uploaded"):
                    _compare_crate(settings, "v1.2.3", outputs)
                observe.action = returns(release)
                archive.write_bytes(original + b"changed")
                with pytest.raises(ValueError, match="dry-run SHA-256"):
                    _compare_crate(settings, "v1.2.3", outputs)

    def test_installed_template_executes_with_only_core_cargo_and_keeps_timeout_recovery(self, run_workflow_step, subtests):
        for layout in ("root", "nested", "workspace"):
            with subtests.test(layout=layout):
                self.run_cargo_workflow(run_workflow_step, layout)

    def run_cargo_workflow(self, run_workflow_step, layout):
        verifier = yaml.safe_load(changelog.template("verify-release-crates.yml", owner="example", repository="package"))
        publisher = yaml.safe_load(changelog.template("publish-crates.yml", owner="example", repository="package"))
        with tempfile.TemporaryDirectory(prefix="cargo workflow café ") as directory:
            root = Path(directory).resolve()
            manifest = cargo_workflow_project(root, layout)
            event = root / "release event.json"
            event.write_bytes(
                json.dumps(
                    {
                        "action": "published",
                        "repository": {"full_name": "example/package"},
                        "release": {"id": 91, "tag_name": "v1.2.3", "draft": False, "prerelease": False},
                    }
                ).encode()
            )
            env = dict(
                os.environ,
                FIXTURE_CARGO_MANIFEST=manifest.relative_to(root).as_posix(),
                FIXTURE_RUNTIME_PYTHON="3.15.1t" if layout == "nested" else "3.15.1",
                FIXTURE_PYTHON=Path(sys.executable).as_posix(),
                FIXTURE_SCRIPT=Path(__file__).resolve().as_posix(),
                GITHUB_REPOSITORY="example/package",
                GITHUB_EVENT_NAME="release",
                GITHUB_RUN_ID="301",
                GITHUB_RUN_ATTEMPT="1",
                RUNNER_TEMP=(root / "runner").as_posix(),
                PATH=os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]]),
                GITHUB_EVENT_PATH=str(event),
                GITHUB_SHA="a" * 40,
                GITHUB_REF="refs/tags/v1.2.3",
                RELEASE_TAG="v1.2.3",
                SDKROOT="native fixture",
                RESEARCH_REPO_TOOLS_HOME=str(root / "managed home"),
                RESEARCH_REPO_TOOLS_CARGO_BUILD_HOME=str(root / "build cache"),
                MSYS2_ARG_CONV_EXCL="*",
            )
            env.pop("CARGO_REGISTRY_TOKEN", None)
            env.pop("CARGO_NET_GIT_FETCH_WITH_CLI", None)
            original = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
            prefix = 'uv() { "$FIXTURE_PYTHON" -I -X utf8 "$FIXTURE_SCRIPT" --cargo-workflow-fixture "$@"; }\n'
            prefix += 'gh() { cat "$FIXTURE_RESPONSE/${2##*/}.json"; }\n'
            initial_path = env["PATH"]
            runtime_outputs = {}
            for name, job in (verifier["jobs"] | publisher["jobs"]).items():
                # Fresh managed home per job models separate hosted runners.
                env["RESEARCH_REPO_TOOLS_HOME"] = str(root / f"managed {name}")
                runner = root / f"runner {name}"
                runner.mkdir()
                env["RUNNER_TEMP"] = runner.as_posix()
                env["PATH"] = initial_path
                if name == "publish":
                    # A fresh runner has no verifier until its external install becomes visible to a later step.
                    fallback = runner / "research-repo-tools"
                    fallback.write_bytes(b'#!/bin/sh\necho "release verifier used before bootstrap" >&2\nexit 127\n')
                    fallback.chmod(0o700)
                    env["PATH"] = os.pathsep.join([str(runner), initial_path])
                    # Model the pinned download action copying the producer's immutable bundle by ID.
                    bundle = runner / "runtime-bundle"
                    shutil.copytree(root / "runner verify/runtime-bundle", bundle)
                    assert job["env"]["RUNTIME_DIGEST"] == "${{ needs.verify.outputs.runtime-policy }}"
                    assert job["env"]["RUNTIME_UV"] == "${{ needs.verify.outputs.runtime-uv }}"
                    assert runtime_outputs["digest"] == hashlib.sha256((bundle / "runtime.json").read_bytes()).hexdigest()
                    assert runtime_outputs["uv"] == "0.13.12"
                    env.update(
                        HANDOFF_ID="401",
                        HANDOFF_DIGEST="c" * 64,
                        HANDOFF_ATTEMPT="1",
                        HANDOFF_PREFIX="release-runtime",
                        GITHUB_WORKFLOW_REF="example/package/.github/workflows/publish-crates.yml@refs/tags/v1.2.3",
                        GITHUB_REF_NAME="v1.2.3",
                        GITHUB_REPOSITORY_ID="42",
                        FIXTURE_RESPONSE=runner.as_posix(),
                        RUNTIME_DIGEST=runtime_outputs["digest"],
                        RUNTIME_UV=runtime_outputs["uv"],
                    )
                    repo = {"id": 42, "full_name": "example/package"}
                    (runner / "301.json").write_bytes(
                        json.dumps(
                            dict(
                                id=301,
                                run_attempt=1,
                                event="workflow_dispatch",
                                head_branch="v1.2.3",
                                head_sha=env["GITHUB_SHA"],
                                path=".github/workflows/publish-crates.yml",
                                repository=repo,
                                head_repository=repo,
                            )
                        ).encode()
                    )
                    (runner / "401.json").write_bytes(
                        json.dumps(
                            dict(
                                id=401,
                                expired=False,
                                size_in_bytes=100,
                                name="release-runtime-301-1",
                                digest="sha256:" + env["HANDOFF_DIGEST"],
                                workflow_run=dict(id=301, head_sha=env["GITHUB_SHA"], head_branch="v1.2.3", repository_id=42, head_repository_id=42),
                            )
                        ).encode()
                    )
                env.pop("RRT_CARGO_MANIFEST", None)
                env.pop("RRT_CARGO_PACKAGE", None)
                token = None
                if name != "published-release":
                    from research_repo_tools.evidence import deterministic_json
                    from research_repo_tools.release_assets import ReleaseTarget, serialize_release_target

                    env["GITHUB_EVENT_NAME"] = "workflow_dispatch"
                    dispatched = root / "dispatch.json"
                    hashed = hashlib.sha256(b"fixture crate bytes").hexdigest()
                    asset = {"size": len(b"fixture crate bytes"), "sha256": hashed}
                    transfer = deterministic_json(
                        {
                            "schema": "research-repo-tools/release-asset-batch/v1",
                            "state": "complete",
                            "dependencies_sha256": "d" * 64,
                            "target": json.loads(serialize_release_target(ReleaseTarget("example/package", "v1.2.3", 91, "a" * 40))),
                            "inputs": {"sample-1.2.3.crate": asset},
                            "assets": {"sample-1.2.3.crate": {**asset, "id": 15}},
                        }
                    )
                    proof = {
                        "run": 301,
                        "attempt": 1,
                        "artifact": 401,
                        "digest": "sha256:" + "a" * 64,
                        "transfer": hashlib.sha256(transfer).hexdigest(),
                        "native": {"run": 301, "attempt": 1},
                    }
                    dispatched.write_bytes(deterministic_json({"inputs": {"tag": "v1.2.3", "transfer": transfer.decode(), "proof": json.dumps(proof)}}))
                    env["GITHUB_EVENT_PATH"] = str(dispatched)
                for index, step in enumerate(job["steps"]):
                    if step.get("id") == "auth":
                        token = "inert oidc token"
                    if "run" not in step:
                        continue
                    upload = "cargo publish" in step["run"] and "--dry-run" not in step["run"]
                    command_file = runner / f"env-{index}"
                    path_file = runner / f"path-{index}"
                    output_file = runner / f"output-{index}"
                    child_env = {
                        **env,
                        "GITHUB_OUTPUT": output_file.as_posix(),
                        "GITHUB_ENV": command_file.as_posix(),
                        "GITHUB_PATH": path_file.as_posix(),
                        **({"FIXTURE_UPLOAD_TIMEOUT": "1"} if upload else {}),
                    }
                    if "CARGO_REGISTRY_TOKEN" in (step.get("env") or {}):
                        assert step["env"]["CARGO_REGISTRY_TOKEN"] == "${{ steps.auth.outputs.token }}"
                        assert token is not None, "token output must come from the completed auth step"
                        child_env["CARGO_REGISTRY_TOKEN"] = token
                    if step.get("name") == "Install the producer's exact runtime wheels":
                        requirements = runner / "runtime-bundle/requirements.txt"
                        recorded_requirements = requirements.read_bytes()
                        for digest, contents in (
                            ("0" * 64, recorded_requirements),
                            (child_env["RUNTIME_DIGEST"], recorded_requirements.replace(b"==1", b"==2")),
                        ):
                            requirements.write_bytes(contents)
                            rejected = run_workflow_step(
                                'uv() { echo "installer ran" >&2; exit 83; }\n' + step["run"],
                                cwd=root,
                                env={**child_env, "RUNTIME_DIGEST": digest},
                                timeout=30,
                            )
                            assert rejected.returncode == 1, rejected.stderr
                            assert not (runner / "release-tools").exists()
                        requirements.write_bytes(recorded_requirements)
                    result = run_workflow_step(prefix + step["run"], cwd=root, env=child_env, timeout=120)
                    assert result.returncode == (101 if upload else 0), f"{name}: {step['name']}\n{result.stdout}{result.stderr}"
                    if step.get("id") == "runtime":
                        assert job["outputs"]["runtime-policy"] == "${{ steps.runtime.outputs.digest }}"
                        assert job["outputs"]["runtime-uv"] == "${{ steps.runtime.outputs.uv }}"
                        runtime_outputs = dict(line.split("=", 1) for line in output_file.read_text(encoding="utf-8").splitlines())
                    if path_file.exists():
                        added = path_file.read_text(encoding="utf-8").splitlines()
                        env["PATH"] = os.pathsep.join([*reversed(added), env["PATH"]])
                    if command_file.exists():
                        for line in command_file.read_text(encoding="utf-8").splitlines():
                            key, value = line.split("=", 1)
                            env[key] = value
                    if upload:
                        assert (root / "published").exists()
                expected_fetches = {"Cargo.toml" if layout == "workspace" else manifest.relative_to(root).as_posix()}
                if layout != "root":
                    expected_fetches.add("tools/independent helper/Cargo.toml")
                fetches = [json.loads(line) for line in (runner / "fetched.jsonl").read_text(encoding="utf-8").splitlines()]
                assert Counter(fetches) == Counter(expected_fetches), name
                if name == "verify":
                    env["VERIFIED_ATTEMPT"] = env["GITHUB_RUN_ATTEMPT"]
            calls = [json.loads(line) for line in (root / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
            cargo_commands = [args[args.index("--") + 2] for args in calls if "--" in args and args[args.index("--") + 1] == "cargo"]
            assert cargo_commands == ["publish", "package", "publish"]
            uploads = [args for args in calls if "publish" in args and "--dry-run" not in args]
            assert len(uploads) == 1
            assert "--no-verify" in uploads[0]
            assert calls[-1] == ["direct", "release", "verify", "v1.2.3", "--attempts", "7", "--interval", "10", "--require-crate-asset", "--publication-only"]
            assert {path: path.read_bytes() for path in original} == original
            assert not (root / ".venv").exists()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--cargo-workflow-fixture"]:
        cargo_workflow_fixture(sys.argv[2:])
    elif sys.argv[1:2] == ["--native-cargo-dry-run"]:
        sys.exit(native_cargo_dry_run(Path(sys.argv[2]), sys.argv[3:]))
