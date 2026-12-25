"""Installed CLI checks with native validators and small consumer fixtures."""

import contextlib
import errno
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from research_repo_tools.cli import entrypoint, main
from research_repo_tools.config import load
from research_repo_tools.toml_source import string_literal
from tests.doubles import Recorder, attribute, raises, returns, substitute, temporary_mapping
from tests.fixture_environment import git_environment, git_mutations_disabled
from tests.fixtures import FIXTURES, deny_scan, fixture_git, snapshot

ASSETS = ("performance", "assets", "--repository", "owner/repo", "--asset-template", "{tag}")
MEASURE = ("performance", "measure", "policy.toml")
OUTPUT_PAIR = ("--payload", "p", "--manifest", "m")


def template(name: str) -> str:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert main(["templates", name]) == 0
    return output.getvalue()


def assert_usage_error(arguments, capsys, message):
    """Check the parser diagnostic and prove the rejected command never ran."""
    with substitute("research_repo_tools.cli.run", Recorder()) as dispatch, pytest.raises(SystemExit) as raised:
        main(arguments)
    assert raised.value.code == 2
    streams = capsys.readouterr()
    assert streams.out == ""
    assert "usage:" in streams.err
    assert message in streams.err
    assert not dispatch.calls


class TestCommandStreams:
    @pytest.mark.parametrize(
        ("invalid", "sanitized", "secrets"),
        [
            ("ghp_inert_fixture", "<redacted-token>", ("ghp_inert_fixture",)),
            (
                "https://fixture-user:fixture-pass@store.invalid/file?key=fixture-query#fixture-fragment",
                "https://store.invalid/file?<redacted>",
                ("fixture-user", "fixture-pass", "fixture-query", "fixture-fragment"),
            ),
        ],
    )
    def test_parser_redacts_credentials_in_invalid_choices(self, invalid, sanitized, secrets, capsys):
        with pytest.raises(SystemExit) as raised:
            main(["templates", invalid])
        assert raised.value.code == 2
        usage = capsys.readouterr()
        assert usage.out == "" and "invalid choice" in usage.err
        assert sanitized in usage.err
        assert all(secret not in usage.err for secret in secrets)

    def test_missing_executable_error_redacts_credentials(self, tmp_path, capsys):
        token = "ghp_inert_fixture"
        assert main(["--root", str(tmp_path), "validation", "require", "./missing-" + token]) == 1
        missing = capsys.readouterr()
        assert missing.out == "" and "missing-<redacted-token>" in missing.err
        assert token not in missing.err

    @pytest.mark.parametrize(
        ("field", "arguments"),
        [
            ("--root", ["--root", "", "templates", "justfile"]),
            *(("paths", ["actions", action, "--policy", "policy", "ci.yml", ""]) for action in ("allowlist", "check", "update")),
            ("baseline", ["performance", "compare", "", "current"]),
            ("current", ["performance", "compare", "baseline", ""]),
            ("--cwd", ["notebooks", "execute", "a.ipynb", "--cwd", ""]),
            ("--output-dir", ["notebooks", "execute", "a.ipynb", "--output-dir", ""]),
            ("--report", ["coverage", "report", "--report", ""]),
            ("--output", ["templates", "justfile", "--output", ""]),
            ("--uv-executable", ["deps", "check-uv", "--uv-executable", ""]),
            ("tag", ["release", "check", ""]),
            ("--measurement", ["performance", "verify", "payload", "manifest", "--measurement", ""]),
            ("--legacy-configuration", [*ASSETS, *OUTPUT_PAIR, "--legacy-configuration", ""]),
            ("--report", [*MEASURE, *OUTPUT_PAIR, "--report", ""]),
            ("current", [*ASSETS, "", "v1.0.0", *OUTPUT_PAIR]),
            ("baseline", [*ASSETS, "v1.1.0", "", *OUTPUT_PAIR]),
            ("current", [*MEASURE, "", "v1.0.0", *OUTPUT_PAIR]),
            ("baseline", [*MEASURE, "v1.1.0", "", *OUTPUT_PAIR]),
        ],
    )
    def test_explicit_empty_selectors_fail_before_dispatch(self, tmp_path, field, arguments, capsys):
        assert_usage_error(["--root", str(tmp_path), *arguments], capsys, f"argument {field}: expected a nonempty value")

    @pytest.mark.parametrize("command", ["actions", "changelog", "command-time"])
    def test_incomplete_directory_inventories_fail_before_success_or_publication(self, command, tmp_path, capsys):
        root = tmp_path.resolve()
        blocked = root / ("docs/archives/changelog" if command == "changelog" else "inputs/nested")
        blocked.mkdir(parents=True)
        if command == "actions":
            (root / "policy.toml").write_bytes(b'[actions]\n[consistency]\nactions=["example/action"]\n')
            for directory, pin in ((blocked.parent, "a"), (blocked, "b")):
                (directory / "ci.yml").write_bytes(f"jobs:\n  test:\n    steps:\n      - uses: example/action@{pin * 40} # v1.0.0\n".encode())
            args = ["actions", "check", "--policy", "policy.toml", "inputs"]
        elif command == "changelog":
            (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [Unreleased]\n\n- Change.\n")
            (blocked / "1.0.md").write_bytes(b"# Archive\n\n## [2.0.0]\n\n- Wrong series.\n")
            args = ["changelog", "check"]
        else:
            for directory in (blocked.parent, blocked):
                (directory / "source.py").write_bytes(b"pass\n")
            (root / "plan.toml").write_bytes(
                (
                    'schema=1\nsources=["inputs/**/*.py"]\nwarmups=0\nrepeats=1\n[[cases]]\nid="example"\n'
                    f'command=[{string_literal(sys.executable)}, "-I", "-B", "inputs/source.py"]\n'
                ).encode()
            )
            args = ["performance", "command-time", "plan.toml", "--output", "report.json"]
        with deny_scan(blocked):
            assert main(["--root", str(root), *args]) == 1
        streams = capsys.readouterr()
        assert streams.out == ""
        assert "denied inventory" in streams.err and blocked.name in streams.err
        assert not (root / "report.json").exists()

    def test_closed_output_pipe_exits_without_an_interpreter_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            reader, writer = os.pipe()
            os.close(reader)
            with os.fdopen(writer, "wb") as pipe:
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-m", "research_repo_tools", "--root", directory, "templates", "justfile"],
                    stdout=pipe,
                    stderr=subprocess.PIPE,
                    timeout=30,
                    check=False,
                )
            assert result.returncode == 1, result.stderr
            assert b"Traceback" not in result.stderr
            assert b"Exception ignored" not in result.stderr

    def test_failed_stdout_flush_cannot_override_the_process_exit_status(self):
        # Model the Windows runtime's EINVAL without changing the process stdout descriptor.
        with (
            tempfile.TemporaryFile() as original,
            os.fdopen(os.dup(original.fileno()), "wb") as writer,
            attribute(sys, "stdout", SimpleNamespace(fileno=writer.fileno, flush=raises(OSError(errno.EINVAL, "output pipe closed")))),
            contextlib.redirect_stderr(io.StringIO()) as error,
            substitute("research_repo_tools.cli.main", returns(0)),
        ):
            assert entrypoint() == 1
            assert "output pipe closed" in error.getvalue()
            writer.write(b"pending output")
            writer.flush()
            assert os.fstat(original.fileno()).st_size == 0

    @pytest.mark.parametrize("contents", [None, b"[broken", b"title='\xff'"], ids=["directory", "invalid TOML", "invalid UTF-8"])
    def test_malformed_default_configuration_identifies_its_path_before_export(self, tmp_path, capsys, contents):
        manifest = tmp_path / "pyproject.toml"
        if contents is None:
            manifest.mkdir()
        else:
            manifest.write_bytes(contents)
        assert main(["--root", str(tmp_path), "templates", "justfile", "--output", "justfile"]) == 1
        streams = capsys.readouterr()
        assert streams.out == ""
        assert str(manifest) in streams.err
        assert not (tmp_path / "justfile").exists()

    def test_config_load_preserves_toml_error_location_and_file(self, tmp_path):
        manifest = tmp_path / "pyproject.toml"
        content = "title = 'café'\n[broken"
        manifest.write_bytes(content.encode("utf-8"))
        with pytest.raises(tomllib.TOMLDecodeError) as failure:
            load(root=tmp_path)
        assert failure.value.doc == content
        assert (failure.value.pos, failure.value.lineno, failure.value.colno) == (len(content), 2, 8)
        assert str(manifest) in str(failure.value)

    @pytest.mark.parametrize("run_id", ["abc", "0"])
    def test_benchmark_recovery_rejects_invalid_run_ids_before_dispatch(self, run_id, capsys):
        assert_usage_error(["release", "workflow", "benchmarks", "v1.0.0", "--resume-fetch", run_id], capsys, "expected a positive GitHub ID")

    @pytest.mark.parametrize("args", [["release", "publish", "v1.0.0", "--app"], ["notebooks", "reset", "--ap"], ["toolchain", "clean", "--ap"]])
    def test_shortened_approval_flags_fail_before_dispatch(self, args, capsys):
        assert_usage_error(args, capsys, args[-1])

    def test_json_stdout_uses_utf8_and_lf_independently_of_console_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "test.ipynb").write_bytes(b'{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":[]}')
            with (
                io.TextIOWrapper(io.BytesIO(), encoding="utf-16", newline="\r\n") as stream,
                contextlib.redirect_stdout(stream),
            ):
                assert main(["--root", directory, "notebooks", "inspect", "test.ipynb", "--json"]) == 0
                stream.flush()
                raw = stream.buffer.getvalue()
            assert json.loads(raw.decode("utf-8"))["notebooks"][0]["cells"] == []
            assert raw.endswith(b"\n")
            assert b"\r" not in raw

    @pytest.mark.parametrize(
        ("arguments", "parser_exit"),
        [(("--help",), 0), (("--unknown",), 2), (("templates", "justfile"), None), (("templates", "missing-template"), 2)],
    )
    def test_main_restores_stream_policies_after_help_parse_errors_and_handlers(self, tmp_path, arguments, parser_exit):
        with (
            io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict", newline="\n") as output,
            io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="replace", newline="\n") as error,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(error),
        ):
            if parser_exit is None:
                assert main(["--root", str(tmp_path), *arguments]) == 0
            else:
                with pytest.raises(SystemExit) as raised:
                    main(["--root", str(tmp_path), *arguments])
                assert raised.value.code == parser_exit
            assert (output.encoding, output.errors) == ("ascii", "strict")
            assert (error.encoding, error.errors) == ("ascii", "replace")

    def test_interruption_propagates_without_changing_caller_streams(self):
        with (
            io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict", newline="\n") as error,
            substitute("research_repo_tools.cli.run", raises(KeyboardInterrupt())),
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(error),
        ):
            with pytest.raises(KeyboardInterrupt):
                main(["templates", "justfile"])
            assert error.errors == "strict"
            assert error.buffer.getvalue() == b""
        assert output.getvalue() == ""

    def test_non_ascii_failure_remains_readable_on_a_restricted_stream(self):
        with (
            io.TextIOWrapper(io.BytesIO(), encoding="ascii", errors="strict", newline="\n") as error,
            substitute("research_repo_tools.cli.run", raises(OSError("cannot write café/測定"))),
            contextlib.redirect_stderr(error),
        ):
            assert main(["templates", "justfile"]) == 1
            error.flush()
            assert error.buffer.getvalue() == b"research-repo-tools: cannot write caf\\xe9/\\u6e2c\\u5b9a\n"
            assert error.errors == "strict"


