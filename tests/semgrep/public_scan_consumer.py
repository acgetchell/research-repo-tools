"""Batched Semgrep behavior through the installed public API and CLI."""

import contextlib
import io
import json
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote, unquote

import pytest

from research_repo_tools import config, security, semgrep, semgrep_scan, semgrep_tool
from research_repo_tools.cli import main
from research_repo_tools.selection import argument_batches
from tests.doubles import Recorder, attribute, expected_call, raises, returns, substitute
from tests.fixtures import snapshot


class TestScanConsumer:
    @pytest.mark.parametrize("rule", ["reports/rules.yml", "reports.attempt.json"])
    def test_scan_preserves_rules_overlapping_reports_or_attempt_marker(self, rule):
        path = self.root / rule
        path.parent.mkdir(exist_ok=True)
        reports = self.root / "reports"
        had_reports = reports.exists()
        original = (self.root / "rules.yml").read_bytes()
        path.write_bytes(original)
        before = snapshot(self.root)
        settings = replace(self.settings, semgrep=replace(self.settings.semgrep, config=rule))
        with pytest.raises(ValueError, match="configuration input"):
            semgrep_scan.scan(settings, include=("*.rs",), output="reports")
        assert snapshot(self.root) == before
        assert reports.exists() == had_reports
        assert self.calls == []

    def test_cli_preserves_explicit_project_configuration_inside_report_directory(self, capsys):
        reports = self.root / "reports"
        reports.mkdir()
        policy = reports / "project.toml"
        policy.write_bytes(b'[semgrep]\nconfig = "rules.yml"\n')
        before = snapshot(self.root)
        assert main(["--config", str(policy), "--root", str(self.root), "semgrep", "scan", "--include", "*.rs", "--output", "reports"]) == 1
        streams = capsys.readouterr()
        assert streams.out == "" and "must not contain the consumer root or a configuration input" in streams.err
        assert str(policy) in streams.err
        assert snapshot(self.root) == before
        assert not self.inventory.calls
        assert self.calls == []

    def test_count_expectations_are_validated_and_snapshotted_for_direct_callers(self, subtests):
        fixture = self.root / "fixture.py"
        original = {fixture: {"example.rule": 1}}
        settings = config.SemgrepSettings(counts=original)
        original[fixture]["example.rule"] = 2
        assert settings.counts[fixture]["example.rule"] == 1
        for invalid in json.loads('[true, -1, "1"]'):
            with subtests.test(invalid=invalid):
                with pytest.raises(ValueError, match="nonnegative integer"):
                    config.SemgrepSettings(counts={fixture: {"example.rule": invalid}})
                with pytest.raises(ValueError, match="nonnegative integer"):
                    replace(settings, counts={fixture: {"example.rule": invalid}})

    def test_final_status_write_preserves_scan_failure_and_interruption(self, subtests):
        marker = self.root / "reports.attempt.json"
        original_write = semgrep_scan.replace_many
        for original in (None, ValueError("original scan failure"), KeyboardInterrupt("scan interrupted")):
            marker.unlink(missing_ok=True)
            finalization = OSError("attempt marker write failure")

            def write(payloads):
                if marker.exists():
                    raise finalization
                original_write(payloads)

            with (
                subtests.test(original=original),
                attribute(semgrep_scan, "_scan", returns(0) if original is None else raises(original)),
                attribute(semgrep_scan, "replace_many", write),
                pytest.raises(OSError if original is None else BaseExceptionGroup) as caught,
            ):
                semgrep_scan.scan(self.settings, include=("*.rs",), output="reports")
            if original is None:
                assert caught.value is finalization
            else:
                assert isinstance(caught.value, BaseExceptionGroup)
                assert caught.value.exceptions == (original, finalization)
            assert str(marker) in " ".join(finalization.__notes__)
            pending = json.loads(marker.read_bytes())
            assert pending["published"] is False
            assert pending["exit_code"] is None
            assert not (self.root / "reports").exists()

    def test_fixture_cli_rejects_duplicate_json_fields(self, subtests):
        (self.root / "fixture.py").write_bytes(b"# ruleid: example.rule\nbad()\n")
        (self.root / "rules.yml").write_bytes(
            b"rules:\n  - id: example.rule\n    pattern: bad()\n    message: example\n    languages: [python]\n    severity: ERROR\n"
        )
        (self.root / "pyproject.toml").write_bytes(b'[tool.research-repo-tools.semgrep]\nconfig="rules.yml"\nfixtures="fixture.py"\n')
        finding = '{"check_id":"example.rule","path":"fixture.py","start":{"line":2},"end":{"line":2}}'
        for payload in (
            '{"results":[' + finding + '],"errors":[{}],"errors":[]}',
            '{"results":[{}],"results":[' + finding + "]}",
            '{"results":[' + finding.replace('"check_id":', '"check_id":"discarded","check_id":') + "]}",
        ):
            with (
                subtests.test(payload=payload),
                substitute("research_repo_tools.semgrep.run_safe_command", returns(subprocess.CompletedProcess([], 0, payload, ""))),
            ):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    status = main(["--root", str(self.root), "semgrep", "check-fixtures"])
                assert status == 1
                assert out.getvalue() == ""
                assert "duplicate JSON field" in err.getvalue()

    @pytest.fixture(autouse=True)
    def prepare_scan_consumer(self, resources):
        self.temporary = tempfile.TemporaryDirectory(prefix="scan café ")
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.names = ("src/one.rs", "tests/two.rs", "scripts/tests/three.py")
        (self.root / "rules.yml").write_bytes(
            b"rules:\n  - id: project.rule\n    pattern: bad()\n    message: example\n    languages: [rust, python]\n    severity: ERROR\n"
        )
        for name in self.names:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"bad()\r\n")
        self.settings = config.parse(
            {
                "semgrep": {
                    "config": "rules.yml",
                    "inline-suppressions": True,
                    "batch-size": 2,
                    "jobs": 1,
                    "target-timeout": 120,
                    "report-category": "repository-rules",
                }
            },
            root=self.root,
        )
        self.calls = []
        self.behavior = "findings"
        self.invocation_index = 0
        self.inventory = resources.enter_context(attribute(semgrep_scan, "security_inventory", Recorder(returns(self.names))))
        scanner = semgrep_tool.VerifiedScanner(self.root / "semgrep", "1.189.0")
        resources.enter_context(attribute(semgrep_tool, "verify", returns(scanner)))
        resources.enter_context(attribute(security, "run_command_bytes", self.native))

    def native(self, binary, args, **kwargs):
        self.calls.append(args)
        paths = args[args.index("--sarif-output") + 2 :]
        scan_root = Path(args[args.index("--project-root") + 1])
        assert kwargs["cwd"] == scan_root
        if "--scan-unknown-extensions" not in args:
            assert scan_root == self.root
        assert "--strict" in args
        assert "--error" in args
        assert "--no-rewrite-rule-ids" in args
        assert args[args.index("--jobs") + 1] == "1"
        assert args[args.index("--timeout") + 1] == "120"
        if self.behavior == "timeout":
            raise subprocess.TimeoutExpired("scanner", 300, output=b"PRIVATE_MATCH")
        json_findings = []
        sarif_findings = []
        for path in paths:
            suppressed = self.behavior == "suppressed"
            line = 1
            uri = Path(path).as_posix()
            if self.behavior in {"documentation", "skipped-block"}:
                if "--scan-unknown-extensions" not in args:
                    continue
                line = next(index for index, text in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1) if text == "bad()")
                if len(self.calls) == 2:
                    uri = quote(uri, safe="/")
            if self.behavior != "clean":
                json_findings.append(
                    {"check_id": "project.rule", "path": path, "start": {"line": line}, "end": {"line": line}, "extra": {"is_ignored": suppressed}}
                )
                sarif_findings.append(
                    {
                        "ruleId": "project.rule",
                        "ruleIndex": 1,
                        "message": {"text": "PRIVATE_MATCH"},
                        "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}, "region": {"startLine": line}}}],
                        **({"suppressions": [{"kind": "inSource"}]} if suppressed else {}),
                    }
                )
        data = {"results": json_findings, "errors": [], "paths": {"scanned": paths}, "native_metadata": {"kept": True}}
        sarif = json.loads(
            json.dumps(
                {
                    "version": "2.1.0",
                    "runs": [
                        {
                            "tool": {"driver": {"name": "Semgrep", "rules": [{"id": "project.other"}, {"id": "project.rule"}]}},
                            "results": sarif_findings,
                            "invocations": [{"executionSuccessful": True}],
                        }
                    ],
                }
            )
        )
        if self.behavior == "tables":
            run = sarif["runs"][0]
            rules = run["tool"]["driver"]["rules"]
            rule_index = 1 if len(self.calls) == 1 else 0
            if len(self.calls) > 1:
                rules.reverse()
            rules[rule_index]["relationships"] = [{"target": {"id": "project.rule", "index": rule_index}}]
            run["artifacts"] = [{"location": {"uri": Path(path).as_posix(), "index": index}} for index, path in enumerate(paths)]
            invocation = run["invocations"][0]
            invocation["ruleConfigurationOverrides"] = [{"descriptor": {"id": "project.rule", "index": rule_index}, "configuration": {"level": "warning"}}]
            for field in ("executableLocation", "workingDirectory", "stdin", "stdout", "stderr", "stdoutStderr"):
                invocation[field] = {"index": 0}
            invocation["responseFiles"] = [{"index": 0}]
            for index, finding in enumerate(run["results"]):
                finding["ruleIndex"] = rule_index
                finding["provenance"] = {"invocationIndex": self.invocation_index, "properties": {"invocationIndex": 97}}
                finding["locations"][0]["physicalLocation"]["artifactLocation"]["index"] = index
                finding["analysisTarget"] = {"index": index}
        if self.behavior == "late-incomplete" and len(self.calls) == 2:
            data["paths"]["scanned"] = []
        if self.behavior == "skipped-block" and len(self.calls) == 3:
            data["paths"]["scanned"] = []
        if self.behavior == "malformed-paths":
            data["paths"] = []
        if self.behavior == "mismatch":
            sarif["runs"][0]["results"] = []
        if self.behavior == "parse-error":
            data["errors"] = [{"type": "ParseError"}]
        for flag, value in (("--output", data), ("--sarif-output", sarif)):
            Path(args[args.index(flag) + 1]).write_bytes(json.dumps(value).encode())
        return subprocess.CompletedProcess([], 1 if self.behavior == "findings" else 0, b"PRIVATE_MATCH", b"PRIVATE_MATCH")

    def test_bounded_scans_emit_one_aggregate_run_and_preserve_rule_ids_and_native_metadata(self):
        assert semgrep_scan.scan(self.settings, include=("*.rs", "*.py"), exclude=("tests/semgrep/**",)) == 1
        assert len(self.calls) == 2
        assert all("--enable-nosem" in args and "--disable-nosem" not in args for args in self.calls)
        assert self.inventory.calls == [expected_call(self.root, include=("*.rs", "*.py"), exclude=("tests/semgrep/**",))]
        output = self.root / "target/security/semgrep"
        assert {path.name for path in output.iterdir()} == {"semgrep.json", "semgrep.sarif"}
        sarif = json.loads((output / "semgrep.sarif").read_bytes())
        assert len(sarif["runs"]) == 1
        run = sarif["runs"][0]
        # GitHub splits at the last slash into category and optional run ID.
        assert run["automationDetails"]["id"].rpartition("/") == ("repository-rules", "/", "")
        assert [item["ruleId"] for item in run["results"]] == ["project.rule"] * 3
        assert [item["ruleIndex"] for item in run["results"]] == [1] * 3
        data = json.loads((output / "semgrep.json").read_bytes())
        assert len(data["results"]) == 3
        assert len(data["batches"]) == 2
        assert all(batch["native_metadata"] == {"kept": True} for batch in data["batches"])

    def test_cli_and_api_use_the_same_policy_and_numbered_layout_replaces_aggregate_files(self):
        self.behavior = "clean"
        semgrep_scan.scan(self.settings, include=("*.rs",))
        with substitute("research_repo_tools.cli.config.load", returns(self.settings)):
            assert main(["semgrep", "scan", "--include", "*.rs", "--report-layout", "numbered", "--no-inline-suppressions"]) == 0
        output = self.root / "target/security/semgrep"
        assert {path.name for path in output.iterdir()} == {"0.json", "0.sarif", "1.json", "1.sarif"}
        automation_ids = [json.loads((output / f"{index}.sarif").read_bytes())["runs"][0]["automationDetails"]["id"] for index in range(2)]
        assert [identity.rpartition("/") for identity in automation_ids] == [("repository-rules-0-0", "/", ""), ("repository-rules-1-0", "/", "")]
        assert all("--disable-nosem" in args for args in self.calls[2:])

    def test_documentation_scan_publishes_original_paths_and_lines_without_changing_source(self):
        source = self.root / "docs/guide café.md"
        source.parent.mkdir()
        original = b"# Guide\r\n\r\n```rust\r\n# bad()\r\n```\r\n\r\n```rust\r\nbad()\r\n```\r\n"
        source.write_bytes(original)
        (self.root / "rules.yml").write_bytes(
            b"rules:\n  - id: project.rule\n    pattern: bad()\n    message: example\n    languages: [rust]\n    severity: ERROR\n"
        )
        self.inventory.action = returns(("docs/guide café.md",))
        self.behavior = "documentation"

        assert semgrep_scan.scan(self.settings, include=("*.md",), rust_docs=True, batch_size=1) == 1

        assert len(self.calls) == 3
        assert self.calls[0][-1] == str(source)
        assert all(args[-1] != str(source) for args in self.calls[1:])
        output = self.root / "target/security/semgrep"
        data = json.loads((output / "semgrep.json").read_bytes())
        sarif = json.loads((output / "semgrep.sarif").read_bytes())
        assert [result["path"] for result in data["results"]] == [str(source)] * 2
        assert [result["start"]["line"] for result in data["results"]] == [4, 8]
        assert [result["end"]["line"] for result in data["results"]] == [4, 8]
        assert data["paths"]["scanned"] == [str(source)]
        locations = [result["locations"][0]["physicalLocation"] for result in sarif["runs"][0]["results"]]
        assert [unquote(location["artifactLocation"]["uri"]) for location in locations] == [source.as_posix()] * 2
        assert [location["region"]["startLine"] for location in locations] == [4, 8]
        for report in (data, sarif):
            assert "research-semgrep-scan-" not in json.dumps(report)
        assert source.read_bytes() == original

        self.calls.clear()
        self.behavior = "skipped-block"
        error = io.StringIO()
        with contextlib.redirect_stderr(error):
            assert semgrep_scan.scan(self.settings, include=("*.md",), rust_docs=True, batch_size=1) == 1
        assert "missing: 'docs/guide café.md (Rust block 2, lines 8-8)'" in error.getvalue()
        assert "research-semgrep-scan-" not in error.getvalue()
        assert len(error.getvalue()) < 2000
        assert list(output.iterdir()) == []
        assert source.read_bytes() == original

    def test_invalid_coverage_or_report_agreement_and_timeouts_publish_empty_generation(self, subtests):
        output = self.root / "target/security/semgrep"
        output.mkdir(parents=True)
        for behavior in ("late-incomplete", "malformed-paths", "mismatch", "parse-error", "timeout"):
            with subtests.test(behavior=behavior):
                self.calls.clear()
                self.behavior = behavior
                (output / "old.sarif").write_bytes(b"stale")
                assert semgrep_scan.scan(self.settings, include=("*.rs",)) == (124 if behavior == "timeout" else 1)
                assert list(output.iterdir()) == []
        self.behavior = "findings"
        assert semgrep_scan.scan(self.settings, include=("*.rs",)) == 1
        assert {path.name for path in output.iterdir()} == {"semgrep.json", "semgrep.sarif"}
        assert [result["check_id"] for result in json.loads((output / "semgrep.json").read_bytes())["results"]] == ["project.rule"] * 3

    def test_retention_preserves_prior_bytes_and_rejects_stale_upload_after_every_failed_attempt(self, subtests):
        output = self.root / "target/security/semgrep"
        self.behavior = "clean"
        assert semgrep_scan.scan(self.settings, include=("*.rs",), failure_reports="retain") == 0
        previous = {path: path.read_bytes() for path in semgrep_scan.require_current_reports(output)}
        for behavior in ("late-incomplete", "malformed-paths", "mismatch", "parse-error", "timeout"):
            with subtests.test(behavior=behavior):
                self.calls.clear()
                self.behavior = behavior
                status = semgrep_scan.scan(self.settings, include=("*.rs",), failure_reports="retain")
                assert status == (124 if behavior == "timeout" else 1)
                assert {path: path.read_bytes() for path in output.iterdir()} == previous
                with pytest.raises(ValueError, match="not current"):
                    semgrep_scan.require_current_reports(output)
                attempt = json.loads(output.with_name(output.name + ".attempt.json").read_bytes())
                assert attempt["published"] is False
                assert attempt["exit_code"] == status
        self.behavior = "findings"
        assert semgrep_scan.scan(self.settings, include=("*.rs",), failure_reports="retain") == 1
        current = semgrep_scan.require_current_reports(output)
        assert len(current) == 2
        with substitute("research_repo_tools.cli.config.load", returns(self.settings)):
            assert main(["semgrep", "check-reports", "--output", str(output)]) == 0
        current[0].write_bytes(b"changed bytes")
        with pytest.raises(ValueError, match="digest differs"):
            semgrep_scan.require_current_reports(output)

    def test_currentness_rejects_boolean_or_float_schema_without_changing_reports(self, subtests):
        output = self.root / "target/security/semgrep"
        self.behavior = "clean"
        assert semgrep_scan.scan(self.settings, include=("*.rs",)) == 0
        reports = {path: path.read_bytes() for path in semgrep_scan.require_current_reports(output)}
        marker = output.with_name(output.name + ".attempt.json")
        original = marker.read_bytes()
        for schema in (True, 1.0):
            with subtests.test(schema=schema):
                changed = json.loads(original)
                changed["schema"] = schema
                payload = json.dumps(changed).encode("utf-8")
                marker.write_bytes(payload)
                with pytest.raises(ValueError, match="not current"):
                    semgrep_scan.require_current_reports(output)
                assert marker.read_bytes() == payload
                assert {path: path.read_bytes() for path in output.iterdir()} == reports
        marker.write_bytes(original)
        assert {path: path.read_bytes() for path in semgrep_scan.require_current_reports(output)} == reports

    def test_exception_invalidates_currentness_and_retains_prior_reports(self):
        output = self.root / "target/security/semgrep"
        self.behavior = "clean"
        semgrep_scan.scan(self.settings, include=("*.rs",))
        previous = {path: path.read_bytes() for path in semgrep_scan.require_current_reports(output)}
        with attribute(semgrep_tool, "verify", raises(RuntimeError("verification failed"))):
            with pytest.raises(RuntimeError, match="verification failed"):
                semgrep_scan.scan(self.settings, include=("*.rs",), failure_reports="retain")
        assert {path: path.read_bytes() for path in output.iterdir()} == previous
        with pytest.raises(ValueError, match="not current"):
            semgrep_scan.require_current_reports(output)

    def test_reviewed_suppressed_findings_do_not_block_but_remain_in_native_reports(self):
        self.behavior = "suppressed"
        assert semgrep_scan.scan(self.settings, include=("*.rs",)) == 0
        sarif = json.loads((self.root / "target/security/semgrep/semgrep.sarif").read_bytes())
        assert len(sarif["runs"][0]["results"]) == 3
        assert semgrep_scan.scan(self.settings, include=("*.rs",), inline_suppressions=False) == 1

    def test_invalid_policies_fail_before_native_execution(self, subtests):
        for key, value in (
            ("batch-size", 0),
            ("jobs", True),
            ("target-timeout", -1),
            ("inline-suppressions", "yes"),
            ("report-layout", "file"),
            ("report-category", "../escape"),
            ("failure-reports", "ignore"),
            ("rustdoc-include", "*.rs"),
            ("rustdoc-exclude", [""]),
        ):
            with subtests.test(key=key), pytest.raises(ValueError):
                config.parse({"semgrep": {key: value}}, root=self.root)
        assert self.calls == []

    def test_invalid_representation_metadata_cannot_launch_native_scans(self, subtests):
        for metadata, languages in (
            (None, ["rust"]),
            ({"research-repo-tools": {"unknown": True}}, ["rust"]),
            ({"research-repo-tools": {"representations": []}}, ["rust"]),
            ({"research-repo-tools": {"representations": ["source", "source"]}}, ["rust"]),
            ({"research-repo-tools": {"representations": ["source", {}]}}, ["rust"]),
            ({"research-repo-tools": {"representations": ["rust-block"]}}, ["python"]),
            ({"research-repo-tools": {"representations": ["source"], "rust-block-paths": {"include": ["**"]}}}, ["rust"]),
            ({"research-repo-tools": {"rust-block-paths": {}}}, ["rust"]),
            ({"research-repo-tools": {"rust-block-paths": {"include": "**"}}}, ["rust"]),
            ({"research-repo-tools": {"rust-block-paths": {"include": [""]}}}, ["rust"]),
        ):
            with subtests.test(metadata=metadata, languages=languages):
                rule = {"id": "project.rule", "languages": languages, "pattern": "bad()", "metadata": metadata}
                (self.root / "rules.yml").write_bytes(json.dumps({"rules": [rule]}).encode("utf-8"))
                with pytest.raises(ValueError):
                    semgrep.rules(self.root / "rules.yml")
        assert self.calls == []

    def test_absolute_file_arguments_are_preserved_and_output_cannot_replace_source_inputs(self):
        paths = [str(self.root / name) for name in self.names]
        assert argument_batches(["scanner"], paths, batch_size=2) == (("scanner", *paths[:2]), ("scanner", paths[2]))
        originals = {(self.root / name): (self.root / name).read_bytes() for name in self.names}
        with pytest.raises(ValueError, match="contain selected inputs"):
            semgrep_scan.scan(self.settings, include=("*.rs",), output=str(self.root))
        assert self.calls == []
        assert all(path.read_bytes() == payload for path, payload in originals.items())

    def test_aggregate_reindexes_reordered_rule_and_artifact_tables(self):
        self.behavior = "tables"
        assert semgrep_scan.scan(self.settings, include=("*.rs", "*.py")) == 1
        run = json.loads((self.root / "target/security/semgrep/semgrep.sarif").read_bytes())["runs"][0]
        assert [result["ruleIndex"] for result in run["results"]] == [1, 1, 1]
        assert [result["provenance"]["invocationIndex"] for result in run["results"]] == [0, 0, 1]
        assert all(result["provenance"]["properties"] == {"invocationIndex": 97} for result in run["results"])
        assert [result["locations"][0]["physicalLocation"]["artifactLocation"]["index"] for result in run["results"]] == [0, 1, 2]
        assert run["tool"]["driver"]["rules"][1]["relationships"][0]["target"]["index"] == 1
        assert [artifact["location"]["index"] for artifact in run["artifacts"]] == [0, 1, 2]
        assert [result["analysisTarget"]["index"] for result in run["results"]] == [0, 1, 2]
        for invocation, expected_index in zip(run["invocations"], (0, 2), strict=True):
            assert invocation["ruleConfigurationOverrides"][0]["descriptor"]["index"] == 1
            for field in ("executableLocation", "workingDirectory", "stdin", "stdout", "stderr", "stdoutStderr"):
                assert invocation[field]["index"] == expected_index
            assert invocation["responseFiles"][0]["index"] == expected_index

    def test_case_and_unicode_output_aliases_cannot_replace_selected_inputs(self, subtests):
        source = self.root / "café/one.rs"
        source.parent.mkdir()
        source.write_bytes(b"original\r\n\xff")
        selected = (*self.names, "café/one.rs")
        self.inventory.action = returns(selected)
        originals = {(self.root / name): (self.root / name).read_bytes() for name in selected}
        for output in ("SRC", "src/ONE.rs", "cafe\u0301"):
            with subtests.test(output=output), pytest.raises(ValueError, match="contain selected inputs"):
                semgrep_scan.scan(self.settings, include=("*.rs",), output=output)
            assert self.calls == []
            assert all(path.read_bytes() == payload for path, payload in originals.items())

    def test_unknown_invocation_provenance_stays_unknown_after_aggregation(self, subtests):
        self.behavior = "tables"
        self.invocation_index = -1
        for layout in ("aggregate", "numbered"):
            with subtests.test(layout=layout):
                self.calls.clear()
                assert semgrep_scan.scan(self.settings, include=("*.rs", "*.py"), report_layout=layout) == 1
                runs = [json.loads(path.read_bytes())["runs"][0] for path in sorted((self.root / "target/security/semgrep").glob("*.sarif"))]
                assert [result["provenance"]["invocationIndex"] for run in runs for result in run["results"]] == [-1, -1, -1]

    def test_invalid_invocation_provenance_publishes_empty_generation(self, subtests):
        self.behavior = "tables"
        output = self.root / "target/security/semgrep"
        output.mkdir(parents=True)
        for layout in ("aggregate", "numbered"):
            for index in (False, -2, 1, "0", None):
                with subtests.test(layout=layout, index=index):
                    self.calls.clear()
                    self.invocation_index = index
                    (output / "old.sarif").write_bytes(b"stale")
                    assert semgrep_scan.scan(self.settings, include=("*.rs", "*.py"), report_layout=layout) == 1
                    assert list(output.iterdir()) == []
