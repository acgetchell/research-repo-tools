"""Installed shared-environment scanner selection and failure contracts."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import venv
from importlib.metadata import version
from pathlib import Path

import pytest
from packaging.markers import default_environment
from packaging.requirements import Requirement

from research_repo_tools import cli, python_baseline, semgrep_tool
from tests.doubles import Recorder, attribute, raises, returns, temporary_mapping


class TestSemgrepTool:
    @pytest.fixture(autouse=True)
    def prepare_semgrep_tool(self, resources):
        self.temporary = tempfile.TemporaryDirectory(prefix="managed scanner café ")
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.binary = self.root / ("semgrep.exe" if os.name == "nt" else "semgrep")
        self.binary.write_bytes(b"fixture")
        self.binary.chmod(0o755)
        self.actual = "1.189.1"
        self.startup_seconds = 0
        self.markers = dict(default_environment()) | {
            "python_version": python_baseline.DEVELOPMENT_PYTHON,
            "python_full_version": "3.15.1",
            "sys_platform": "darwin",
            "platform_machine": "arm64",
        }
        self.metadata = {"path": str(self.binary), "version": self.actual, "markers": self.markers}
        self.calls = []
        self.python = Path(sys.executable)

    def native(self, command, args, **kwargs):
        self.calls.append((command, args, kwargs))
        if args[0] == "lock":
            assert command == "uv"
            assert "--check" in args
            assert "--offline" in args
            assert args[args.index("--project") + 1] == str(self.root)
            assert args[args.index("--python") + 1] == str(self.python)
            assert "UV_PROJECT" not in kwargs["env"]
            payload = b""
        elif args[0] == "-I":
            assert Path(command) == self.python
            assert "uv" not in args
            assert args[args.index("-X") + 1] == "utf8"
            payload = json.dumps(self.metadata).encode("utf-8")
        else:
            assert Path(command) == self.binary
            assert args == ["--disable-version-check", "--version"]
            if self.startup_seconds > kwargs["timeout"]:
                raise subprocess.TimeoutExpired([str(command), *args], float(kwargs["timeout"]), stderr=b"PRIVATE_TOKEN" + b"." * 400)
            payload = (self.actual + "\r\n").encode("utf-8")
        assert kwargs["cwd"] == self.root
        return subprocess.CompletedProcess([str(command), *args], 0, payload, b"")

    def test_shared_interpreter_selection_checks_version_and_keeps_project_policy(self):
        injected = {
            "PYTHONPATH": "foreign",
            "PYTHONHOME": "foreign",
            "GH_TOKEN": "private",
            "github_token": "private",
        }
        preserved = {
            "VIRTUAL_ENV": "foreign",
            "UV_PROJECT": "foreign",
            "UV_CONFIG_FILE": "foreign",
            "UV_ENV_FILE": "foreign",
            "UV_PYTHON": "0.0.0",
            "UV_OVERRIDE": "foreign",
            "UV_CONSTRAINT": "foreign",
            "UV_BUILD_CONSTRAINT": "foreign",
            "UV_CACHE_DIR": str(self.root / "cache"),
            "UV_OFFLINE": "1",
            "SSL_CERT_FILE": str(self.root / "cert.pem"),
        }
        with temporary_mapping(os.environ, injected | preserved), attribute(semgrep_tool, "run_command_bytes", self.native):
            before = dict(os.environ)
            assert semgrep_tool.verify(self.root).path == self.binary
            assert dict(os.environ) == before
        assert len(self.calls) == 2
        for _, _, kwargs in self.calls:
            assert set(injected).isdisjoint(kwargs["env"])
            assert {key: kwargs["env"][key] for key in preserved} == preserved
            assert kwargs["env"]["PYTHONSAFEPATH"] == "1"
        assert not Path(self.calls[-1][2]["env"]["SEMGREP_SETTINGS_FILE"]).parent.exists()
        assert not (self.root / "uv.lock").exists()
        assert not (self.root / ".venv").exists()

    def test_explicit_python_interpreter_is_used_for_the_metadata_query(self):
        self.python = self.root / ("python.exe" if os.name == "nt" else "python")
        shutil.copy2(sys.executable, self.python)
        with attribute(semgrep_tool, "run_command_bytes", self.native):
            assert semgrep_tool.verify(self.root, python=self.python).path == self.binary
        assert len(self.calls) == 2
        assert self.calls[0][0] == self.python

    def test_bare_interpreter_reports_missing_scanner_without_packaging(self):
        environment = self.root / "bare"
        venv.EnvBuilder(with_pip=False).create(environment)
        interpreter = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        with pytest.raises(RuntimeError) as raised:
            semgrep_tool.verify(self.root, python=interpreter)
        diagnostic = str(raised.value)
        assert "No package metadata was found for semgrep" in diagnostic
        assert "research-repo-tools[semgrep]" in diagnostic and "sync the locked" in diagnostic
        assert "Traceback" not in diagnostic

    @pytest.mark.parametrize(
        ("policy", "error"),
        [(b"[semgrep]\n", "requires semgrep.config or semgrep.shared-rules"), (b'[semgrep]\nconfig="missing.yaml"\n', "must be a regular file")],
    )
    def test_validate_reports_missing_rules_before_starting_scanner(self, policy, error, capsys):
        settings = self.root / "rrt.toml"
        settings.write_bytes(policy)
        with attribute(semgrep_tool, "verify", raises(AssertionError("unexpected scanner verification"))):
            assert cli.main(["--root", str(self.root), "--config", str(settings), "semgrep", "validate"]) == 1
        assert error in capsys.readouterr().err

    def test_validate_forwards_scanner_status_and_selects_its_companion_tools(self):
        rules = self.root / "rules.yaml"
        rules.touch()
        settings = self.root / "rrt.toml"
        settings.write_bytes(b'[semgrep]\nconfig="rules.yaml"\ntimeout=23\n')
        with (
            attribute(semgrep_tool, "verify", returns(semgrep_tool.VerifiedScanner(self.binary, self.actual))),
            attribute(semgrep_tool, "run_command_live", Recorder(returns(subprocess.CompletedProcess([], 37)))) as live,
        ):
            assert cli.main(["--root", str(self.root), "--config", str(settings), "semgrep", "validate"]) == 37
        executable, args = live.calls[-1].args
        assert [executable, *args] == [
            self.binary,
            "scan",
            "--validate",
            "--metrics",
            "off",
            "--disable-version-check",
            "--config",
            str(rules),
        ]
        options = live.calls[-1].kwargs
        assert options["cwd"] == self.root and options["timeout"] == 23 and options["check"] is False
        assert Path(options["env"]["PATH"].split(os.pathsep)[0]) == self.binary.parent
        assert not Path(options["env"]["SEMGREP_SETTINGS_FILE"]).parent.exists()

    def test_missing_python_interpreter_fails_before_running_commands(self):
        with attribute(semgrep_tool, "run_command_bytes", Recorder()) as run:
            with pytest.raises(RuntimeError, match="Semgrep scanner verification failed"):
                semgrep_tool.verify(self.root, python=self.root / "absent-python")
        assert not run.calls

    def test_returned_executable_has_one_canonical_cache_identity(self):
        alias = self.root / "alias"
        alias.mkdir()
        self.metadata["path"] = str(alias / ".." / self.binary.name)
        with attribute(semgrep_tool, "run_command_bytes", self.native):
            assert semgrep_tool.verify(self.root).path == self.binary

    def test_wrong_package_python_path_and_executable_version_fail_without_fallback(self, subtests):
        valid = self.metadata.copy()
        for changed in (
            {"version": None},
            {"version": "1.188.0"},
            {"version": "2.0.0"},
            {"version": "1.189.0rc1"},
            {"markers": self.markers | {"python_version": "0.0"}},
            {"path": "relative/semgrep"},
            {"path": str(self.root / "absent")},
            {"path": str(self.root)},
        ):
            with subtests.test(changed=changed), attribute(semgrep_tool, "run_command_bytes", self.native):
                self.calls.clear()
                self.metadata = valid | changed
                with pytest.raises(RuntimeError, match="Semgrep scanner verification failed") as raised:
                    semgrep_tool.verify(self.root)
                assert "research-repo-tools[semgrep]" in str(raised.value)
                assert len(self.calls) == 1
        self.metadata = valid
        self.actual = "0.0.0"
        with attribute(semgrep_tool, "run_command_bytes", self.native):
            with pytest.raises(RuntimeError, match="executable reported '0.0.0'"):
                semgrep_tool.verify(self.root)

    def managed_project(self):
        manifest = self.root / "pyproject.toml"
        manifest.write_bytes(b'[project]\nname="scanner"\nversion="0.1.0"\n')
        lock = self.root / "uv.lock"
        lock.write_bytes(
            b"version=1\n"
            b'[[package]]\nname="semgrep"\nversion="1.189.0"\nsource={registry="https://pypi.org/simple"}\n'
            b"resolution-markers=[\"sys_platform == 'darwin' and platform_machine == 'x86_64'\"]\n"
            b'[[package]]\nname="semgrep"\nversion="1.189.1"\nsource={registry="https://pypi.org/simple"}\n'
            b"resolution-markers=[\"sys_platform != 'darwin' or platform_machine != 'x86_64'\"]\n"
        )
        return lock

    def test_lock_chooses_the_active_branch_and_requires_the_installed_version(self):
        lock = self.managed_project()
        original = lock.read_bytes()
        with temporary_mapping(os.environ, {"UV_PROJECT": "redirect"}), attribute(semgrep_tool, "run_command_bytes", self.native):
            assert semgrep_tool.verify(self.root) == semgrep_tool.VerifiedScanner(self.binary, "1.189.1")
            assert [args[0] for _, args, _ in self.calls] == ["-I", "lock", "--disable-version-check"]
            assert lock.read_bytes() == original
            self.metadata["version"] = self.actual = "1.189.0"
            with pytest.raises(RuntimeError, match="uv.lock selects 1.189.1.*installed Semgrep is 1.189.0"):
                semgrep_tool.verify(self.root)
            self.metadata["markers"] = self.markers | {"platform_machine": "x86_64"}
            assert semgrep_tool.verify(self.root).version == "1.189.0"
            lock.unlink()
            with pytest.raises(RuntimeError, match="requires both pyproject.toml and uv.lock"):
                semgrep_tool.verify(self.root)

    @pytest.mark.parametrize(
        ("override", "deadline", "startup", "outcome"),
        [(None, 30, 31, "timeout"), ("1", 1, 2, "timeout"), ("300", 300, 301, "timeout"), ("90", 90, 45, "mismatch"), ("90", 90, 45, "success")],
    )
    def test_locked_version_probe_gates_scanning(self, override, deadline, startup, outcome, monkeypatch, capsys):
        self.managed_project()
        (self.root / "rules.yaml").touch()
        settings = self.root / "rrt.toml"
        settings.write_bytes(b'[semgrep]\nconfig="rules.yaml"\ntimeout=23\n')
        variable = "RRT_SEMGREP_PROBE_TIMEOUT_SECONDS"
        monkeypatch.delenv(variable, raising=False)
        if override is not None:
            monkeypatch.setenv(variable, override)
        monkeypatch.setenv("GH_TOKEN", "PRIVATE_TOKEN")
        self.startup_seconds = startup
        if outcome == "mismatch":
            self.actual = "1.189.0"
        with (
            attribute(semgrep_tool, "run_command_bytes", self.native),
            attribute(semgrep_tool, "run_command_live", Recorder(returns(subprocess.CompletedProcess([], 0)))) as scan,
        ):
            status = cli.main(["--root", str(self.root), "--config", str(settings), "semgrep", "validate"])
        diagnostic = capsys.readouterr().err
        assert [(args[0], options["timeout"]) for _, args, options in self.calls] == [("-I", 30), ("lock", 30), ("--disable-version-check", deadline)]
        if outcome == "success":
            assert status == 0, diagnostic
            (call,) = scan.calls
            assert call.args[0] == self.binary and call.args[1][:2] == ["scan", "--validate"]
            assert call.kwargs["timeout"] == 23
            return
        assert status == 1 and not scan.calls
        assert "PRIVATE_TOKEN" not in diagnostic
        if outcome == "timeout":
            assert "version probe" in diagnostic and f"timed out after {deadline:.1f} seconds" in diagnostic
            assert str(self.binary) in diagnostic and "--disable-version-check --version" in diagnostic
            assert "startup" in diagnostic and variable in diagnostic[:400]
            assert all(text not in diagnostic for text in ("research-repo-tools[semgrep]", "shared override", "sync the locked"))
        else:
            assert "expected Semgrep 1.189.1, executable reported '1.189.0'" in diagnostic
            assert "sync the locked" in diagnostic and variable not in diagnostic

    @pytest.mark.parametrize("value", ["", "0", "-1", "301", "1.5", "inf", "NaN", " 30", "１", "9" * 5000], ids=lambda value: value[:12])
    def test_invalid_probe_timeout_fails_before_running_commands(self, value, monkeypatch):
        monkeypatch.setenv("RRT_SEMGREP_PROBE_TIMEOUT_SECONDS", value)
        with attribute(semgrep_tool, "run_command_bytes", Recorder()) as run:
            with pytest.raises(RuntimeError, match="RRT_SEMGREP_PROBE_TIMEOUT_SECONDS.*1 to 300") as raised:
                semgrep_tool.verify(self.root)
        assert "research-repo-tools[semgrep]" not in str(raised.value)
        assert not run.calls

    def test_verification_failure_and_timeout_are_actionable_and_redact_release_credentials(self, subtests):
        for error in (subprocess.CalledProcessError(2, ["uv"], stderr=b"offline PRIVATE_TOKEN"), subprocess.TimeoutExpired("uv", 300)):
            with (
                subtests.test(error=error),
                temporary_mapping(os.environ, {"GH_TOKEN": "PRIVATE_TOKEN"}),
                attribute(semgrep_tool, "run_command_bytes", raises(error)),
            ):
                with pytest.raises(RuntimeError, match="Semgrep scanner verification failed") as raised:
                    semgrep_tool.verify(self.root)
                assert "PRIVATE_TOKEN" not in str(raised.value)
                if isinstance(error, subprocess.TimeoutExpired):
                    assert "sync the locked" not in str(raised.value)
                    assert "RRT_SEMGREP_PROBE_TIMEOUT_SECONDS" not in str(raised.value)

    def test_shared_override_adoption_is_idempotent_and_preserves_unrelated_constraints(self):
        original = f'[project]\nname="example"\nrequires-python=">=3.15"\n[dependency-groups]\ndev=["research-repo-tools[semgrep]=={version("research-repo-tools")}"]\n'
        original += '[tool.uv]\noverride-dependencies=["unrelated==1"] # retained\n'
        assert not any(Requirement(raw).name.startswith("opentelemetry-") for raw in semgrep_tool.constraints())
        adopted = semgrep_tool.adopt_manifest(original)
        assert tomllib.loads(adopted)["tool"]["uv"]["override-dependencies"] == ["unrelated==1", *[str(Requirement(raw)) for raw in semgrep_tool.constraints()]]
        assert "# retained" in adopted
        assert semgrep_tool.adopt_manifest(adopted) == adopted
        wheel = "other @ https://example.invalid/📈.whl"
        unicode_manifest = semgrep_tool.adopt_manifest(original.replace("unrelated==1", wheel))
        assert tomllib.loads(unicode_manifest)["tool"]["uv"]["override-dependencies"][0] == wheel
        assert semgrep_tool.adopt_manifest(original.replace("[semgrep]", "")) == original.replace("[semgrep]", "")
        with pytest.raises(ValueError, match="conflicts with the shared Semgrep override"):
            semgrep_tool.adopt_manifest(original.replace("unrelated==1", "mcp==1.29.0"))