class TestCoverage:
    @pytest.mark.parametrize(
        ("filename", "hits", "field"),
        [
            ("", 'hits="1"', "filename"),
            ('filename=""', 'hits="1"', "filename"),
            ('filename="src/a.rs"', "", "src/a.rs:7"),
            ('filename="src/a.rs"', 'hits="1_0"', "src/a.rs:7"),
            ('filename="src/a.rs"', 'hits="+1"', "src/a.rs:7"),
        ],
    )
    def test_incomplete_or_malformed_coverage_fails_without_printing_results(self, filename, hits, field, tmp_path, capsys):
        (tmp_path / "report.xml").write_bytes(
            (
                '<coverage><class filename="good"><lines><line number="1" hits="1"/></lines></class>'
                f'<class {filename}><lines><line number="7" {hits}/></lines></class></coverage>'
            ).encode()
        )
        assert main(["--root", str(tmp_path), "coverage", "report", "--report", "report.xml"]) == 1
        streams = capsys.readouterr()
        assert streams.out == "" and field in streams.err

    def test_unknown_xml_encoding_reports_the_filename_without_a_traceback(self, tmp_path, capsys):
        report = tmp_path / "broken.xml"
        report.write_bytes(b'<?xml version="1.0" encoding="unknown-codec"?><coverage/>')
        assert main(["--root", str(tmp_path), "coverage", "report", "--report", report.name]) == 1
        streams = capsys.readouterr()
        assert streams.out == ""
        assert report.name in streams.err
        assert "unknown-codec" in streams.err
        assert "Traceback" not in streams.err

    def test_prefix_starting_with_dash_selects_matching_files(self, tmp_path, capsys):
        report = tmp_path / "coverage.xml"
        payload = b'<coverage><class filename="-generated/a.rs"><lines><line number="1" hits="1"/></lines></class></coverage>'
        report.write_bytes(payload)
        assert main(["--root", str(tmp_path), "coverage", "report", "--report", report.name, "--prefix=-generated"]) == 0
        streams = capsys.readouterr()
        assert streams.out == "100.00%  -generated/a.rs\n"
        assert streams.err == ""
        assert report.read_bytes() == payload


