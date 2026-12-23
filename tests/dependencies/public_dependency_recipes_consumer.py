"""Native Just composition using the installed template and inert command bodies."""

import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

from research_repo_tools.changelog import template
from research_repo_tools.process import resolve_executable
from tests.fixture_environment import justfile_with_uv_launcher
from tests.fixtures import FIXTURES


class TestDependencyRecipes:
    def test_shared_python_recipes_select_the_reviewed_update_or_standalone_bootstrap(self, tmp_path: Path, subtests) -> None:
        recorder = FIXTURES / "consumer_arguments.py"
        recipe = justfile_with_uv_launcher(template("justfile"), sys.executable, str(recorder))
        (tmp_path / "justfile").write_bytes(recipe.encode())
        just = resolve_executable("just")

        def invoke(*args):
            return subprocess.run([just, *args], cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=30)

        source = "supplier_update=release-tools"
        plan = "f" * 64
        locked = ["run", "--isolated", "--locked", "--only-group", "tooling", "research-repo-tools"]
        managed = [*locked, "deps", "update-python", "--adopt-supplier", "release-tools"]
        bootstrap = ["run", "--no-config", "--no-project", "--isolated", "--managed-python", "--script", "python-bootstrap.py", "1.2.3"]
        for args, expected in (
            ((source, "shared-python-plan"), [*managed, "--dry-run"]),
            ((source, "shared-python-update", "auto", plan), [*managed, "--apply-plan", plan]),
            ((source, "shared-python-plan", "1.2.3"), [*bootstrap, "--dry-run"]),
            (("shared-python-update", "1.2.3"), [*bootstrap, "--apply"]),
            ((source, "shared-python-update", "1.2.3", plan), [*bootstrap, "--apply-plan", plan]),
            (("shared-python-workflows-check",), [*locked, "toolchain", "supplier-workflows-check"]),
        ):
            with subtests.test(args=args):
                result = invoke(*args)
                assert result.returncode == 0, result.stderr
                assert json.loads(result.stdout)["args"] == expected

        for args, diagnostic in (
            (("shared-python-plan",), "supplier_update"),
            (("shared-python-update", "auto", plan), "supplier_update"),
            ((source, "shared-python-update", "auto"), "plan ID"),
        ):
            with subtests.test(args=args):
                result = invoke(*args)
                assert result.returncode != 0
                assert diagnostic in result.stderr
                assert not result.stdout

        summary = invoke("--summary")
        assert summary.returncode == 0, summary.stderr
        assert [name for name in summary.stdout.split() if name.startswith(("shared-python-", "supplier-"))] == [
            "shared-python-plan",
            "shared-python-update",
            "shared-python-workflows-check",
        ]

    def test_dependency_source_selects_tooling_without_default_groups(self, tmp_path: Path) -> None:
        recorder = tmp_path / "record arguments.py"
        recorder.write_bytes((FIXTURES / "consumer_arguments.py").read_bytes())
        recipe = justfile_with_uv_launcher(template("justfile"), sys.executable, str(recorder))
        (tmp_path / "justfile").write_bytes(recipe.encode())
        (tmp_path / "pyproject.toml").write_bytes(b"[tool.uv]\ndefault-groups = []\n")
        result = subprocess.run(
            [resolve_executable("just"), "dependency-source", "example", "--apply"],
            cwd=tmp_path,
            capture_output=True,
            encoding="utf-8",
            check=True,
            timeout=30,
        )
        expected = ["run", "--locked", "--only-group", "tooling", "--inexact", "research-repo-tools"]
        assert json.loads(result.stdout)["args"] == [*expected, "deps", "source", "example", "--apply"]

    def test_windows_launcher_paths_remain_shell_arguments_in_the_packaged_template(self):
        python = r"C:\Users\Runner\tool space\python.exe"
        launcher = r"C:\Users\Runner\café examples\template launcher.py"
        result = subprocess.run(
            [resolve_executable("just"), "--justfile", "-", "--dry-run", "update", "release-status"],
            input=justfile_with_uv_launcher(template("justfile"), python, launcher),
            capture_output=True,
            encoding="utf-8",
            check=True,
            timeout=30,
        )
        update, *_, status = (shlex.split(line) for line in result.stderr.splitlines())
        assert update[:6] == [python, "-I", "-X", "utf8", launcher, "run"]
        assert status[:2] == ["just", "--justfile"]
        assert status[3:5] == ["release-run", "--exec-uv"]
        value = status[5]
        assert Path(value).is_absolute()
        assert Path(value).parent.name == ".controllers"
        assert status[6:11] == ["run", "--locked", "--active", "--only-group", "tooling"]
        assert status[-4:] == ["release", "workflow", "status", "$@"]

        # Run the controller with a probe in place of the selected uv to observe its actual environment and argv.
        with tempfile.TemporaryDirectory(prefix="controller quoting ") as directory:
            root = Path(directory)
            probe = root / "observe.py"
            probe.write_bytes((FIXTURES / "consumer_arguments.py").read_bytes())
            recipe = justfile_with_uv_launcher(template("justfile"), sys.executable, str(probe))
            (root / "justfile").write_bytes(recipe.encode())
            uv_version = subprocess.check_output([resolve_executable("uv"), "--version"], text=True, timeout=30).split()[1]
            (root / "pyproject.toml").write_bytes(f'[tool.uv]\nrequired-version="=={uv_version}"\n'.encode())
            result = subprocess.run(
                [resolve_executable("just"), "release-run", "--exec-uv", value, python, launcher, ""],
                cwd=root,
                capture_output=True,
                encoding="utf-8",
                check=True,
                timeout=30,
            )
            assert json.loads(result.stdout) == {"virtual_env": value, "args": [python, launcher, ""], "path": str(probe.resolve()), "isolated": 1}

    def test_audit_security_and_updates_preserve_explicit_scope_and_failure_status(self, subtests):
        with tempfile.TemporaryDirectory(prefix="audit recipes café ") as directory:
            root = Path(directory).resolve()
            recorder = root / "record commands.py"
            recorder.write_bytes((FIXTURES / "dependency_update.py").read_bytes())
            locks = ["uv.lock", "tooling/scanner/uv.lock", "Cargo.lock", "fixtures/extra root/Cargo.lock"]
            for name in locks:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
            (root / "Cargo.toml").write_bytes(b"[workspace]\nmembers=[]\n")
            source = template("justfile").replace('(security-osv "uv.lock")', "(security-osv " + " ".join(json.dumps(name) for name in locks) + ")")
            (root / "justfile").write_text(justfile_with_uv_launcher(source, sys.executable, str(recorder)), encoding="utf-8", newline="\n")

            def invoke(recipe, failure=0, *options):
                log = root / "calls.jsonl"
                log.unlink(missing_ok=True)
                initial = "before supplier adoption\n" if options else "old resolution\n"
                for name in locks:
                    (root / name).write_bytes(initial.encode())
                result = subprocess.run(
                    [resolve_executable("just"), "--justfile", str(root / "justfile"), *options, recipe],
                    cwd=root,
                    env=os.environ | {"TEST_LOCKS": json.dumps(locks), "TEST_AUDIT_FAILURE": str(failure)},
                    capture_output=True,
                    encoding="utf-8",
                    timeout=30,
                )
                assert result.returncode == (0 if recipe == "update-tools" else failure), result.stderr
                calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
                audits = [call for call in calls if "osv" in call]
                if recipe == "update-tools":
                    assert not audits
                else:
                    (audit,) = audits
                    assert audit[audit.index("osv") + 1 :] == locks
                    updates = recipe in {"update", "update-dependencies"}
                    assert json.loads(result.stdout) == ["final resolution\n" if updates else initial] * len(locks)
                    if updates:
                        assert calls[-1] is audit
                        assert sum("update-python" in call for call in calls) == 1
                        assert sum("update-uv" in call for call in calls) == int(recipe == "update")
                assert any("secrets" in call for call in calls) == (recipe == "security" and failure == 0)
                return calls

            for recipe in ("audit", "security", "update-dependencies", "update", "update-tools"):
                for failure in (0, 1, 23, 124):
                    with subtests.test(recipe=recipe, failure=failure):
                        invoke(recipe, failure)

            calls = invoke("update", 0, "supplier_update=tooling")
            update = [call for call in calls if "update-python" in call]
            assert update == [
                [
                    "run",
                    "--isolated",
                    "--locked",
                    "--only-group",
                    "tooling",
                    "research-repo-tools",
                    "deps",
                    "update-python",
                    "--all-projects",
                    "--adopt-supplier",
                    "tooling",
                ]
            ]
