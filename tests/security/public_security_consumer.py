"""Public capability contracts, repeated from isolated wheel/sdist environments."""

import base64
import importlib.metadata
import io
import json
import os
import subprocess
import tempfile
import tomllib
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path

import pytest

from research_repo_tools import config, python_baseline, security, semgrep_scan, semgrep_tool
from research_repo_tools.cli import main
from research_repo_tools.semgrep_docs import rust_blocks
from research_repo_tools.toolchain_config import load
from tests.doubles import Recorder, attribute, raises, returns, substitute, temporary_mapping
from tests.fixtures import link_directory, snapshot


class TestSharedCapabilities:
    @pytest.mark.parametrize("arguments", [["secrets"], ["osv", "uv.lock"]])
    def test_empty_report_directory_fails_before_scan(self, tmp_path, capsys, arguments):
        report = tmp_path / "gitleaks-history.json"
        report.write_bytes(b"retained")
        with attribute(security, "scan_secrets", returns(1)), attribute(security, "scan_osv", returns(1)), pytest.raises(SystemExit) as caught:
            main(["--root", str(tmp_path), "security", *arguments, "--output", ""])
        assert caught.value.code == 2
        assert "--output: expected a nonempty value" in capsys.readouterr().err
        assert report.read_bytes() == b"retained"

    def test_inventory_rejects_scalar_exclusion(self):
        with tempfile.TemporaryDirectory() as directory, pytest.raises(ValueError, match="file patterns"):
            security.security_inventory(Path(directory), exclude="generated/**")

    @staticmethod
    def _fixture_history(args, **kwargs):
        if "config" in args:
            return subprocess.CompletedProcess(args, 1, b"", b"")
        if "rev-list" in args:
            return subprocess.CompletedProcess(args, 0, b"a" * 40 + b"\n", b"")
        return subprocess.CompletedProcess(args, 0, b"false\n", b"")

    def test_gitleaks_findings_requires_both_redacted_reports_and_shows_only_identity(self):
        with tempfile.TemporaryDirectory(prefix="gitleaks findings café ") as directory:
            root = Path(directory).resolve()
            reports = root / "downloaded reports"
            reports.mkdir()
            history = reports / "gitleaks-history.json"
            working = reports / "gitleaks-working.json"
            finding = self.secret_finding("a" * 40, "logs/run café.json", 5)
            current = self.secret_finding("", "/tmp/research-secret-scan-fixture/working/logs/current.json", 3)
            history.write_bytes(json.dumps([finding]).encode())
            working.write_bytes(json.dumps([current, self.secret_finding("", r"C:\Temp\research-secret-scan-fixture\working\logs\windows.json", 4)]).encode())
            arguments = ["--root", str(root), "security", "findings", "--reports", reports.name]
            settings = config.parse({}, root=root)
            with (
                substitute("research_repo_tools.cli.config.load", returns(settings)),
                attribute(security, "_binary", raises(AssertionError("report summary invoked a scanner"))),
                redirect_stdout(io.StringIO()) as stdout,
            ):
                assert main(arguments) == 0
                assert 'history "logs/run café.json":9:5-9:8 "fixture-rule" at commit ' + "a" * 40 in stdout.getvalue()
                assert 'working "logs/current.json":9:3-9:6 "fixture-rule"' in stdout.getvalue()
                assert 'working "logs/windows.json":9:4-9:7 "fixture-rule"' in stdout.getvalue()
                assert "research-secret-scan-" not in stdout.getvalue()
                assert "_SECRET" not in stdout.getvalue()
                working.write_bytes(json.dumps([{**current, "Secret": "UNREDACTED_SECRET"}]).encode())
                with redirect_stdout(io.StringIO()) as failed, redirect_stderr(io.StringIO()) as errors:
                    assert main(arguments) == 1
                assert failed.getvalue() == ""
                assert "unredacted secret" in errors.getvalue()
                assert "_SECRET" not in errors.getvalue()
                valid = json.dumps([{**current, "MATCH_SECRET": 1}]).encode()
                working.write_bytes(valid)
                assert main(arguments) == 0
                working.write_bytes(valid.replace(b'"MATCH_SECRET": 1', b'"MATCH_SECRET": 2, "MATCH_SECRET": 1'))
                with redirect_stdout(io.StringIO()) as failed, redirect_stderr(io.StringIO()) as errors:
                    assert main(arguments) == 1
                assert failed.getvalue() == ""
                assert working.name in errors.getvalue()
                assert "MATCH_SECRET" not in errors.getvalue()
                working.unlink()
                with redirect_stdout(io.StringIO()) as failed, redirect_stderr(io.StringIO()) as errors:
                    assert main(arguments) == 1
                assert failed.getvalue() == ""
                assert working.name in errors.getvalue()

    @staticmethod
    def secret_finding(commit, path, column, rule="fixture-rule"):
        return {
            "Commit": commit,
            "File": path,
            "StartLine": 9,
            "StartColumn": column,
            "EndLine": 9,
            "EndColumn": column + 3,
            "RuleID": rule,
            "Secret": "REDACTED",
            "Match": "MATCH_SECRET",
            "Description": "DESCRIPTION_SECRET",
            "Message": "COMMIT_SECRET",
        }

    def test_verified_tukey_requires_matching_native_reports(self, tmp_path, subtests):
        from research_repo_tools.complete_runs import RUN_SCHEMA_V3, run_identity
        from research_repo_tools.evidence import deterministic_json, serialize_evidence
        from tests.fixtures.gitleaks import TUKEY
        from tests.performance.public_rendering_consumer import fixture

        evidence = fixture(1, schema=RUN_SCHEMA_V3)
        document = json.loads(evidence.payload)
        document["phases"]["current"]["cases"][0]["raw_files"]["tukey.json"] = base64.b64encode(TUKEY).decode("ascii")
        evidence = replace(evidence, payload=deterministic_json(document))
        directory = f"custom archive/runs/{run_identity(evidence)}"
        path = f"{directory}/run.json"
        (tmp_path / directory).mkdir(parents=True)
        names = (path, f"{directory}/evidence.json")
        for name, data in zip(names, serialize_evidence(evidence), strict=True):
            (tmp_path / name).write_bytes(data)
        number, line = next((i, line) for i, line in enumerate(evidence.payload.split(b"\n"), 1) if base64.b64encode(TUKEY) in line)
        column, end = line.index(b"tukey.json") + 2, len(line) + 1
        record = self.secret_finding("", path, column, "generic-api-key")
        record.update(StartLine=number, EndLine=number, EndColumn=end, Tags=[], Match='tukey.json": "REDACTED"')
        region = {"startLine": number, "endLine": number, "startColumn": column, "endColumn": end, "snippet": {"text": "REDACTED"}}
        location = {"physicalLocation": {"artifactLocation": {"uri": path}, "region": region}}
        result = {
            "ruleId": record["RuleID"],
            "message": {"text": "synthetic"},
            "partialFingerprints": {"commitSha": ""},
            "properties": {"tags": []},
            "locations": [location],
        }

        def native(binary, args, **kwargs):
            working = args[0] == "dir"
            items = [record] * copies if working else []
            if args[args.index("--report-format") + 1] == "sarif":
                items = [result] * copies if working else []
                report = {"version": "2.1.0", "runs": [{"tool": {}, "results": items}]}
            else:
                report = items
            Path(args[args.index("--report-path") + 1]).write_bytes(json.dumps(report).encode())
            return subprocess.CompletedProcess(args, 3 if items else 0, b"", b"")

        with (
            attribute(security, "security_inventory", returns(names)),
            attribute(security, "_binary", returns((tmp_path / "gitleaks", {}))),
            attribute(security, "run_git_bytes", self._fixture_history),
            attribute(security, "run_command_bytes", native),
        ):
            command = ["--root", str(tmp_path), "security", "secrets"]
            for scenario in ("verified", "audit", "wrong span", "wrong rule", "mismatched reports", "duplicate", "wrong context"):
                with subtests.test(scenario=scenario):
                    copies = 2 if scenario == "duplicate" else 1
                    record["EndColumn"] = end + int(scenario == "wrong span")
                    region["endColumn"] = end + int(scenario in ("wrong span", "mismatched reports"))
                    result["ruleId"] = record["RuleID"] = "different-rule" if scenario == "wrong rule" else "generic-api-key"
                    record["Match"] = "other_SECRET" if scenario == "wrong context" else 'tukey.json": "REDACTED"'
                    expected = int(scenario != "verified")
                    assert main([*command, "--include-verified-tukey"] if scenario == "audit" else command) == expected
                    output = tmp_path / "target/security/gitleaks-working.json"
                    assert json.loads(output.read_bytes()) == [record | {"Match": "REDACTED", "Message": "REDACTED"}] * copies * expected
                    assert json.loads(output.with_suffix(".sarif").read_bytes())["runs"][0]["results"] == [result] * copies * expected

    def test_gitleaks_exception_review_compares_one_snapshot_and_requires_complete_scans(self):
        with tempfile.TemporaryDirectory(prefix="exception review café ") as directory:
            root = Path(directory).resolve()
            source = root / "run café.json"
            source.write_bytes(b"retained fixture\r\n")
            baseline, candidate = root / ".gitleaks.toml", root / "candidate policy.toml"
            (root / "policy inputs").mkdir()
            leaf = root / "inherited leaf.toml"
            leaf_bytes = b"# synthetic inherited policy\n"
            leaf.write_bytes(leaf_bytes)
            (root / "policy inputs" / "parent.toml").write_bytes(b"extend.path = 'inherited leaf.toml'\n")
            baseline.write_bytes(b"[extend]\npath = 'policy inputs/parent.toml'\n")
            candidate_bytes = b"title = 'proposed'\nExtend = { Path = 'policy inputs/parent.toml' }\n"
            candidate.write_bytes(candidate_bytes)
            calls = []

            def git(args, *, cwd, env, check=True):
                nonlocal history, captured_refs
                assert "GIT_DIR" not in env
                assert "GIT_WORK_TREE" not in env
                if "config" in args:
                    assert not check
                    return subprocess.CompletedProcess(args, 1, b"", b"")
                if "--is-shallow-repository" in args:
                    assert cwd == root
                    output = b"false\n"
                elif args == ["--no-pager", "rev-parse", "--git-path", "info/attributes"]:
                    assert cwd == root
                    output = b".git/info/attributes\n"
                elif "show-ref" in args:
                    assert cwd in (root, history)
                    output = refs if cwd == root else captured_refs
                elif "rev-list" in args:
                    assert cwd in (root, history)
                    output = b"a" * 40 + b"\n"
                elif "clone" in args:
                    assert cwd == root
                    assert "--mirror" in args
                    assert Path(args[-2]) == root
                    history, captured_refs = Path(args[-1]), refs
                    output = b""
                else:
                    assert cwd == root
                    assert args == ["--no-pager", "rev-parse", "--verify", "HEAD"]
                    output = b"a" * 40 + b"\n"
                return subprocess.CompletedProcess(args, 0, output, b"")

            def native(binary, args, **kwargs):
                nonlocal refs
                mode, target = args[0], kwargs["cwd"]
                policy = Path(args[args.index("--config") + 1])
                document = tomllib.loads(policy.read_text(encoding="utf-8"))
                is_candidate = document.get("title") == "proposed"
                extension = document["Extend"] if is_candidate else document["extend"]
                retained_leaf = None
                if extension.get("useDefault"):
                    assert create_baseline
                    baseline.write_bytes(b"[extend]\nuseDefault = true\n")
                else:
                    parent = Path(extension["Path"] if is_candidate else extension["path"])
                    retained_leaf = Path(tomllib.loads(parent.read_text(encoding="utf-8"))["extend"]["path"])
                    assert parent.is_absolute() and retained_leaf.is_absolute()
                    assert retained_leaf != leaf
                    assert retained_leaf.read_bytes() == leaf_bytes
                calls.append((mode, target, is_candidate, retained_leaf))
                assert "--exit-code=3" in args
                assert "--redact=100" in args
                assert "--timeout=300" not in args
                assert kwargs["timeout"] == 300
                assert kwargs["env"] == {"FIXTURE": "1"}
                if mode == "dir":
                    assert args[1] == "."
                    assert (target / source.name).read_bytes() == b"retained fixture\r\n"
                    path, commit = source.name, ""
                else:
                    assert target == history
                    assert Path(args[1]) == history
                    path, commit = source.name, "a" * 40
                records = [self.secret_finding(commit, path, 7)]
                if not is_candidate:
                    records.append(self.secret_finding(commit, path, 2))
                    # Files can change after the working snapshot has been captured.
                    source.write_bytes(b"changed source\n")
                    if change_extension:
                        leaf.write_bytes(b"# changed inherited policy\n")
                else:
                    records.append(self.secret_finding(commit, path, 9, "new-rule"))
                    if move_ref:
                        refs = b"changed refs"
                Path(args[args.index("--report-path") + 1]).write_bytes(json.dumps(records).encode())
                return subprocess.CompletedProcess(args, exit_code, b"RAW_SECRET", b"RAW_SECRET")

            settings = config.parse({}, root=root)
            arguments = ["--root", str(root), "security", "check-exceptions", candidate.name, "--exclude", "**/*.bin"]
            history, captured_refs = root, b""
            with (
                substitute("research_repo_tools.cli.config.load", returns(settings)),
                temporary_mapping(os.environ, {"GIT_DIR": str(root / ".git"), "GIT_WORK_TREE": str(root)}),
                attribute(security, "security_inventory", Recorder(returns((source.name,)))) as inventory,
                attribute(security, "_binary", returns((root / "gitleaks", {"GIT_DIR": "ambient", "GITLEAKS_CONFIG": "ambient", "FIXTURE": "1"}))),
                attribute(security, "run_git_bytes", git),
                attribute(security, "run_command_bytes", native),
            ):
                refs = b"initial refs"
                exit_code = 3
                move_ref = False
                change_extension = False
                create_baseline = False
                with redirect_stdout(io.StringIO()) as stdout:
                    assert main(arguments) == 0
                output = stdout.getvalue()
                assert len(inventory.calls) == 1
                assert inventory.calls[-1].args == (root,)
                assert inventory.calls[-1].kwargs["exclude"] == ("**/*.bin",)
                assert "GIT_DIR" not in inventory.calls[-1].kwargs["env"]
                assert [(mode, proposed) for mode, _, proposed, _ in calls] == [("git", False), ("dir", False), ("git", True), ("dir", True)]
                assert calls[1][1] == calls[3][1]
                assert len({retained for _, _, _, retained in calls}) == 1
                assert 'Suppressed: 2 finding(s)\n  history "run café.json":9:2' in output
                assert 'Introduced: 2 finding(s)\n  history "run café.json":9:9' in output
                assert 'Matching locations: 2 finding(s)\n  history "run café.json":9:7' in output
                assert "Review matching rule IDs and locations whenever a detection rule changes." in output
                assert "_SECRET" not in output
                assert str(calls[1][1]) not in output
                assert candidate.read_bytes() == candidate_bytes
                assert not (root / "target").exists()

                exit_code = 1
                with redirect_stdout(io.StringIO()) as failed, redirect_stderr(io.StringIO()) as errors:
                    assert main(arguments) == 1
                assert failed.getvalue() == ""
                assert "history scan failed during policy comparison" in errors.getvalue()
                assert "_SECRET" not in errors.getvalue()

                exit_code = 3
                move_ref = True
                source.write_bytes(b"retained fixture\r\n")
                with redirect_stdout(io.StringIO()) as failed, redirect_stderr(io.StringIO()) as errors:
                    assert main([*arguments, "--baseline", str(baseline)]) == 1
                assert failed.getvalue() == ""
                assert "Git refs changed during Gitleaks scanning" in errors.getvalue()

                move_ref = False
                change_extension = True
                source.write_bytes(b"retained fixture\r\n")
                with redirect_stdout(io.StringIO()) as failed, redirect_stderr(io.StringIO()) as errors:
                    assert main(arguments) == 1
                assert failed.getvalue() == ""
                assert "Gitleaks configuration changed during policy comparison" in errors.getvalue()
                assert leaf.name in errors.getvalue()
                assert "# changed inherited policy" not in errors.getvalue()

                leaf.write_bytes(b"[invalid")
                with redirect_stderr(io.StringIO()) as errors:
                    assert main(arguments) == 1
                assert leaf.name in errors.getvalue()
                assert "[invalid" not in errors.getvalue()
                leaf.write_bytes(leaf_bytes)
                candidate.write_bytes(b'"extend.path" = "policy inputs/parent.toml"\n')
                with redirect_stderr(io.StringIO()) as errors:
                    assert main(arguments) == 1
                assert candidate.name in errors.getvalue()
                assert "[extend] table" in errors.getvalue()
                missing = "missing candidate.toml"
                with redirect_stderr(io.StringIO()) as errors:
                    assert main(["--root", str(root), "security", "check-exceptions", missing]) == 1
                assert missing in errors.getvalue()
                candidate.write_bytes(candidate_bytes)
                baseline.unlink()
                baseline.mkdir()
                with redirect_stderr(io.StringIO()) as errors:
                    assert main(arguments) == 1
                assert baseline.name in errors.getvalue()
                assert "regular file" in errors.getvalue()
                baseline.rmdir()
                change_extension = False
                create_baseline = True
                source.write_bytes(b"retained fixture\r\n")
                with redirect_stdout(io.StringIO()) as failed, redirect_stderr(io.StringIO()) as errors:
                    assert main(arguments) == 1
                assert failed.getvalue() == ""
                assert "Gitleaks configuration changed during policy comparison" in errors.getvalue()
                assert baseline.name in errors.getvalue()

    def test_gitleaks_preflight_failure_and_partial_scan_invalidate_old_reports(self, subtests):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "source.txt").write_bytes(b"fixture\n")
            policy = root / ".gitleaks.toml"
            settings = config.parse({}, root=root)
            output = root / "reports"
            output.mkdir()
            notes = output / "notes.json"
            notes.write_bytes(b"unrelated report\n")

            def native(binary, args, **kwargs):
                assert "--exit-code=3" in args
                fmt = args[args.index("--report-format") + 1]
                result = [] if fmt == "json" else {"version": "2.1.0", "runs": [{"tool": {}, "results": []}]}
                if fmt == "json" and native_status == 3:
                    result = [self.secret_finding("", "source.txt", 1)]
                Path(args[args.index("--report-path") + 1]).write_bytes(json.dumps(result).encode())
                return subprocess.CompletedProcess(args, native_status, b"RAW_SECRET", b"RAW_SECRET")

            with (
                attribute(security, "security_inventory", returns(("source.txt",))),
                attribute(security, "_binary", returns((root / "gitleaks", {}))),
                attribute(security, "run_git_bytes", self._fixture_history),
                attribute(security, "run_command_bytes", Recorder(native)) as run,
            ):
                for failure in ("invalid policy", "partial scan", "invalid history identity"):
                    with subtests.test(failure=failure), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
                        native_status = 0
                        assert security.scan_secrets(settings, output=output.name) == 0
                        assert security.show_secret_findings(settings, reports=output.name) is None
                        run.calls.clear()
                        if failure == "invalid policy":
                            policy.write_bytes(b"[invalid")
                            with pytest.raises(ValueError, match="valid UTF-8 TOML"):
                                security.scan_secrets(settings, output=output.name)
                            assert not run.calls
                            policy.unlink()
                        elif failure == "partial scan":
                            native_status = 1
                            assert security.scan_secrets(settings, output=output.name) == 2
                            assert "scan did not complete" in errors.getvalue()
                        else:
                            native_status = 3
                            assert security.scan_secrets(settings, output=output.name) == 2
                            assert "incomplete" in errors.getvalue()
                        expected = {notes} if native_status != 3 else {notes, output / "gitleaks-working.json"}
                        assert set(output.iterdir()) == expected
                        assert "RAW_SECRET" not in errors.getvalue()
                        with pytest.raises(ValueError, match="gitleaks-history.json"):
                            security.show_secret_findings(settings, reports=output.name)

    def test_gitleaks_findings_do_not_mask_a_later_native_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "source.txt").write_bytes(b"fixture\n")
            settings = config.parse({}, root=root)

            def native(binary, args, **kwargs):
                history = args[0] == "git"
                fmt = args[args.index("--report-format") + 1]
                if history and fmt == "sarif":
                    assert kwargs["timeout"] == 300
                    assert "--timeout=300" not in args
                    raise subprocess.TimeoutExpired(binary, kwargs["timeout"])
                result = [self.secret_finding("a" * 40, "source.txt", 1)] if history else []
                if fmt == "sarif":
                    result = {"version": "2.1.0", "runs": [{"tool": {}, "results": []}]}
                Path(args[args.index("--report-path") + 1]).write_bytes(json.dumps(result).encode())
                return subprocess.CompletedProcess(args, 3 if history else 0, b"", b"")

            with (
                attribute(security, "security_inventory", returns(("source.txt",))),
                attribute(security, "_binary", returns((root / "gitleaks", {}))),
                attribute(security, "run_git_bytes", self._fixture_history),
                attribute(security, "run_command_bytes", native),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as errors,
            ):
                assert security.scan_secrets(settings) == 124
                assert "Gitleaks (history): 1 finding(s)" in stdout.getvalue()
                assert "scan timed out" in errors.getvalue()
            assert {path.name for path in (root / "target" / "security").iterdir()} == {
                "gitleaks-history.json",
                "gitleaks-working.json",
                "gitleaks-working.sarif",
            }

    def test_cli_findings_are_actionable_once_per_scan_and_never_echo_matches(self, subtests):
        for scanner in ("osv", "secrets", "semgrep"):
            for behavior, expected in (
                ("findings", 1),
                ("clean", 0),
                ("error", 23),
                ("malformed", 1),
                ("malformed-json", 23),
                ("missing-json", 23),
                ("timeout", 124),
            ):
                with subtests.test(scanner=scanner, behavior=behavior), tempfile.TemporaryDirectory(prefix="scan café ") as directory:
                    if scanner == "secrets" and behavior == "malformed":
                        expected = 2
                    root = Path(directory).resolve()
                    (root / "uv.lock").write_bytes(b"version=1\n")
                    (root / "source café.py").write_bytes(b"value = 1\n")
                    (root / "rules.yml").write_bytes(b"rules: [{id: FAKE-RULE, languages: [python], pattern: value, message: fixture, severity: WARNING}]\n")
                    settings = config.parse({"semgrep": {"config": "rules.yml"}}, root=root)
                    fallback = behavior in {"malformed-json", "missing-json"}
                    found = behavior == "findings" or fallback

                    def native(binary, args, **kwargs):
                        if behavior == "timeout":
                            raise subprocess.TimeoutExpired("scanner", 600, output=b"RAW_SECRET", stderr=b"RAW_SECRET")
                        flag = "--output-file" if scanner == "osv" else "--report-path" if scanner == "secrets" else "--output"
                        destination = Path(args[args.index(flag) + 1])
                        fmt = (
                            args[args.index("--format") + 1]
                            if scanner == "osv"
                            else args[args.index("--report-format") + 1]
                            if scanner == "secrets"
                            else "json"
                            if "--json" in args
                            else "sarif"
                        )
                        if fallback and fmt == "json":
                            if behavior == "malformed-json":
                                destination.write_bytes(b"malformed MATCH_SECRET")
                            return subprocess.CompletedProcess([], 23, b"RAW_SECRET", b"RAW_SECRET")
                        sarif = {
                            "version": "2.1.0",
                            "runs": [
                                {
                                    "tool": {"driver": {"name": "Semgrep"}},
                                    "results": [
                                        {
                                            "ruleId": "FAKE-RULE",
                                            "message": {"text": "MESSAGE_SECRET"},
                                            "locations": [
                                                {
                                                    "physicalLocation": {
                                                        "artifactLocation": {"uri": "source café.py"},
                                                        "region": {"startLine": 7, "snippet": {"text": "REDACTED"}},
                                                    }
                                                }
                                            ],
                                            "partialFingerprints": {"commitMessage": "COMMIT_SECRET"},
                                        }
                                    ]
                                    if found
                                    else [],
                                }
                            ],
                        }
                        if fmt == "sarif":
                            value = sarif
                        elif scanner == "osv":
                            value = {
                                "results": [
                                    {
                                        "source": {"path": str(root / "uv.lock")},
                                        "packages": [
                                            {
                                                "package": {"name": "fixture", "version": "1.2.3"},
                                                "vulnerabilities": [{"id": "FAKE-VULN", "summary": "SUMMARY_SECRET"}] if found else [],
                                            }
                                        ],
                                    }
                                ]
                            }
                        elif scanner == "secrets":
                            value = (
                                [
                                    {
                                        "RuleID": "FAKE-RULE",
                                        "File": "source café.py",
                                        "StartLine": 7,
                                        "StartColumn": 1,
                                        "EndLine": 7,
                                        "EndColumn": 2,
                                        "Commit": "a" * 40 if args[0] == "git" else "",
                                        "Secret": "REDACTED",
                                        "Match": "MATCH_SECRET",
                                        "Message": "COMMIT_SECRET",
                                        "Description": "DESCRIPTION_SECRET",
                                        "Fragment": "FRAGMENT_SECRET",
                                    }
                                ]
                                if found
                                else []
                            )
                        else:
                            value = {
                                "results": [
                                    {
                                        "check_id": "FAKE-RULE",
                                        "path": str(root / "source café.py"),
                                        "start": {"line": 7},
                                        "end": {"line": 7},
                                        "extra": {"message": "MESSAGE_SECRET", "lines": "MATCH_SECRET"},
                                    }
                                ]
                                if found
                                else [],
                                "errors": [],
                                "paths": {"scanned": [str(root / "source café.py")]},
                            }
                        destination.write_bytes(b"malformed" if behavior == "malformed" else json.dumps(value).encode())
                        if scanner == "semgrep":
                            Path(args[args.index("--sarif-output") + 1]).write_bytes(json.dumps(sarif).encode())
                        status = 23 if behavior == "error" else 3 if scanner == "secrets" and found else 0
                        return subprocess.CompletedProcess([], status, b"RAW_SECRET", b"RAW_SECRET")

                    stdout, stderr = io.StringIO(), io.StringIO()
                    with (
                        substitute("research_repo_tools.cli.config.load", returns(settings)),
                        attribute(security, "security_inventory", returns(("uv.lock", "source café.py"))),
                        attribute(semgrep_scan, "security_inventory", returns(("source café.py",))),
                        attribute(security, "_binary", returns((root / "scanner", {}))),
                        attribute(semgrep_tool, "verify", returns(semgrep_tool.VerifiedScanner(root / "scanner", "1.189.0"))),
                        attribute(security, "run_git_bytes", self._fixture_history),
                        attribute(security, "run_command_bytes", native),
                        redirect_stdout(stdout),
                        redirect_stderr(stderr),
                    ):
                        command = (
                            ["semgrep", "scan", "--include", "*.py"]
                            if scanner == "semgrep"
                            else ["security", scanner, *(["uv.lock"] if scanner == "osv" else [])]
                        )
                        assert main(["--root", str(root), *command]) == expected
                    output = stdout.getvalue() + stderr.getvalue()
                    assert "_SECRET" not in output
                    if fallback and scanner == "semgrep":
                        assert "no report published" in output
                        assert list((root / "target").rglob("*.sarif")) == []
                    elif found:
                        assert "1 finding(s)" in output
                        assert "exit 1" in output
                        assert "exit 0" not in output
                        assert ".sarif" in output
                        if fallback:
                            assert "exit 23" in output
                            assert list((root / "target").rglob("*.json")) == []
                            assert len(list((root / "target").rglob("*.sarif"))) == (2 if scanner == "secrets" else 1)
                        else:
                            assert ".json" in output
                        if scanner == "osv" and not fallback:
                            assert "uv.lock" in output
                            assert "fixture" in output
                            assert "1.2.3" in output
                            assert output.count("FAKE-VULN") == 1
                        else:
                            assert "source café.py" in output
                            assert ":7" in output
                            assert output.count("FAKE-RULE") == (2 if scanner == "secrets" else 1)
                            if scanner == "secrets":
                                assert "Gitleaks (history)" in output
                                assert "Gitleaks (working tree)" in output
                    elif scanner == "secrets" and behavior == "error":
                        assert "exit 23); no report published" in output
                        assert list((root / "target").rglob("gitleaks-*")) == []
                    elif behavior in {"clean", "error"}:
                        assert "0 finding(s)" in output
                        assert f"exit {expected}" in output
                    elif behavior == "timeout":
                        assert "timed out" in output
                    else:
                        assert "no report published" in output

    def test_report_directories_reject_links_before_mutation(self, subtests):
        with tempfile.TemporaryDirectory(prefix="report links ") as directory:
            root = Path(directory).resolve()
            (root / "uv.lock").write_bytes(b"version = 1\n")
            (root / "source.py").write_bytes(b"value = 1\n")
            (root / "rules.yml").write_bytes(b"rules: [{id: fixture, languages: [python], pattern: value, message: fixture, severity: WARNING}]\n")
            external = root / "external"
            (external / "nested").mkdir(parents=True)
            for parent in (external, external / "nested"):
                for name in ("osv-12.json", "osv-12.sarif", "gitleaks-history.json", "gitleaks-history.sarif", "12.json", "12.sarif"):
                    (parent / name).write_bytes(b"external report\n")
            original = snapshot(external)
            alias = root / "output link"
            link_directory(alias, external)
            assert alias.resolve() == external
            settings = config.parse({"semgrep": {"config": "rules.yml"}}, root=root)
            for scanner in ("osv", "secrets", "semgrep"):
                for suffix in ("", "nested", "new/child"):
                    with subtests.test(scanner=scanner, suffix=suffix):
                        output = str(alias / suffix)
                        with (
                            attribute(security, "security_inventory", returns(("uv.lock",))),
                            attribute(security, "_binary", returns((root / "osv-scanner", {}))),
                            attribute(semgrep_scan, "security_inventory", returns(("source.py",))),
                            attribute(semgrep_tool, "verify", returns(semgrep_tool.VerifiedScanner(root / "semgrep", "1.189.0"))),
                            attribute(security, "run_command_bytes", Recorder(returns(subprocess.CompletedProcess([], 0, b"", b"")))) as run,
                        ):
                            with pytest.raises(ValueError, match="report directory.*(?:symlink|junction)"):
                                if scanner == "osv":
                                    security.scan_osv(settings, ("uv.lock",), output=output)
                                elif scanner == "secrets":
                                    security.scan_secrets(settings, output=output)
                                else:
                                    semgrep_scan.scan(settings, include=("*.py",), output=output)
                            assert not run.calls
                        assert not (external / "new").exists()
                        assert original == snapshot(external)

    def test_numbered_reports_are_removed_before_scanning(self, subtests):
        self._assert_numbered_reports_removed(subtests, linked=False)

    def test_numbered_report_symlinks_are_removed_without_following_targets(self, subtests):
        self._assert_numbered_reports_removed(subtests, linked=True)

    def _assert_numbered_reports_removed(self, subtests, *, linked):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "uv.lock").write_bytes(b"version = 1\n")
            (root / "source.py").write_bytes(b"value = 1\n")
            external = root / "external.json"
            (root / "rules.yml").write_bytes(b"rules: [{id: fixture, languages: [python], pattern: value, message: fixture, severity: WARNING}]\n")
            external.write_bytes(b"external report\n")
            settings = config.parse({"semgrep": {"config": "rules.yml"}}, root=root)
            for scanner, prefix in (("osv", "osv-"), ("semgrep", "")):
                with subtests.test(scanner=scanner):
                    output = root / scanner
                    output.mkdir()
                    stale = [output / f"{prefix}{index}.{fmt}" for index in (0, 1, 12) for fmt in ("json", "sarif")]
                    preserved = [output / name for name in ("notes.json", "gitleaks-history.sarif", f"{prefix}1.json.bak", f"{prefix}latest.json")]
                    preserved.append(output / ("0.json" if prefix else "osv-0.json"))
                    for index, path in enumerate(stale):
                        if linked:
                            try:
                                path.symlink_to(external if index % 2 else root / "absent.json")
                            except OSError as error:
                                if getattr(error, "winerror", None) == 1314:
                                    pytest.skip("native symlink fixtures require Windows symlink privileges")
                                raise
                            assert path.is_symlink()
                            assert path.exists() == bool(index % 2)
                        else:
                            path.write_bytes(b"previous report\n")
                    for path in preserved:
                        path.write_bytes(b"previous report\n")
                    nested = output / "nested"
                    nested.mkdir()
                    (nested / f"{prefix}12.json").write_bytes(b"nested report\n")

                    def native(_binary, _args, **_kwargs):
                        if scanner == "osv":
                            assert all(not path.exists() and not path.is_symlink() for path in stale)
                        else:
                            assert all(path.exists() or path.is_symlink() for path in stale)
                        assert all(path.read_bytes() == b"previous report\n" for path in preserved)
                        # A failed native scan must not leave reports from a larger inventory.
                        return subprocess.CompletedProcess([], 19, b"", b"")

                    with (
                        attribute(security, "security_inventory", returns(("uv.lock",))),
                        attribute(security, "_binary", returns((root / "osv-scanner", {}))),
                        attribute(semgrep_scan, "security_inventory", returns(("source.py",))),
                        attribute(semgrep_tool, "verify", returns(semgrep_tool.VerifiedScanner(root / "semgrep", "1.189.0"))),
                        attribute(security, "run_command_bytes", Recorder(native)) as run,
                    ):
                        status = (
                            security.scan_osv(settings, ("uv.lock",), output=scanner)
                            if prefix
                            else semgrep_scan.scan(settings, include=("*.py",), output=scanner)
                        )
                    assert status == 19
                    assert len(run.calls) == (2 if scanner == "osv" else 1)
                    if scanner == "osv":
                        assert (nested / f"{prefix}12.json").read_bytes() == b"nested report\n"
                    else:
                        assert list(output.iterdir()) == []
                    assert external.read_bytes() == b"external report\n"

    def test_installed_baseline_authority_and_nonmutating_drift(self):
        authority = python_baseline.baseline()
        assert authority.requirement == importlib.metadata.metadata("research-repo-tools")["Requires-Python"]
        assert authority.package_version == importlib.metadata.version("research-repo-tools")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = (
                f'[project]\nrequires-python={json.dumps(authority.requirement)}\n[tool.uv]\npackage=false\nrequired-version="==0.12.19"\n'
                f'[dependency-groups]\ntooling=["research-repo-tools=={authority.package_version}"]\n'
                "[tool.research-repo-tools.toolchain]\ninherit-python=true\n"
                '[tool.research-repo-tools.toolchain.binaries]\ngitleaks="8.30.1"\nosv-scanner="2.6.0"\n'
            )
            (root / "pyproject.toml").write_text(manifest, encoding="utf-8", newline="\n")
            (root / ".python-version").write_bytes(authority.selected.encode() + b"\r\n")
            assert python_baseline.drift(root) == ()
            tools = load(config.load(root=root))
            assert [tool.name for tool in tools.binaries] == ["gitleaks", "osv-scanner"]
            (root / ".python-version").write_bytes(b"3.13\r\n")
            before = {path.name: path.read_bytes() for path in root.iterdir()}
            with pytest.raises(ValueError, match="shared Python drift"):
                load(config.load(root=root))
            assert before == {path.name: path.read_bytes() for path in root.iterdir()}

    def test_lockfile_coverage_and_native_status(self):
        with tempfile.TemporaryDirectory(prefix="consumer with spaces ") as directory:
            root = Path(directory).resolve()
            (root / "uv.lock").write_bytes(b"version = 1\n")
            args_seen = []

            def native(binary, args, **kwargs):
                args_seen.append(args)
                assert args[args.index("--lockfile") + 1] == ":" + str(root / "uv.lock")
                value = (
                    {"results": [{"source": {"path": str(root / "uv.lock")}, "packages": [{"package": {"name": "example"}}]}]}
                    if args[args.index("--format") + 1] == "json"
                    else {"version": "2.1.0", "runs": [{"tool": {}, "results": []}]}
                )
                Path(args[args.index("--output-file") + 1]).write_bytes(json.dumps(value).encode("utf-8"))
                return subprocess.CompletedProcess([], 19, b"", b"")

            with (
                attribute(security, "security_inventory", returns(("uv.lock",))),
                attribute(security, "_binary", returns((Path("osv-scanner"), {}))),
                attribute(security, "run_command_bytes", native),
            ):
                assert security.scan_osv(config.parse({}, root=root), ("uv.lock",)) == 19
            assert len(args_seen) == 2
            assert len(list((root / "target/security").iterdir())) == 2

    def test_documentation_bytes_and_original_line_numbers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "docs.rs"
            original = b"//! Documentation\r\n//! ```rust\r\n//! # let value = 1;\r\n//! assert_eq!(value, 1);\r\n//! ```\r\n"
            path.write_bytes(original)
            assert rust_blocks(path) == ("\n\nlet value = 1;\nassert_eq!(value, 1);\n",)
            assert path.read_bytes() == original

    def test_malformed_osv_sarif_invocations_fail_without_publishing(self):
        with tempfile.TemporaryDirectory(prefix="scanner consumer ") as directory:
            root = Path(directory).resolve()
            (root / "uv.lock").write_bytes(b"version = 1\n")
            settings = config.parse({}, root=root)

            def native(_binary, args, **_kwargs):
                output = args[args.index("--output-file") + 1]
                value = (
                    {"results": [{"source": {"path": str(root / "uv.lock")}, "packages": [{"package": {"name": "example"}}]}]}
                    if args[args.index("--format") + 1] == "json"
                    else {"version": "2.1.0", "runs": [{"tool": {}, "results": [], "invocations": [{"executionSuccessful": "false"}]}]}
                )
                Path(output).write_bytes(json.dumps(value).encode())
                return subprocess.CompletedProcess([], 0, b"", b"")

            with (
                attribute(security, "security_inventory", returns(("uv.lock",))),
                attribute(security, "_binary", returns((root / "osv-scanner", {}))),
                attribute(security, "run_command_bytes", native),
            ):
                assert security.scan_osv(settings, ("uv.lock",)) == 1
                assert not (root / "target/security/osv-0.sarif").exists()