class TestPythonPolicy:
    @pytest.fixture(autouse=True)
    def prepare_python_policy(self, resources) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="python validation ")
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.policy = template("python-validation.toml") + '\n[tool.ruff.lint.per-file-ignores]\n"tests/semgrep/negative.py"=["ANN001", "ANN201"]\n'
        self.write("pyproject.toml", self.policy)
        self.write("support.py", "def increment(value: int) -> int:\n    return value + 1\n")
        self.write("tests/test_consumer.py", "def test_example() -> None:\n    assert 1 + 1 == 2\n")
        self.write("tests/semgrep/negative.py", "def missing_annotation(value):\n    return value\n")
        self.write("tests/semgrep/typed.py", 'count: int = "deliberate"  # ty: ignore[invalid-assignment]\n')
        self.write("types.pyi", "def value() -> int: ...\n")
        self.commands: list[list[str]] = []
        self.diagnostics: list[str] = []

    def write(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def check(self, tool: str = "check") -> int:
        native = subprocess.run

        def inventory_or_native(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            if command[1:3] == ["--no-pager", "ls-files"]:
                # Model only Git's NUL inventory; execute the public file runner
                # and the native checker, with their actual consumer config.
                assert command[3:8] == ["--cached", "--others", "--exclude-standard", "-z", "--"]
                assert command[8:] == ["*.py", "*.pyi"]
                names = sorted(path.relative_to(self.root).as_posix() for path in self.root.rglob("*") if path.suffix in {".py", ".pyi"})
                return subprocess.CompletedProcess(command, 0, b"".join(name.encode() + b"\0" for name in names), b"")
            self.commands.append(list(command))
            options: dict[str, Any] = {**kwargs, "capture_output": True, "check": False}
            result = native(command, **options)
            self.diagnostics.append((result.stdout + result.stderr).decode("utf-8"))
            if kwargs.get("check"):
                result.check_returncode()
            return cast(subprocess.CompletedProcess[bytes], result)

        action = {"ruff": "check", "ty": "typecheck"}.get(tool, tool)
        with substitute("subprocess.run", inventory_or_native), contextlib.redirect_stderr(io.StringIO()):
            return main(["--root", str(self.root), "python", action])

    def test_complete_inventory_and_precise_exceptions(self, subtests) -> None:
        for tool in ("ruff", "ty"):
            with subtests.test(tool=tool):
                assert self.check(tool) == 0, "\n".join(self.diagnostics)
                assert "./tests/semgrep/negative.py" in self.commands[-1]
                assert "./tests/semgrep/typed.py" in self.commands[-1]
                assert "./support.py" in self.commands[-1]
                assert "./tests/test_consumer.py" in self.commands[-1]
                assert "./types.pyi" in self.commands[-1]
                assert "--select" not in self.commands[-1]

    def test_new_python_files_and_annotation_only_imports_fail(self) -> None:
        self.write("new area/added.py", "def added(value):\n    return value\n")
        self.write("tests/semgrep/imports.py", "from pathlib import Path\n\n\ndef name(path: Path) -> str:\n    return path.name\n")
        self.write("tests/semgrep/quoted.py", 'def double(value: "int") -> int:\n    return value * 2\n')
        assert self.check("ruff") == 1
        diagnostics = "\n".join(self.diagnostics)
        for code in ("ANN001", "ANN201", "TC003", "UP037"):
            assert code in diagnostics
        assert "./new area/added.py" in self.commands[-1]

    def test_exception_does_not_hide_other_rules_or_other_files(self) -> None:
        self.write("tests/semgrep/negative.py", "def missing_annotation(value):\n    return undefined_name\n")
        self.write("tests/semgrep/another.py", "def unannotated(value):\n    return value\n")
        assert self.check("ruff") == 1
        for code in ("F821", "ANN001", "ANN201"):
            assert code in "\n".join(self.diagnostics)

    def test_type_suppression_does_not_hide_neighboring_errors(self) -> None:
        self.write("tests/semgrep/typed.py", 'count: int = "deliberate"  # ty: ignore[invalid-assignment]\nother: int = "unexpected"\n')
        assert self.check("ty") == 1
        assert "invalid-assignment" in "\n".join(self.diagnostics)
        assert "unexpected" in "\n".join(self.diagnostics)

    def test_forced_directory_exclusions_cannot_drop_selected_fixtures(self, subtests) -> None:
        policy = self.policy.replace("[tool.ruff]\n", '[tool.ruff]\nforce-exclude=true\nexclude=["tests/semgrep/**"]\n')
        self.write("pyproject.toml", policy + '\n[tool.ty.src]\nexclude=["tests/semgrep/**"]\n')
        self.write("tests/semgrep/added.py", 'def added(value):\n    return value\n\n\ncount: int = "wrong"\n')
        for tool, rule in (("ruff", "ANN001"), ("ty", "invalid-assignment")):
            with subtests.test(tool=tool):
                assert self.check(tool) == 1
                assert rule in "\n".join(self.diagnostics)

    def test_all_requested_missing_annotation_rules_are_active(self) -> None:
        self.write(
            "annotations.py",
            "def public(value, *args, **kwargs):\n    return value\n\n\n"
            "def _private():\n    return 1\n\n\n"
            "class Example:\n"
            "    def __init__(self):\n        pass\n\n"
            "    @staticmethod\n    def static():\n        return 1\n\n"
            "    @classmethod\n    def create(cls):\n        return cls()\n",
        )
        assert self.check("ruff") == 1
        for code in ("ANN001", "ANN002", "ANN003", "ANN201", "ANN202", "ANN204", "ANN205", "ANN206"):
            assert code in "\n".join(self.diagnostics)

    def test_deferred_type_checking_import_needs_no_future_import(self) -> None:
        self.write(
            "annotations.py",
            "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from pathlib import Path\n\n\ndef name(path: Path) -> str:\n    return path.name\n",
        )
        for tool in ("ruff", "ty"):
            assert self.check(tool) == 0, "\n".join(self.diagnostics)

    def test_native_fix_settings_cannot_modify_checked_source(self) -> None:
        self.write("ruff.toml", 'fix=true\nfix-only=true\nforce-exclude=true\nexclude=["*.py"]\n[lint]\nselect=["F401"]\n')
        self.write("café space.py", "import os\r\n\r\nvalue = 1\r\n")
        before = snapshot(self.root)
        assert self.check("check") == 1
        assert "F401" in "\n".join(self.diagnostics)
        assert self.check("typecheck") == 0
        assert before == snapshot(self.root)
        assert not (self.root / ".ruff_cache").exists()
        assert self.check("fix") == 0
        assert (self.root / "café space.py").read_bytes() == b"value = 1\r\n"

    def test_format_failure_stops_before_lint_and_strict_types(self) -> None:
        self.write("bad.py", "import os\nvalue=1\n")
        before = (self.root / "bad.py").read_bytes()
        assert self.check() == 1
        assert len(self.commands) == 1
        assert self.commands[0][1:3] == ["format", "--check"]
        assert "F401" not in "\n".join(self.diagnostics)
        assert (self.root / "bad.py").read_bytes() == before

    def test_ty_warning_is_an_error_and_cannot_be_relaxed_by_consumer(self) -> None:
        self.write("warn.py", "import nonexistent_module\n")
        self.write("ty.toml", '[rules]\nimport-not-found="warn"\n')
        assert self.check("typecheck") == 1
        assert "error[import-not-found]" in "\n".join(self.diagnostics)
        assert "--error" in self.commands[-1]
        assert "all" in self.commands[-1]

    def test_nested_native_configuration_is_honored(self) -> None:
        self.write("nested/ruff.toml", '[lint]\nselect=["F401"]\n[format]\nquote-style="single"\n')
        self.write("nested/café space.py", 'print("double")\n')
        assert self.check("check") == 1
        assert self.check("fix") == 0
        assert (self.root / "nested/café space.py").read_bytes() == b"print('double')\n"
        assert self.check("check") == 0

    def test_packaged_gate_retains_fixture_validation(self) -> None:
        recipes = template("justfile")
        self.write("justfile", recipes)
        just = shutil.which("just")
        assert just is not None
        result = subprocess.run([str(just), "--dry-run", "ci"], timeout=60, cwd=self.root, capture_output=True, text=True, check=True)
        for command in (
            "research-repo-tools python check",
            "semgrep check-fixtures",
            "zizmor check",
        ):
            assert command in result.stderr


@contextlib.contextmanager
def discovery_checkout(root: Path):
    """Isolate even the first Git invocation in the consumer checkout."""
    with temporary_mapping(os.environ, git_environment(), clear=True):
        fixture_git(root, "init", "--quiet")
        yield


def isolated_git_boundary(tmp_path, monkeypatch):
    from tests import fixture_environment

    assert Path(fixture_environment.__file__).resolve() == Path(__file__).resolve().parents[1] / "fixture_environment.py"

    selectors = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}

    def intercept(command, **kwargs):
        assert Path(command[0]).is_absolute() and Path(command[0]).stem.casefold() == "git"
        assert command[-2:] == ["init", "--quiet"]
        assert kwargs["env"] == dict(os.environ) == git_environment(before)
        assert Path(kwargs["cwd"]) == tmp_path
        assert selectors.isdisjoint(os.environ)
        assert os.environ["GIT_CONFIG_GLOBAL"] == os.devnull
        assert os.environ["GIT_TEMPLATE_DIR"] == ""
        assert os.environ["GIT_CONFIG_KEY_0"] == "core.hooksPath"
        assert os.environ["GIT_CONFIG_VALUE_0"] == os.devnull
        assert os.environ["RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS"] == "1"
        raise InterruptedError("intercepted before Git start")

    for name in selectors:
        monkeypatch.setenv(name, "external")
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS", "1")
    before = dict(os.environ)
    monkeypatch.setattr(subprocess, "run", intercept)
    with pytest.raises(InterruptedError, match="intercepted before Git start"), discovery_checkout(tmp_path):
        pytest.fail("unexpected Git execution")
    assert dict(os.environ) == before


@pytest.mark.skipif(git_mutations_disabled(), reason="Git mutations disabled by agent policy")
class TestGitDiscovery:
    def test_tracked_and_new_nonignored_python_files_are_selected(self, tmp_path, capsys) -> None:
        with discovery_checkout(tmp_path):
            (tmp_path / ".gitignore").write_bytes(b"ignored.py\n")
            (tmp_path / "tracked.py").touch()
            fixture_git(tmp_path, "add", "tracked.py")
            (tmp_path / "nested").mkdir()
            (tmp_path / "nested/new.py").touch()
            (tmp_path / "ignored.py").touch()
            assert main(["--root", str(tmp_path), "files", "list", "--include", "*.py"]) == 0
            assert capsys.readouterr().out.splitlines() == ["nested/new.py", "tracked.py"]


class TestSelectionPreflight:
    def test_release_test_receipts_are_separate_from_inputs_before_probes_or_checks(self, subtests):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            receipts = root / "target/rrt-release-tests"
            receipts.mkdir(parents=True)
            (root / "source").write_bytes(b"original")
            git_result = subprocess.CompletedProcess([], 0, b"", b"")
            with (
                substitute("research_repo_tools.performance_release.run_git_bytes", returns(git_result)),
                substitute("research_repo_tools.validation.run_command", Recorder()) as run,
            ):
                for stage in ("ordinary", "slow"):
                    path = receipts / f"{stage}.json"
                    peer = receipts / ("ordinary.json" if stage == "slow" else "slow.json")
                    for role in ("configuration", "existing input", "future glob", "unrelated file"):
                        with subtests.test(stage=stage, role=role):
                            inputs = ["source"]
                            configuration = root / "checks.toml"
                            if role == "configuration":
                                configuration = path
                            elif role == "existing input":
                                path.write_bytes(b"original receipt path input")
                                inputs.append(path.relative_to(root).as_posix())
                            elif role == "future glob":
                                inputs.append(f"target/rrt-release-tests/{stage[0]}*.json")
                            else:
                                path.write_bytes(b'{"schema":"original-provenance"}\n')
                            declaration = (
                                f'schema=1\n[release-tests]\nordinary=["a"]\nslow=["b"]\ninputs={json.dumps(inputs)}\nprobes=[["tool","version"]]\n'
                                '[[checks]]\nname="a"\ncommand=["tool","ordinary"]\n[[checks]]\nname="b"\ncommand=["tool","slow"]\n'
                            ).encode()
                            configuration.write_bytes(declaration)
                            before = path.read_bytes() if path.exists() else None
                            with contextlib.redirect_stderr(io.StringIO()) as error:
                                assert main(["--root", str(root), "validation", "release-tests", configuration.relative_to(root).as_posix(), "ordinary"]) == 1
                            assert re.search("duplicate target|inputs must exclude|contains unrelated data", error.getvalue()) is not None
                            assert not run.calls
                            assert configuration.read_bytes() == declaration
                            assert (path.read_bytes() if path.exists() else None) == before
                            assert not peer.exists()
                            path.unlink(missing_ok=True)

    @pytest.fixture
    def release_project(self, tmp_path, monkeypatch):
        monkeypatch.setattr("research_repo_tools.performance_release.run_git_bytes", returns(subprocess.CompletedProcess([], 0, b"", b"")))
        monkeypatch.setattr("research_repo_tools.validation.resolve_revision", returns("a" * 40))
        return tmp_path.resolve()

    def test_malformed_prerequisites_preserve_the_previous_success_before_any_probe(self, release_project, capsys):
        root = release_project
        (root / "fixture").write_bytes(b"tested")
        command = f'[{string_literal(sys.executable)}, "--version"]'
        declaration = (
            f'schema=1\n[release-tests]\nordinary=["unit"]\nslow=["stress"]\ninputs=["fixture"]\nprobes=[{command}]\n'
            + "".join(f'[[checks]]\nname="{name}"\ncommand={command}\n' for name in ("unit", "stress"))
        ).encode()
        settings = root / "checks.toml"
        settings.write_bytes(declaration)
        args = ["--root", str(root), "validation", "release-tests", "checks.toml", "ordinary"]
        assert main(args) == 0
        receipt = root / "target/rrt-release-tests/ordinary.json"
        passed = receipt.read_bytes()
        settings.write_bytes(b"prerequisites=42\n" + declaration)
        with substitute("research_repo_tools.validation.run_command", Recorder()) as run:
            assert main(args) == 1
        assert not run.calls
        assert "prerequisites" in capsys.readouterr().err
        assert receipt.read_bytes() == passed

    @pytest.mark.parametrize(
        ("version", "calls", "diagnostic"),
        [
            (b"", b"version\n", "tool version probe returned no output"),
            (b"1.0", b"version\nordinary\n", "correctness declaration changed during validation"),
        ],
    )
    def test_release_tests_stop_before_slow_checks_when_the_tool_or_declaration_cannot_be_verified(self, release_project, capsys, version, calls, diagnostic):
        root = release_project
        settings = root / "checks.toml"
        shutil.copyfile(FIXTURES / "release_checks.py", root / "check.py")
        python = string_literal(sys.executable)
        settings.write_bytes(
            (
                f'schema=1\n[release-tests]\nordinary=["ordinary"]\nslow=["slow"]\ninputs=["check.py"]\nprobes=[[{python},"check.py","version"]]\n'
                + "".join(f'[[checks]]\nname="{stage}"\ncommand=[{python},"check.py","{stage}"]\n' for stage in ("ordinary", "slow"))
            ).encode()
        )
        args = ["--root", str(root), "validation", "release-tests", "checks.toml", "slow"]
        (root / "version").write_bytes(version)
        assert main(args) == 1
        assert diagnostic in capsys.readouterr().err
        assert (root / "calls").read_bytes() == calls
        for stage in ("ordinary", "slow"):
            assert not (root / "target/rrt-release-tests" / f"{stage}.json").exists()

    @pytest.mark.usefixtures("release_project")
    @pytest.mark.parametrize("source", ["config", "environment", "manifest-alias"])
    def test_cargo_release_receipts_track_build_profile(self, cargo_project, monkeypatch, source):
        root = cargo_project
        manifest = "cargo.toml" if source == "manifest-alias" else "Cargo.toml"
        (root / ".cargo").mkdir()
        (root / manifest).write_bytes(b"[workspace]\n")
        canonical = root / "Cargo.toml"
        if not canonical.exists():
            canonical.hardlink_to(root / manifest)
        assert canonical.samefile(root / manifest)
        shutil.copyfile(FIXTURES / "release_checks.py", root / "check.py")
        (root / "check.py").chmod(0o755)
        python = string_literal(sys.executable)
        (root / "checks.toml").write_bytes(
            (
                f'schema=1\n[release-tests]\nordinary=["unit"]\nslow=["stress"]\ninputs=["{manifest}","check.py"]\nprobes=[[{python},"--version"]]\n'
                + "".join(f'[[checks]]\nname="{stage}"\ncommand=[{python},"check.py","checked"]\n' for stage in ("unit", "stress"))
            ).encode()
        )
        args = ["--root", str(root), "validation", "release-tests", "checks.toml", "ordinary", "--reuse"]
        for profile in ("dev", "dev", "release"):
            if source == "config":
                (root / ".cargo/config.toml").write_bytes(f'build.profile="{profile}"\n'.encode())
            else:
                monkeypatch.setenv("CARGO_BUILD_PROFILE", profile)
            assert main(args) == 0
        assert (root / "calls").read_bytes() == b"checked\nchecked\n"

    @pytest.mark.usefixtures("release_project")
    @pytest.mark.parametrize("inherited", [False, True])
    def test_cargo_tests_remap_diagnostics_and_refresh_receipts(self, cargo_project, monkeypatch, capsys, inherited):
        from research_repo_tools import toolchain_config

        root = cargo_project
        manifest = b'[package]\nname="trim-fixture"\nversion="0.1.0"\nedition="2024"\n'
        if inherited:
            channel = toolchain_config.shared_rust_channel()
            inputs = {"rust-toolchain.toml": f'[toolchain]\nchannel="{channel}"\n'.encode(), "Cargo.toml": manifest}
            manifest = toolchain_config.rust_adoption_changes(inputs, channel, inherit_msrv=False)["Cargo.toml"]
        else:
            manifest += b'[profile.test]\ntrim-paths="all"\n'
        (root / "Cargo.toml").write_bytes(manifest)
        (root / "src").mkdir()
        # An absolute include distinguishes remapping from Cargo's already-relative source names.
        (root / "src/lib.rs").write_bytes(b'include!(concat!(env!("CARGO_MANIFEST_DIR"), "/case.rs"));\n')
        (root / "case.rs").write_bytes(b"#[deprecated] fn old_api() {}\n#[test] fn smoke() { old_api(); }\n")
        subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=root, check=True, timeout=30)
        (root / "checks.toml").write_bytes(
            b'schema=1\n[release-tests]\nordinary=["unit"]\nslow=["stress"]\ninputs=["Cargo.toml","Cargo.lock","src/lib.rs","case.rs"]\n'
            b'probes=[["cargo","--version"]]\n[[checks]]\nname="unit"\ncommand=["cargo","test","--locked","--offline","--lib","--message-format=json"]\n'
            b'expect=["test smoke ... ok"]\n[[checks]]\nname="stress"\ncommand=["cargo","check","--locked","--offline"]\n'
        )
        args = ["--root", str(root), "validation", "release-tests", "checks.toml", "ordinary", "--reuse"]

        def diagnostic_path():
            assert main(args) == 0
            records = (json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{"))
            (path,) = (
                Path(span["file_name"])
                for record in records
                if record["reason"] == "compiler-message" and (record["message"]["code"] or {}).get("code") == "deprecated"
                for span in record["message"]["spans"]
                if span["is_primary"]
            )
            return path

        monkeypatch.setenv("CARGO_PROFILE_TEST_TRIM_PATHS", "object")
        original = diagnostic_path()
        assert original.is_absolute() and original.samefile(root / "case.rs")
        monkeypatch.delenv("CARGO_PROFILE_TEST_TRIM_PATHS")
        remapped = diagnostic_path()
        assert remapped.name == "case.rs"
        assert not remapped.is_relative_to(original.parent)
        assert main(args) == 0
        assert "Reusing passed ordinary checks" in capsys.readouterr().out

    def test_release_test_cache_tracks_native_executability(self, release_project):
        root = release_project
        runner = root / "check.py"
        shutil.copyfile(FIXTURES / "release_checks.py", runner)
        runner.chmod(0o755)
        executable = string_literal(sys.executable)
        (root / "checks.toml").write_bytes(
            (
                f'schema=1\n[release-tests]\nordinary=["a"]\nslow=["b"]\ninputs=["check.py"]\nprobes=[[{executable}, "--version"]]\n'
                + "".join(f'[[checks]]\nname="{name}"\ncommand=[{executable}, "check.py", "checked"]\n' for name in ("a", "b"))
            ).encode()
        )
        args = ["--root", str(root), "validation", "release-tests", "checks.toml", "ordinary", "--reuse"]
        assert main(args) == 0
        assert main(args) == 0
        assert (root / "calls").read_bytes() == b"checked\n"
        runner.chmod(0o644)
        if os.name == "nt":
            assert main(args) == 0
            assert (root / "calls").read_bytes() == b"checked\n"
        else:
            assert not os.access(runner, os.X_OK)
            assert main(args) == 1
            assert (root / "calls").read_bytes() == b"checked\nchecked\n"
            assert not (root / "target/rrt-release-tests/ordinary.json").exists()

    def test_cargo_package_retains_only_the_common_dry_run_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            name = "example-1.0.0.crate"
            output = root / "retained"
            calls = []
            conflict = False

            def cargo(program, args, *, cwd, env: dict[str, str] | None = None, **_):
                assert (program, cwd) == ("cargo", root)
                if args[0] == "metadata":
                    metadata = {"name": "example", "version": "1.0.0", "description": "Example", "keywords": [], "categories": []}
                    return subprocess.CompletedProcess(args, 0, json.dumps({"packages": [metadata]}), "")
                assert args[:7] == ["publish", "--locked", "--dry-run", "--registry", "crates-io", "--package", "example"]
                calls.append("--all-features" in args)
                assert env is not None
                assert env["CARGO_BUILD_BUILD_DIR"] == args[args.index("--target-dir") + 1]
                for part in ("tmp-crate", "tmp-registry"):
                    path = Path(env["CARGO_BUILD_BUILD_DIR"]) / "package" / part / name
                    path.parent.mkdir(parents=True)
                    path.write_bytes(b"other" if conflict and calls[-1] and part == "tmp-registry" else b"original")
                return subprocess.CompletedProcess(args, 0, "", "")

            args = ["--root", str(root), "validation", "cargo-package", "--package", "example", "--output", "retained"]
            with (
                temporary_mapping(os.environ, {"CARGO_BUILD_BUILD_DIR": str(root / "unrelated")}),
                substitute("research_repo_tools.validation.run_command", cargo),
            ):
                assert main(args) == 0
                assert calls == [False, True]
                assert (output / name).read_bytes() == b"original"
                conflict = True
                with contextlib.redirect_stderr(io.StringIO()) as error:
                    assert main(args) == 1
                assert "inconsistent archive bytes" in error.getvalue()
                assert (output / name).read_bytes() == b"original"

    def test_empty_selection_cannot_hide_an_invalid_batch_timeout(self, tmp_path, capsys):
        with substitute("research_repo_tools.selection.select_files", Recorder(returns(()))) as select:
            assert main(["--root", str(tmp_path), "files", "run", "--timeout", "nan", "--", "lint"]) == 1
        streams = capsys.readouterr()
        assert "timeout" in streams.err
        assert streams.out == ""
        assert not select.calls

    def test_one_shot_include_and_exclude_patterns_reach_selection(self, tmp_path) -> None:
        from research_repo_tools.selection import select_files

        for name in ("keep.py", "skip.py"):
            (tmp_path / name).write_bytes(b"")
        result = subprocess.CompletedProcess([], 0, b"keep.py\0skip.py\0", b"")
        with substitute("research_repo_tools.selection.run_git_bytes", Recorder(returns(result))) as git:
            selected = select_files(tmp_path, include=iter(["*.py"]), exclude=iter(["skip.py"]))
        assert git.calls[-1].args[0][-2:] == ["--", "*.py"]
        assert selected == ("keep.py",)

    def test_batching_rejects_scalar_filenames_and_preserves_iterable_names(self, subtests) -> None:
        from research_repo_tools.selection import argument_batches

        for value in ("file.py", "", b"file.py", b""):
            with subtests.test(value=value), pytest.raises(ValueError, match="file arguments"):
                argument_batches(["lint"], cast(Any, value))
        assert argument_batches(iter(["lint"]), iter(("café file.py", "-option.py")), batch_size=1) == (("lint", "./café file.py"), ("lint", "./-option.py"))

    def test_alias_identity_changes_are_not_reused_between_public_cli_calls(self) -> None:
        with tempfile.TemporaryDirectory(prefix="selection café ") as directory:
            root = Path(directory).resolve()
            first, second = root / "first", root / "second"
            for path in (first, second):
                path.mkdir()
                (path / "data.py").write_bytes(b"content\r\n")
            before = {path: path.read_bytes() for path in root.rglob("*.py")}
            native_run, native_stat = subprocess.run, Path.stat
            first_identity = first.stat()

            def inventory(command, **kwargs):
                if command[1:3] == ["--no-pager", "ls-files"]:
                    return subprocess.CompletedProcess(command, 0, b"first/data.py\0second/data.py\0", b"")
                return native_run(command, **kwargs)

            def stat(path, *args, **kwargs):
                return first_identity if path == second else native_stat(path, *args, **kwargs)

            def select():
                output, error = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                    status = main(["--root", str(root), "files", "list", "--include", "*.py"])
                return status, output.getvalue(), error.getvalue()

            with substitute("subprocess.run", inventory):
                assert select() == (0, "first/data.py\nsecond/data.py\n", "")
                with attribute(Path, "stat", stat):
                    status, output, error = select()
                    assert status == 1
                    assert output == ""
                    assert "duplicate target" in error
                assert select() == (0, "first/data.py\nsecond/data.py\n", "")
            assert before == {path: path.read_bytes() for path in root.rglob("*.py")}


class TestOfflineAudit:
    def test_installed_cli_produces_sarif_and_propagates_native_findings(self) -> None:
        # Real pinned scanner, offline; this is not evidence of online audits.
        scanner = shutil.which("zizmor")
        assert scanner is not None
        version = subprocess.run([str(scanner), "--version"], timeout=60, capture_output=True, text=True, check=True).stdout.split()[1]
        with tempfile.TemporaryDirectory(prefix="audit consumer ") as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_text(
                f'[dependency-groups]\ndev=["zizmor=={version}"]\n[tool.research-repo-tools.zizmor]\npersona="regular"\n', encoding="utf-8", newline="\n"
            )
            workflow = root / ".github/workflows/unsafe.yml"
            workflow.parent.mkdir(parents=True)
            workflow.write_bytes(
                b"name: Test\non: pull_request\npermissions: {}\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n"
                b"      - run: echo '${{ github.event.pull_request.title }}'\n"
            )
            command = [sys.executable, "-I", "-B", "-X", "utf8", "-m", "research_repo_tools", "--root", directory, "zizmor", "check", "--offline"]
            plain = subprocess.run(command, timeout=60, capture_output=True, check=False)
            assert plain.returncode == 14, plain.stderr
            assert b"template-injection" in plain.stdout
            assert b"offline audits only" in plain.stderr
            sarif = subprocess.run([*command, "--format", "sarif"], timeout=60, capture_output=True, check=True)
            report = json.loads(sarif.stdout)
            assert report["version"] == "2.1.0"
            locations = [
                location["physicalLocation"]
                for run in report["runs"]
                for result in run["results"]
                if result["ruleId"] == "zizmor/template-injection"
                for location in result["locations"]
            ]
            assert any(
                location["artifactLocation"]["uri"].replace("\\", "/") == "workflows/unsafe.yml" and location["region"]["startLine"] == 8
                for location in locations
            ), locations
            assert b"offline audits only" in sarif.stderr
            assert "required online" in template("VALIDATING_WORKFLOWS.md")
