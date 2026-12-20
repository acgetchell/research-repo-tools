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


class TestDependencyRecipes:
    def test_dependency_source_selects_tooling_without_default_groups(self, tmp_path: Path) -> None:
        recorder = tmp_path / "record arguments.py"
        recorder.write_bytes(b"import json, sys\nprint(json.dumps(sys.argv[1:]))\n")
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
        assert json.loads(result.stdout) == [*expected, "deps", "source", "example", "--apply"]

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
            probe.write_bytes(b'import json, os, sys\nprint(json.dumps([os.environ["VIRTUAL_ENV"], *sys.argv[1:]]))\n')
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
            assert json.loads(result.stdout) == [value, python, launcher, ""]

    def test_audit_security_and_updates_preserve_explicit_scope_and_failure_status(self, subtests):
        with tempfile.TemporaryDirectory(prefix="audit recipes café ") as directory:
            root = Path(directory).resolve()
            recorder = root / "record commands.py"
            recorder.write_text(
                "import json, os, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "with pathlib.Path('calls.jsonl').open('a', encoding='utf-8', newline='\\n') as stream: stream.write(json.dumps(args) + '\\n')\n"
                "locks = json.loads(os.environ['TEST_LOCKS'])\n"
                "if 'update-python' in args:\n"
                "    for name in locks: pathlib.Path(name).write_bytes(b'final resolution\\n')\n"
                "if 'osv' in args:\n"
                "    selected = args[args.index('osv')+1:]\n"
                "    assert selected == locks, selected\n"
                "    if os.environ.get('TEST_FINAL'):\n"
                "        assert all(pathlib.Path(name).read_bytes() == b'final resolution\\n' for name in selected)\n"
                "    sys.exit(int(os.environ.get('TEST_AUDIT_FAILURE', '0')))\n",
                encoding="utf-8",
                newline="\n",
            )
            locks = ["uv.lock", "tooling/scanner/uv.lock", "Cargo.lock", "fixtures/extra root/Cargo.lock"]
            for name in locks:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"old resolution\n")
            (root / "Cargo.toml").write_bytes(b"[workspace]\nmembers=[]\n")
            source = template("justfile").replace('(security-osv "uv.lock")', "(security-osv " + " ".join(json.dumps(name) for name in locks) + ")")
            (root / "justfile").write_text(justfile_with_uv_launcher(source, sys.executable, str(recorder)), encoding="utf-8", newline="\n")
            for recipe in ("audit", "security", "update-dependencies", "update", "update-tools"):
                for failure in (0, 1, 23, 124):
                    with subtests.test(recipe=recipe, failure=failure):
                        (root / "calls.jsonl").unlink(missing_ok=True)
                        env = os.environ | {"TEST_LOCKS": json.dumps(locks), "TEST_AUDIT_FAILURE": str(failure)}
                        if recipe in {"update", "update-dependencies"}:
                            env["TEST_FINAL"] = "1"
                        result = subprocess.run(
                            [resolve_executable("just"), "--justfile", str(root / "justfile"), recipe],
                            cwd=root,
                            env=env,
                            capture_output=True,
                            text=True,
                            check=False,
                            timeout=30,
                        )
                        assert result.returncode == (0 if recipe == "update-tools" else failure), result.stderr
                        calls = [json.loads(line) for line in (root / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
                        audits = [call for call in calls if "osv" in call]
                        assert len(audits) == (0 if recipe == "update-tools" else 1)
                        if recipe in {"update", "update-dependencies"}:
                            assert calls[-1] is audits[0]
                            assert sum("update-python" in call for call in calls) == 1
                            assert sum("update-uv" in call for call in calls) == int(recipe == "update")
                        assert any("secrets" in call for call in calls) == (recipe == "security" and failure == 0)

            (root / "calls.jsonl").unlink()
            for name in locks:
                (root / name).write_bytes(b"before supplier adoption\n")
            result = subprocess.run(
                [resolve_executable("just"), "--justfile", str(root / "justfile"), "supplier_update=tooling", "update"],
                cwd=root,
                env=os.environ | {"TEST_LOCKS": json.dumps(locks), "TEST_FINAL": "1"},
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            calls = [json.loads(line) for line in (root / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
            update = [call for call in calls if "update-python" in call]
            audits = [call for call in calls if "osv" in call]
            assert len(audits) == 1
            assert calls[-1] is audits[0]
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
