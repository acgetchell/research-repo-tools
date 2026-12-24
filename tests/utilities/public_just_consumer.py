"""Native Just inspection contract, also run from installed wheel and sdist."""

import os
import subprocess
import tempfile
from importlib.metadata import version
from pathlib import Path

import pytest

from research_repo_tools.changelog import template
from research_repo_tools.just_inspect import dry_run, inspect_justfile
from research_repo_tools.process import ExecutableNotFoundError, resolve_executable
from tests.doubles import raises, scripted, substitute


class TestJustInspection:
    @pytest.fixture(autouse=True)
    def prepare_just_inspection(self, resources):
        self.temporary = tempfile.TemporaryDirectory(prefix="Just consumer 分析 ")
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.just = resolve_executable("just")
        self.file = self.root / "commands" / "commands with spaces.just"
        self.file.parent.mkdir()
        self.file.write_text(
            'value := env("RRT_JUST_VALUE")\n'
            "alias preview := render\n"
            "prepare:\n    echo prepared > forbidden.txt\n"
            'render label="default": prepare\n    echo "{{value}}" "{{label}}" >> forbidden.txt\n'
            'location:\n    echo "{{invocation_directory_native()}}"\n',
            encoding="utf-8",
            newline="\n",
        )

    def test_metadata_preserves_native_parameters_dependencies_and_aliases(self):
        snapshot = inspect_justfile(self.root, justfile=self.file.relative_to(self.root), executable=self.just)
        assert set(snapshot.recipes) == {"prepare", "render", "location"}
        recipe = snapshot.recipes["render"]
        assert recipe["parameters"][0]["name"] == "label"
        assert recipe["parameters"][0]["default"] == "default"
        assert [item["recipe"] for item in recipe["dependencies"]] == ["prepare"]
        assert snapshot.aliases == {"preview": "render"}
        (self.root / "justfile").write_bytes(self.file.read_bytes())
        assert inspect_justfile(self.root) == snapshot
        assert not (self.root / "forbidden.txt").exists()

    def test_unreadable_nested_metadata_raises_value_error(self):
        version_probe = subprocess.CompletedProcess([], 0, f"just {version('rust-just')}", "")
        dump = subprocess.CompletedProcess([], 0, "{}", "")
        exhausted = RecursionError("native JSON decoder exhausted its stack")
        with (
            substitute("research_repo_tools.just_inspect.run_command", scripted([version_probe, dump])),
            substitute("research_repo_tools._strict_json.loads", raises(exhausted)),
            pytest.raises(ValueError, match="invalid Just JSON metadata") as failure,
        ):
            inspect_justfile(self.root, justfile=self.file)
        assert failure.value.__cause__ is exhausted

    def test_native_dry_run_preserves_arguments_and_does_not_run_bodies(self):
        before = dict(os.environ)
        original = self.file.read_bytes()
        for argument in ("spaces and 分析", "--help", 'literal "quote"', ""):
            result = dry_run(
                self.root,
                "preview",
                [argument],
                justfile=self.file,
                executable=self.just,
                env={**os.environ, "RRT_JUST_VALUE": "child-only"},
            )
            assert (result.returncode, result.stdout) == (0, "")
            assert f'echo "child-only" "{argument}"' in result.stderr
            assert result.stderr.index("echo prepared") < result.stderr.index('echo "child-only"')
            assert not (self.root / "forbidden.txt").exists()
        assert self.file.read_bytes() == original
        assert dict(os.environ) == before
        location = dry_run(self.root, "location", justfile=self.file, executable=self.just, env={**os.environ, "RRT_JUST_VALUE": "present"})
        assert Path(location.stderr.strip().removeprefix('echo "').removesuffix('"')) == self.root

    def test_native_evaluation_and_errors_are_not_hidden_by_dry_run(self):
        env = {key: value for key, value in os.environ.items() if key != "RRT_JUST_VALUE"}
        with pytest.raises(subprocess.CalledProcessError) as raised:
            dry_run(self.root, "render", justfile=self.file, executable=self.just, env=env)
        assert b"RRT_JUST_VALUE" in raised.value.stderr
        env["RRT_JUST_VALUE"] = "present"
        with pytest.raises(subprocess.CalledProcessError):
            dry_run(self.root, "render", ["too", "many"], justfile=self.file, executable=self.just, env=env)
        assert not (self.root / "forbidden.txt").exists()

    def test_dry_run_rejects_additional_recipe_invocations(self, subtests):
        for recipe, arguments in (("location", ["prepare"]), ("preview", ["label", "location"])):
            with subtests.test(recipe=recipe), pytest.raises(subprocess.CalledProcessError):
                dry_run(self.root, recipe, arguments, justfile=self.file, executable=self.just, env={**os.environ, "RRT_JUST_VALUE": "present"})
        assert not (self.root / "forbidden.txt").exists()

    def test_missing_inputs_and_executables_fail_explicitly(self, subtests):
        with pytest.raises(ValueError, match="Justfile does not exist"):
            inspect_justfile(self.root)
        with pytest.raises(ExecutableNotFoundError):
            inspect_justfile(self.root, justfile=self.file, executable=self.root / "missing-just")
        for recipe in ("", "value=override", "bad\0name"):
            with subtests.test(recipe=recipe), pytest.raises(ValueError):
                dry_run(self.root, recipe, justfile=self.file, executable=self.just)

    def test_packaged_cleanup_recipes_preserve_arguments_without_running_cleanup(self, subtests):
        justfile = self.root / "justfile"
        justfile.write_text(template("justfile"), encoding="utf-8", newline="\n")
        shard = self.root / ".coverage.worker"
        shard.write_bytes(b"preserve")
        for recipe, command in (("clean", "clean"), ("clean-coverage", "coverage clean")):
            with subtests.test(recipe=recipe):
                result = dry_run(self.root, recipe, ["--apply"], executable=self.just)
                assert f'research-repo-tools {command} "$@"' in result.stderr
                if recipe == "clean":
                    assert "uv run --no-cache --locked --no-sync --no-python-downloads" in result.stderr
                assert shard.read_bytes() == b"preserve"
