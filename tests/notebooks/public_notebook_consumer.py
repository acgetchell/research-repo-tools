"""Public notebook review contracts, also run from installed wheel and sdist."""

import ast
import contextlib
import io
import json
import sys
import tempfile
import unittest
import warnings
from dataclasses import replace
from pathlib import Path
from typing import Any, override
from unittest.mock import patch

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research_repo_tools.cli import main
from tests.fixtures.notebooks import code


class Consumer(unittest.TestCase):
    @override
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="notebook consumer ")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.path = self.root / "analysis with spaces.ipynb"

    def write(self, cells, *, minor=5):
        self.path.write_bytes((json.dumps({"nbformat": 4, "nbformat_minor": minor, "metadata": {}, "cells": cells}) + "\r\n").encode("utf-8"))
        return self.path.read_bytes()

    def run_cli(self, action, *options):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main(["--root", str(self.root), "notebooks", action, self.path.name, *options])
        return status, out.getvalue(), err.getvalue()

    def configure(self, advice):
        (self.root / "pyproject.toml").write_text(
            '[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks.advice]\n' + advice,
            encoding="utf-8",
            newline="\n",
        )


class TestExecutionPreflight(Consumer):
    def test_installed_notebook_extra_resolves_node_annotations(self):
        from typing import get_type_hints

        from nbformat import NotebookNode

        from research_repo_tools import notebooks

        for owner in (notebooks.Notebook, notebooks.clear_node, notebooks.generated_state, notebooks.serialize):
            with self.subTest(owner=owner.__name__):
                self.assertIs(get_type_hints(owner)["node"], NotebookNode)

    @override
    def setUp(self):
        super().setUp()
        self.path = self.root / "notebooks" / "analysis with spaces.ipynb"
        self.path.parent.mkdir()
        self.write([code("raise AssertionError('must not execute')\n")])
        (self.root / "pyproject.toml").write_bytes(b'[project]\r\nrequires-python=">=3.15"\r\n')

    def assert_execution_rejected(self, paths, *, output_dir, message):
        entries = set(self.root.rglob("*"))
        originals = {path: path.read_bytes() for path in entries if path.is_file()}
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("research_repo_tools.notebooks.runtime", side_effect=AssertionError("runtime inspected before preflight")) as runtime,
            patch("research_repo_tools.notebooks._execute", side_effect=AssertionError("kernel started before preflight")) as execute,
            patch("research_repo_tools.files.replace_many", side_effect=AssertionError("files published before preflight")) as publish,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            status = main(["--root", str(self.root), "notebooks", "execute", *map(str, paths), "--output-dir", output_dir])
        self.assertEqual(status, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn(message, err.getvalue())
        runtime.assert_not_called()
        execute.assert_not_called()
        publish.assert_not_called()
        self.assertEqual(set(self.root.rglob("*")), entries)
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)

    def test_clear_preserves_a_notebook_edited_before_publication(self):
        from research_repo_tools import files

        before = code("value = 'original'\n")
        self.write([{**before, "execution_count": 1}])
        original_publish = files.replace_many
        edit = {**before, "source": "value = 'concurrent edit'\n", "execution_count": 2}
        concurrent_payload = None

        def publish(updates, **kwargs):
            nonlocal concurrent_payload
            concurrent_payload = self.write([edit])
            return original_publish(updates, **kwargs)

        errors = io.StringIO()
        with patch.object(files, "replace_many", side_effect=publish), contextlib.redirect_stderr(errors):
            status = main(["--root", str(self.root), "notebooks", "clear", str(self.path)])
        self.assertEqual(status, 1, errors.getvalue())
        self.assertIn("changed before publication", errors.getvalue())
        self.assertIsNotNone(concurrent_payload)
        self.assertEqual(self.path.read_bytes(), concurrent_payload)

    def test_output_root_and_all_ancestors_are_checked_before_any_kernel(self):
        second = self.path.parent / "blocked" / "second.ipynb"
        second.parent.mkdir()
        second.write_bytes(self.path.read_bytes())
        cases = (
            ("pyproject.toml", self.root / "pyproject.toml"),
            ("file-output/missing/output", self.root / "file-output"),
            ("nested-output", self.root / "nested-output/notebooks/blocked"),
        )
        for output_dir, blocker in cases:
            with self.subTest(output_dir=output_dir):
                if not blocker.exists():
                    blocker.parent.mkdir(parents=True, exist_ok=True)
                    blocker.write_bytes(b"preserve blocker\r\n\x00\xff")
                self.assertTrue(blocker.is_file())
                if output_dir == "nested-output":
                    prior = blocker.parent / self.path.name
                    prior.write_bytes(b"previous notebook artifact\r\n")
                    prior.with_suffix(".report.json").write_bytes(b"previous report\r\n")
                self.assert_execution_rejected([self.path, second], output_dir=output_dir, message="notebook artifact parent is not a directory")

    def test_portable_case_and_unicode_selections_fail_on_every_filesystem(self):
        for names in (("Analysis.ipynb", "analysis.ipynb"), ("caf\u00e9.ipynb", "cafe\u0301.ipynb")):
            with self.subTest(names=names):
                first, alias = (self.path.parent / name for name in names)
                first.write_bytes(self.path.read_bytes())
                if alias.exists():
                    # Native case/normalization-insensitive volumes expose the
                    # same source through both spellings; do not rewrite it.
                    self.assertTrue(first.samefile(alias))
                else:
                    # Distinct entries still collide under the portable policy.
                    alias.write_bytes(first.read_bytes())
                    self.assertFalse(first.samefile(alias))
                self.assert_execution_rejected([first, alias], output_dir="artifacts", message="duplicate target paths")

    def test_portable_artifact_alias_of_another_source_fails_before_execution(self):
        other = self.root / "ARTIFACTS" / "notebooks" / self.path.name
        other.parent.mkdir(parents=True)
        other.write_bytes(self.path.read_bytes())
        self.assert_execution_rejected([self.path, other], output_dir="artifacts", message="duplicate target paths")

    def test_all_notebook_and_report_targets_are_checked_together(self):
        other = self.root / "other" / self.path.name
        other.parent.mkdir()
        other.write_bytes(self.path.read_bytes())
        destination = self.root / "artifacts"
        real_parent = destination / "other"
        real_parent.mkdir(parents=True)
        linked_parent = destination / "notebooks"
        try:
            linked_parent.symlink_to(real_parent, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                self.skipTest(f"native symlink privilege unavailable: {error}")
            raise
        self.assertTrue(linked_parent.is_symlink())
        self.assertEqual(linked_parent.resolve(), real_parent)
        prior = real_parent / self.path.name
        prior.write_bytes(b"previous notebook artifact\r\n")
        prior.with_suffix(".report.json").write_bytes(b"previous report\r\n")
        self.assert_execution_rejected([self.path, other], output_dir="artifacts", message="duplicate target paths")


class TestInspection(Consumer):
    def test_counts_physical_source_lines_in_string_and_array_cells(self):
        self.write([code(""), code(["x = 'a\u2028b\x85c'\r", "\ny = 1\rz = 2"], "mixed"), code("\n\n", "blank")])
        status, out, err = self.run_cli("inspect", "--json", "--no-preview")
        self.assertEqual((status, err), (0, ""))
        self.assertEqual([cell["source_lines"] for cell in json.loads(out)["notebooks"][0]["cells"]], [0, 3, 2])

    def test_one_shot_selection_is_inspected_and_empty_selection_is_rejected(self):
        from research_repo_tools.notebook_inspect import inspect

        self.write([code()])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            inspect(iter([self.path]), as_json=True)
        self.assertEqual([item["path"] for item in json.loads(out.getvalue())["notebooks"]], [str(self.path)])
        with self.assertRaisesRegex(ValueError, "at least one"):
            inspect(iter(()), as_json=True)

    def test_invalid_output_policy_fails_before_notebook_inspection(self):
        from research_repo_tools import notebooks

        outputs = json.loads('"typo"')
        with patch.object(notebooks, "selected", side_effect=AssertionError("must reject policy before reading notebooks")):
            with self.assertRaisesRegex(ValueError, "notebooks.outputs must be clear or preserve"):
                notebooks.check([self.path], outputs=outputs)

    def test_notebook_settings_construction_and_replacement_preserve_policies(self):
        from research_repo_tools.config import NotebookSettings

        defaults = NotebookSettings()
        self.assertEqual(defaults.outputs, "clear")
        self.assertEqual(replace(defaults, outputs="preserve").outputs, "preserve")
        # Deliberately malformed runtime inputs from untyped callers.
        cases: tuple[tuple[dict[str, Any], str], ...] = (
            ({"outputs": "typo"}, "notebooks.outputs"),
            ({"timeout": 0}, "notebooks.timeout"),
            ({"timeout": True}, "notebooks.timeout"),
            ({"prohibit_installs": "false"}, "notebooks.prohibit-installs"),
            ({"group": ""}, "notebooks.group"),
            ({"cwd": ""}, "notebooks.cwd"),
            ({"output_dir": ""}, "notebooks.output-dir"),
            ({"advice": {}}, "notebooks.advice"),
            ({"lab": {}}, "notebooks.lab"),
            ({"reset": {}}, "notebooks.reset"),
        )
        for changes, message in cases:
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(ValueError, message):
                    NotebookSettings(**changes)
                with self.assertRaisesRegex(ValueError, message):
                    replace(defaults, **changes)

    def test_nested_notebook_settings_retain_invariants_and_own_collections(self):
        from research_repo_tools.config import NotebookAdvice, NotebookLab, NotebookReset

        rules = json.loads('["E", "F"]')
        paths = json.loads('["notebooks"]')
        advice, reset = NotebookAdvice(ruff_rules=rules), NotebookReset(sources=paths, scratch=paths, checkpoints=paths)
        rules.append("invalid rule")
        paths.append("\0")
        self.assertEqual(advice.ruff_rules, ("E", "F"))
        self.assertEqual((reset.sources, reset.scratch, reset.checkpoints), (("notebooks",),) * 3)
        cases: tuple[tuple[Any, dict[str, Any], str], ...] = (
            (NotebookAdvice, {"descriptive_ids": "false"}, "descriptive-ids"),
            (NotebookAdvice, {"strict": 1}, "strict"),
            (NotebookAdvice, {"subprocess_timeout": "true"}, "subprocess-timeout"),
            (NotebookAdvice, {"ruff_rules": ["F", "F"]}, "distinct"),
            (NotebookAdvice, {"ruff_rules": ["invalid rule"]}, "Ruff rule codes"),
            (NotebookLab, {"browser": "false"}, "browser"),
            (NotebookLab, {"scratch_dir": ""}, "scratch-dir"),
            (NotebookReset, {"sources": ["notebooks", "notebooks"]}, "distinct"),
            (NotebookReset, {"scratch": "target"}, "literal paths"),
            (NotebookReset, {"checkpoints": ["\0"]}, "literal paths"),
        )
        for constructor, changes, message in cases:
            with self.subTest(constructor=constructor.__name__, changes=changes):
                with self.assertRaisesRegex(ValueError, message):
                    constructor(**changes)
                with self.assertRaisesRegex(ValueError, message):
                    replace(constructor(), **changes)

    def test_repair_inventory_preserves_positions_existing_ids_bytes_and_privacy(self):
        missing = code(["secret source\n", "second line\n"])
        del missing["id"]
        missing["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "private stored output"}]
        missing["execution_count"] = 7
        original = self.write([missing, code(cell_id="reused"), code(cell_id="reused"), code(cell_id="invalid id"), None], minor=2)
        status, out, err = self.run_cli("inspect", "--json", "--no-preview")
        self.assertEqual((status, err), (0, ""))
        self.assertNotIn("secret source", out)
        self.assertNotIn("private stored output", out)
        report = json.loads(out)
        self.assertEqual(report["schema"], 1)
        notebook = report["notebooks"][0]
        self.assertEqual(notebook["path"], str(self.path))
        self.assertTrue(notebook["problems"])
        cells = notebook["cells"]
        self.assertEqual([cell["number"] for cell in cells], [1, 2, 3, 4, 5])
        self.assertEqual([cell["id_status"] for cell in cells], ["missing", "existing", "duplicate", "invalid", "missing"])
        self.assertIsNone(cells[0]["id"])
        self.assertEqual(cells[3]["id"], "invalid id")
        self.assertEqual((cells[0]["source_lines"], cells[0]["output_count"], cells[0]["execution_count"]), (2, 1, 7))
        self.assertNotIn("preview", cells[0])
        self.assertEqual(self.path.read_bytes(), original)
        status, out, err = self.run_cli("inspect")
        self.assertEqual(status, 0, err)
        self.assertIn("secret source second line", out)
        self.assertIn("cell 5", out)
        self.assertIn("(missing)", out)
        self.assertNotIn("private stored output", out)
        self.assertEqual(self.path.read_bytes(), original)

    def test_malformed_fields_are_reported_without_serializing_arbitrary_values(self):
        private = {"sensitive": "must not leak"}
        original = self.write([{"cell_type": private, "id": private, "source": [private], "metadata": []}, code()])
        status, out, err = self.run_cli("inspect", "--json")
        self.assertEqual((status, err), (0, ""))
        self.assertNotIn("must not leak", out)
        cell = json.loads(out)["notebooks"][0]["cells"][0]
        self.assertEqual(cell["id_status"], "invalid")
        self.assertIsNone(cell["source_lines"])
        self.assertGreaterEqual(len(cell["problems"]), 4)
        self.assertEqual(self.path.read_bytes(), original)

    def test_unreadable_or_ambiguous_input_fails_without_partial_json(self):
        for raw in (
            b'{"nbformat":4,"nbformat":4,"cells":[]}',
            b'{"nbformat":4,"cells":[],"value":1e999}',
            b'{"nbformat":4,"cells":[],"value":NaN}',
            b'{"nbformat":3,"cells":[]}',
            b'{"nbformat":4,"cells":{}}',
            b"\xff",
            b"{",
        ):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                status, out, err = self.run_cli("inspect", "--json")
                self.assertEqual((status, out), (1, ""))
                self.assertIn(str(self.path), err)
                self.assertEqual(self.path.read_bytes(), raw)
        self.write([code()])
        status, out, err = self.run_cli("inspect", "missing.ipynb", "--json")
        self.assertEqual((status, out), (1, ""))

    def test_duplicate_keys_never_expose_private_payloads(self):
        for field in ("source", "metadata", "outputs"):
            with self.subTest(field=field):
                private = '{"private marker":1,"private marker":2}'
                value = '[{"data":{"application/json":' + private + "}}]" if field == "outputs" else private
                raw = ('{"nbformat":4,"cells":[{"' + field + '":' + value + "}]}").encode()
                self.path.write_bytes(raw)
                status, out, err = self.run_cli("inspect", "--json", "--no-preview")
                self.assertEqual((status, out), (1, ""))
                self.assertIn("duplicate JSON key", err)
                self.assertNotIn("private marker", err)
                self.assertEqual(self.path.read_bytes(), raw)

    def test_non_finite_numbers_never_expose_private_payloads(self):
        for field in ("source", "metadata", "outputs"):
            for token in ("8675309123456789e999", "-8675309123456789e999", "NaN", "Infinity", "-Infinity"):
                with self.subTest(field=field, token=token):
                    private = '{"private marker":' + token + "}"
                    value = '[{"data":{"application/json":' + private + "}}]" if field == "outputs" else private
                    raw = ('{"nbformat":4,"cells":[{"' + field + '":' + value + "}]}").encode()
                    self.path.write_bytes(raw)
                    status, out, err = self.run_cli("inspect", "--json", "--no-preview")
                    self.assertEqual((status, out), (1, ""))
                    self.assertIn("non-finite JSON number", err)
                    self.assertNotIn(token, err)
                    self.assertNotIn("private marker", err)
                    self.assertEqual(self.path.read_bytes(), raw)

    def test_unicode_strings_are_validated_without_exposing_private_values(self):
        for fields in (
            {"metadata": {"private marker": "\ud800"}},
            {"metadata": {"\udfff": "private marker"}},
            {"source": "\ud800"},
            {"source": ["\udfff"]},
            {"outputs": [{"output_type": "stream", "name": "stdout", "text": "\ud800"}]},
        ):
            with self.subTest(fields=list(fields)):
                original = self.write([{**code(), **fields}])
                status, out, err = self.run_cli("inspect", "--json", "--no-preview")
                self.assertEqual((status, out), (1, ""))
                self.assertIn("unpaired Unicode surrogate", err)
                self.assertNotIn("private marker", err)
                self.assertEqual(self.path.read_bytes(), original)
        original = self.write([code('text = "😀"')])
        self.assertIn(b"\\ud83d\\ude00", original)
        status, out, err = self.run_cli("inspect", "--json")
        self.assertEqual((status, err), (0, ""))
        self.assertIn("😀", json.loads(out)["notebooks"][0]["cells"][0]["preview"])
        self.assertEqual(self.path.read_bytes(), original)


class TestAdvice(Consumer):
    def test_invalid_unicode_is_rejected_before_notebook_execution(self):
        self.path = self.root / "notebooks" / "invalid.ipynb"
        self.path.parent.mkdir()
        cell = code("raise AssertionError('must not execute')")
        cell["metadata"] = {"private marker": "\ud800"}
        original = self.write([cell])
        out, err = io.StringIO(), io.StringIO()
        with patch("research_repo_tools.notebooks._execute") as execute, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main(["--root", str(self.root), "notebooks", "execute", str(self.path)])
        self.assertEqual(status, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("unpaired Unicode surrogate", err.getvalue())
        self.assertNotIn("private marker", err.getvalue())
        execute.assert_not_called()
        self.assertFalse((self.root / "target").exists())
        self.assertEqual(self.path.read_bytes(), original)

    def test_generated_and_positional_identity_are_only_advice(self):
        original = self.write(
            [
                {"cell_type": "markdown", "id": "a0b1c2d3", "metadata": {}, "source": "# Introduction"},
                code(cell_id="cell-2"),
                code(cell_id="calculate-value"),
            ]
        )
        self.assertEqual(self.run_cli("check")[0], 0)
        status, out, err = self.run_cli("advise")
        self.assertEqual(status, 0, err)
        self.assertIn("cell 1 (a0b1c2d3)", err)
        self.assertIn("cell 2 (cell-2)", err)
        self.assertNotIn("cell 3", err)
        self.assertEqual(self.run_cli("advise", "--strict")[0], 1)
        self.configure("descriptive-ids=false\nstrict=true\n")
        self.assertEqual(self.run_cli("advise")[0], 0)
        self.assertEqual(self.path.read_bytes(), original)

    def test_native_ruff_annotations_exceptions_and_consumer_library_policy(self):
        self.configure(
            'ruff-rules=["ANN001", "ANN201", "BLE001", "TID251"]\n'
            "[tool.ruff.lint.flake8-tidy-imports.banned-api]\n"
            '"pandas"={msg="Prefer Polars for this project"}\n"csv"={msg="Prefer Polars for this project"}\n'
        )
        original = self.write(
            [code("import pandas as pd\nimport csv\n\ndef calculate(value):\n    try:\n        return value + 1\n    except Exception:\n        return 0\n")]
        )
        status, out, err = self.run_cli("advise")
        self.assertEqual(status, 0, err)
        for message in ("ANN001", "ANN201", "BLE001", "TID251", "Prefer Polars", "cell 1 (calculate-value)"):
            self.assertIn(message, err)
        self.assertEqual(self.run_cli("advise", "--strict")[0], 1)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse((self.root / ".ruff_cache").exists())
        self.configure("descriptive-ids=false\n")
        self.assertEqual(self.run_cli("advise")[2], "")

    def test_magic_skips_are_informational_and_no_cell_can_execute(self):
        self.configure('descriptive-ids=false\nsubprocess-timeout=true\nruff-rules=["ANN"]\nstrict=true\n')
        sentinel = self.root / "must-not-exist"
        original = self.write(
            [
                code(f"from pathlib import Path\nPath({str(sentinel)!r}).touch()\n", "side-effect"),
                code('%matplotlib inline\nsubprocess.run(["tool"])', "magic"),
                code("%%bash\nthis is not Python {", "foreign"),
                code("result = !printf example", "shell"),
                code('text = """\n%this is a string\nsubprocess.run([])\n"""', "literal"),
            ]
        )
        status, out, err = self.run_cli("advise")
        self.assertEqual(status, 0, err)
        self.assertEqual(sum(line.startswith("INFO ") and "ruff advice:" not in line for line in err.splitlines()), 3)
        self.assertNotIn("WARNING", err)
        self.assertFalse(sentinel.exists())
        self.assertEqual(self.path.read_bytes(), original)

    def test_timeout_advice_is_opt_in_and_distinguishes_explicit_bounds(self):
        original = self.write(
            [code('import subprocess\nsubprocess.run(["tool"])\n"Δ"; subprocess.check_output(["tool"], timeout=None)\nsubprocess.run(["tool"], timeout=10)\n')]
        )
        self.assertEqual(self.run_cli("advise")[2], "")
        self.configure("subprocess-timeout=true\n")
        status, out, err = self.run_cli("advise", "--strict")
        self.assertEqual(status, 1)
        self.assertEqual(err.count("WARNING"), 2)
        self.assertIn("(calculate-value):2:1", err)
        self.assertIn("(calculate-value):3:6", err)
        self.assertEqual(self.path.read_bytes(), original)

    def test_timeout_advice_suppresses_parser_warnings_without_skipping_valid_cells(self):
        source = r'pattern = "\q"' + '\nsubprocess.run(["tool"])\n'
        with warnings.catch_warnings(record=True, action="always", category=SyntaxWarning) as emitted:
            ast.parse(source)
        self.assertEqual([item.category for item in emitted], [SyntaxWarning])
        self.configure("descriptive-ids=false\nsubprocess-timeout=true\n")
        original = self.write([code(source), code("if True print(1)", "invalid-syntax")])
        for action in ("always", "error"):
            with self.subTest(action=action):
                with warnings.catch_warnings(record=True, action=action, category=SyntaxWarning) as emitted:
                    status, out, err = self.run_cli("advise", "--strict")
                    self.assertEqual(emitted, [])
                    # The caller's warning policy still applies after advice.
                    if action == "error":
                        with self.assertRaises(SyntaxError):
                            ast.parse(source)
                    else:
                        ast.parse(source)
                        self.assertEqual([item.category for item in emitted], [SyntaxWarning])
                self.assertEqual(status, 1)
                self.assertIn("cell 1 (calculate-value):2:1: subprocess-timeout", err)
                self.assertEqual(err.count("WARNING"), 1)
                self.assertEqual(err.count("INFO"), 1)
                self.assertIn("cell 2 (invalid-syntax): plain-AST timeout advice skipped", err)
                self.assertIn("1 advisory warning(s), 1 skipped cell(s)", out)
                self.assertNotIn("SyntaxWarning", err)
                self.assertEqual(self.path.read_bytes(), original)

    def test_invalid_ruff_configuration_and_syntax_are_always_errors(self):
        self.configure('ruff-rules=["NOTARULE999"]\n')
        self.write([code()])
        status, out, err = self.run_cli("advise")
        self.assertEqual(status, 1)
        self.assertIn("ERROR", err)
        self.configure('ruff-rules=["ANN"]\n')
        self.write([code("if True print(1)")])
        status, out, err = self.run_cli("advise")
        self.assertEqual(status, 1)
        self.assertIn("invalid-syntax", err)

    def test_inspection_does_not_weaken_strict_commands(self):
        broken = code()
        del broken["id"]
        original = self.write([broken], minor=2)
        self.assertEqual(self.run_cli("inspect")[0], 0)
        for action in ("advise", "check", "clear", "execute", "lint"):
            with self.subTest(action=action):
                status, out, err = self.run_cli(action)
                self.assertEqual(status, 1)
                self.assertIn("nbformat 4.5", err)
                self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse((self.root / "target").exists())


class TestIdPattern(Consumer):
    def test_configured_pattern_cli_override_and_broad_default_preserve_existing_ids(self):
        original = self.write([code("value = 1", cell_id="Calculate_Value")])
        status, _out, err = self.run_cli("lint")
        self.assertEqual(status, 0, err)
        (self.root / "pyproject.toml").write_text(
            "[tool.research-repo-tools.notebooks]\nid-pattern='[a-z0-9]+(?:-[a-z0-9]+)*'\n",
            encoding="utf-8",
            newline="\n",
        )
        status, out, err = self.run_cli("lint")
        self.assertEqual((status, out), (1, ""))
        self.assertIn("cell 1 (Calculate_Value): id-pattern", err)
        status, _out, err = self.run_cli("lint", "--id-pattern", "[A-Za-z_]+")
        self.assertEqual(status, 0, err)
        self.assertEqual(self.path.read_bytes(), original)
        original = self.write([code("value = 1", cell_id="calculate-value")])
        status, _out, err = self.run_cli("lint")
        self.assertEqual(status, 0, err)
        self.assertEqual(self.path.read_bytes(), original)


class TestInstallPolicy(Consumer):
    def test_literal_wrappers_and_option_values_retain_diagnostics_and_readonly_commands(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        installing = [
            "!python -m uv sync",
            "!python -m uv pip install never-executed",
            "!uv run pip install never-executed",
            "!python -I -m pip install never-executed",
            "!python -Im pip install never-executed",
            "!python -Impip install never-executed",
            "!python -P -m pip install never-executed",
            "!python -Pmpip install never-executed",
            "!uv run -m pip install never-executed",
            "!uv run --module --no-sync uv pip install never-executed",
            "%pip --log info install never-executed",
            "!python3.15 -W ignore -X utf8 -m uv run --python 3.15 python -m pip install never-executed",
            r'!"C:\Program Files\Python\python.exe" -I -m uv pip install never-executed',
            "!py -3.15 -m pip install never-executed",
            "%%bash\npython -m uv pip install never-executed",
            "import subprocess\nsubprocess.run(['python', '-I', '-m', 'uv', '--directory', 'info', 'pip', 'install', 'never-executed'])",
        ]
        original = self.write([code(source, f"wrapper-{index}") for index, source in enumerate(installing, 1)])
        status, _out, err = self.run_cli("lint")
        self.assertEqual(status, 1, err)
        self.assertEqual(err.count("dependency-install"), len(installing), err)
        for index, source in enumerate(installing, 1):
            self.assertIn(f"cell {index} (wrapper-{index}):{len(source.splitlines())}:1: dependency-install", err)
        self.assertEqual(self.path.read_bytes(), original)

        readonly = [
            "!pip list",
            "!python -m uv pip list",
            "!python -Im pip list",
            "!python -Impip show install",
            "!python -P -m pip list",
            "!python -Pmpip show install",
            "!uv run -m pip list",
            "!uv run --module uv pip list",
            "!uv run --directory -m echo pip install never-executed",
            "!uv run -- --module pip install never-executed",
            "%pip --log install list",
            "%pip --log info show install",
            "!uv --directory install pip list",
            "!uv run --with install python -c 'print(1)'",
            "!uv run pip show install",
            '# !python -m uv sync\nmessage = "!python -m uv pip install never-executed"',
        ]
        original = self.write([code(source, f"readonly-{index}") for index, source in enumerate(readonly, 1)])
        status, _out, err = self.run_cli("lint")
        self.assertEqual(status, 0, err)
        self.assertNotIn("dependency-install", err)
        self.assertEqual(self.path.read_bytes(), original)

    def test_unicode_string_separators_preserve_installed_policy_line_numbers(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        for separator in ("\f", "\x85", "\u2028", "\u2029"):
            with self.subTest(separator=repr(separator)):
                source = f'message = "before{separator}after"\nexample = "!pip install ignored"\n!pip install never-executed'
                original = self.write([code(source, "physical-lines")])
                status, _out, err = self.run_cli("lint")
                self.assertEqual(status, 1, err)
                self.assertIn("cell 1 (physical-lines):3:1: dependency-install", err)
                self.assertEqual(err.count("dependency-install"), 1, err)
                self.assertEqual(self.path.read_bytes(), original)

    def test_positional_and_truthy_shell_arguments_are_checked_without_execution(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        for windows in (False, True):
            for function in ("Popen", "run"):
                for shell in (False, True):
                    source = (
                        f"import subprocess\n\nsubprocess.{function}(\n"
                        '    "echo safe & pip install never-executed",\n'
                        "    -1,\n    None,\n    None,\n    None,\n    None,\n    None,\n    True,\n"
                        f"    {shell},\n" + ("    check=True,\n    timeout=10,\n" if function == "run" else "") + ")"
                    )
                    with self.subTest(windows=windows, function=function, shell=shell), patch("research_repo_tools.notebook_policy._WINDOWS", windows):
                        original = self.write([code(source, "positional-shell")])
                        status, _out, err = self.run_cli("lint")
                        self.assertEqual("dependency-install" in err, bool(shell))
                        self.assertEqual(status, int(shell), err)
                        self.assertEqual(self.path.read_bytes(), original)
            source = 'import subprocess\n\nsubprocess.Popen("echo safe & pip install never-executed", shell=1)'
            with self.subTest(windows=windows, keyword=True), patch("research_repo_tools.notebook_policy._WINDOWS", windows):
                original = self.write([code(source, "truthy-shell")])
                status, _out, err = self.run_cli("lint")
                self.assertEqual(status, 1, err)
                self.assertIn("cell 1 (truthy-shell):3:1: dependency-install", err)
                self.assertEqual(self.path.read_bytes(), original)

    def test_host_shell_and_direct_string_commands_have_distinct_install_rules(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        for windows in (False, True):
            cases = (
                ("!echo # harmless & pip install never-executed", windows),
                ("%%bash\necho # harmless & pip install never-executed", False),
                (
                    "import subprocess\n\nsubprocess.run(\n    'python -c \"print(1)\" & pip install never-executed',\n    check=True,\n    timeout=10,\n)",
                    False,
                ),
                ('import subprocess\n\nsubprocess.run("pip install never-executed", check=True, timeout=10)', windows),
            )
            for source, expected in cases:
                with self.subTest(windows=windows, source=source), patch("research_repo_tools.notebook_policy._WINDOWS", windows):
                    original = self.write([code(source, "native-command-grammar")])
                    status, _out, err = self.run_cli("lint")
                    self.assertEqual("dependency-install" in err, expected)
                    self.assertEqual(status, int(expected), err)
                    self.assertEqual(self.path.read_bytes(), original)

    def test_shell_comments_and_windows_quoted_carets_preserve_install_boundaries(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        cases = (
            (False, "!echo ok;# comment; pip install never-executed", False),
            (False, "import os\nos.system('echo ok # comment; pip install ignored\\npip install never-executed')", True),
            (True, "import os\nos.system('echo \"^\" & pip install never-executed')", True),
        )
        for windows, source, expected in cases:
            with self.subTest(windows=windows, source=source), patch("research_repo_tools.notebook_policy._WINDOWS", windows):
                original = self.write([code(source, "shell-boundaries")])
                status, _out, err = self.run_cli("lint")
                self.assertEqual("dependency-install" in err, expected)
                if expected:
                    self.assertEqual(status, 1)
                else:
                    self.assertEqual(status, 0, err)
                self.assertEqual(self.path.read_bytes(), original)

    def test_quoted_shell_separators_do_not_block_installed_lint(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        for operator in (";", "&&", "||", "|", "&"):
            with self.subTest(operator=operator):
                original = self.write([code(f'!echo "{operator}" pip install never-executed', "quoted-operator")])
                status, _out, err = self.run_cli("lint")
                self.assertEqual(status, 0, err)
                self.assertEqual(self.path.read_bytes(), original)

    def test_shell_cell_multiline_literals_and_continuations_keep_original_lines(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        cases = (
            ("%%bash\nprintf '%s\\n' '\npip install never-executed\n'", None),
            ("%%sh\n\n  pip \\\n install never-executed", 3),
            ("%%script bash\nprintf '%s\\n' '\npip install ignored\n'\n\nuv \\\n sync", 6),
            ("%%bash\ncat <<'EOF'\n'unclosed literal\nEOF\npip install never-executed", 5),
            ("%%sh\ncat <<EOF\npip install documentation-only\nEOF\necho safe", None),
            ("%%script bash\ncat <<-'END'\n\t'unclosed literal\n\tEND\nuv sync", 5),
            ('%%bash\necho \\"\npip install never-executed', 3),
            ("%%sh\npip install never-executed\\", 2),
            ("%%bash\nbash <<'EOF'\npip install never-executed\nEOF", 3),
            ("%%bash\nbash <<EOF\necho \\$(pip install never-executed)\nEOF", 3),
            ("%%bash\nbash <<EOF\necho \\$(\\\npip install never-executed)\nEOF", 4),
            ("%%bash\nbash <<-EOF\npip\\\n\tinstall never-executed\nEOF", 3),
            ("%%bash\ntext=`cat <<'EOF'\nliteral\nEOF`\npip install never-executed", 5),
            ("%%bash\necho \"$(cat <<'EOF'\n)\nEOF\npip install never-executed\n)\"", 5),
            ("%%bash\nbash <<-'OUTER'\n\tcat <<'INNER'\n\tpip install documentation-only\n\tINNER\n\tuv sync\nOUTER", 6),
            ("%%bash\nbash >install.log <<'EOF'\npip install never-executed\nEOF", 3),
            ("%%sh\ncat <<EOF\n$(\npip install never-executed\n)\nEOF", 4),
            ("%%bash\ncat <<'EOF'\n$(pip install documentation-only)\nEOF", None),
            ("%%bash\npip install never-executed\nprintf '%s\\n' $'it\\'s'", 2),
        )
        for source, line in cases:
            with self.subTest(source=source):
                original = self.write([code(source, "multiline-shell")])
                status, _out, err = self.run_cli("lint")
                self.assertEqual(status, int(line is not None), err)
                if line is None:
                    self.assertNotIn("dependency-install", err)
                else:
                    self.assertIn(f"cell 1 (multiline-shell):{line}:1: dependency-install", err)
                    self.assertEqual(err.count("dependency-install"), 1, err)
                self.assertEqual(self.path.read_bytes(), original)

    def test_installed_lint_models_shell_vectors_without_executing_them(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        source = 'import subprocess\n\nsubprocess.run(["echo", "&&", "pip", "install", "never-executed"], shell=True, check=True, timeout=10)'
        original = self.write([code(source, "shell-vector")])
        for windows in (False, True):
            with self.subTest(windows=windows), patch("research_repo_tools.notebook_policy._WINDOWS", windows):
                status, _out, err = self.run_cli("lint")
                if windows:
                    self.assertEqual(status, 1)
                    self.assertIn("cell 1 (shell-vector):3:1: dependency-install", err)
                else:
                    self.assertNotIn("dependency-install", err)
                self.assertEqual(self.path.read_bytes(), original)

    def test_installed_install_detection_ignores_parser_warning_policy(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        original = self.write([code('import subprocess\npattern = "\\q"\nsubprocess.run(["pip", "install", "never-executed"])', "warning-policy")])
        for action in ("always", "error"):
            with self.subTest(action=action), warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter(action, SyntaxWarning)
                filters = list(warnings.filters)
                status, _out, err = self.run_cli("lint")
                self.assertEqual(status, 1)
                self.assertIn("cell 1 (warning-policy):3:1: dependency-install", err)
                self.assertEqual(warnings.filters, filters)
            self.assertEqual(caught, [])
            self.assertEqual(self.path.read_bytes(), original)

    def test_literal_subprocess_arguments_do_not_become_shell_commands(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        source = 'import subprocess\n\nsubprocess.run(\n    ["echo", ";", "pip", "install", "never-executed"],\n    check=True,\n    timeout=10,\n)'
        original = self.write([code(source, "literal-arguments")])
        status, _out, err = self.run_cli("lint")
        self.assertEqual(status, 0, err)
        self.assertEqual(self.path.read_bytes(), original)

    def test_installed_lint_checks_wrapped_windows_commands_and_python_after_magics(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        for source, line in (
            (r'!sudo env MODE=test "C:\Program Files\Python\Scripts\PIP.EXE" install never-executed', 1),
            ("%matplotlib inline\nimport subprocess\nsubprocess.run(args=['pip', 'install', 'never-executed'])", 3),
        ):
            with self.subTest(source=source):
                original = self.write([code(source, "mixed-install")])
                status, _out, err = self.run_cli("lint")
                self.assertEqual(status, 1)
                self.assertIn(f"cell 1 (mixed-install):{line}:1: dependency-install", err)
                self.assertEqual(self.path.read_bytes(), original)

    def test_installed_lint_blocks_install_cells_without_execution_or_rewriting(self):
        (self.root / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.research-repo-tools.notebooks]\nprohibit-installs=true\n')
        original = self.write([code("%pip install package-that-must-not-be-installed\n", "environment-policy")])
        status, _out, err = self.run_cli("lint")
        self.assertEqual(status, 1)
        self.assertIn("cell 1 (environment-policy)", err)
        self.assertIn("dependency-install", err)
        self.assertEqual(self.path.read_bytes(), original)
        original = self.write([code("import subprocess\nsubprocess.run(args=['uv', 'pip', 'install', 'never-executed'])\n", "keyword-install")])
        status, _out, err = self.run_cli("lint")
        self.assertEqual(status, 1)
        self.assertIn("cell 1 (keyword-install)", err)
        self.assertIn("dependency-install", err)
        self.assertEqual(self.path.read_bytes(), original)
        original = self.write([code('message = """example\n%pip install never-executed\n"""\n')])
        status, _out, err = self.run_cli("lint")
        self.assertNotIn("dependency-install", err)
        self.assertEqual(self.path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
