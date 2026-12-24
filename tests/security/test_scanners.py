"""Blocking native report/status contracts and full-history/current-file coverage."""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_repo_tools import _criterion_secrets, config, security, toolchain, toolchain_config
from research_repo_tools.complete_runs import RUN_SCHEMA_V3, run_identity
from research_repo_tools.evidence import deterministic_json, serialize_evidence
from research_repo_tools.publication import publish_publication
from research_repo_tools.run_reports import load_run_report_plan
from research_repo_tools.trial_schedule import SequentialOrder, TrialSchedule
from tests.doubles import Recorder, attribute, returns, temporary_mapping
from tests.fixture_environment import git_environment
from tests.fixtures import commit_fixture_tree, fixture_git, fixture_git_text, suite_acquisition
from tests.fixtures.gitleaks import TUKEY, pinned_gitleaks
from tests.performance.public_rendering_consumer import fixture as rendering_fixture
from tests.performance.public_suite_acquisition_consumer import AcquisitionCase


@pytest.fixture
def consumer(tmp_path):
    (tmp_path / "uv.lock").write_bytes(b"version = 1\n")
    (tmp_path / "new file.txt").write_bytes(b"new uncommitted synthetic secret\r\n")
    return config.Config(root=tmp_path)


def sarif(findings=()):
    return {"version": "2.1.0", "runs": [{"tool": {"driver": {"name": "scanner"}}, "results": list(findings)}]}


@pytest.mark.parametrize("behavior,expected", [("ok", 0), ("findings", 1), ("error", 23), ("missing", 1), ("malformed", 1), ("incomplete", 1)])
def test_osv_fresh_report_coverage_and_exit_status(consumer, behavior, expected):
    destination = consumer.root / "target/security"
    destination.mkdir(parents=True)
    stale = destination / "osv-0.json"
    stale.write_bytes(b"old success report")
    seen = []

    def run(binary, args, **kwargs):
        seen.append(args)
        assert "--no-call-analysis=go" in args and "--no-call-analysis=rust" in args
        assert args[args.index("--lockfile") + 1] == ":" + str((consumer.root / "uv.lock").resolve())
        path = Path(args[args.index("--output-file") + 1])
        fmt = args[args.index("--format") + 1]
        result = {
            "results": [
                {
                    "source": {"path": str(consumer.root / "uv.lock")},
                    "packages": [{"package": {"name": "fixture"}, "vulnerabilities": [{"id": "FAKE-1"}] if behavior == "findings" else []}],
                }
            ]
        }
        if behavior == "incomplete":
            result["results"] = []
        if behavior != "missing":
            path.write_bytes(b"invalid" if behavior == "malformed" else json.dumps(result if fmt == "json" else sarif()).encode())
        return subprocess.CompletedProcess([], 23 if behavior == "error" else 0, b"", b"")

    with (
        attribute(security, "security_inventory", returns(("uv.lock",))),
        attribute(security, "_binary", returns((Path("osv"), {}))),
        attribute(security, "run_command_bytes", run),
    ):
        assert security.scan_osv(consumer, ("uv.lock",)) == expected
    assert len(seen) == 2
    if behavior in {"missing", "malformed", "incomplete"}:
        assert not stale.exists()
    else:
        assert stale.read_bytes() != b"old success report"


def test_osv_missing_inputs_dont_execute(consumer):
    with attribute(security, "security_inventory", returns(("uv.lock",))), attribute(security, "_binary", Recorder()) as binary, pytest.raises(ValueError):
        security.scan_osv(consumer, ("Cargo.lock",))
    assert not binary.calls


def test_shallow_history_blocks_before_scanner(consumer):
    with (
        attribute(security, "run_git_bytes", returns(subprocess.CompletedProcess([], 0, b"true\r\n", b""))),
        attribute(security, "_binary", Recorder()) as binary,
        pytest.raises(ValueError, match="non-shallow"),
    ):
        security.scan_secrets(consumer)
    assert not binary.calls


def test_uncommitted_files_and_redacted_reports(consumer):
    seen = []
    finding = {
        "RuleID": "synthetic",
        "File": "new file.txt",
        "Secret": "REDACTED",
        "Match": "adjacent secret",
        "Message": "commit message secret",
        "Fragment": "surrounding source",
        "StartLine": 1,
        "StartColumn": 1,
        "EndLine": 1,
        "EndColumn": 5,
    }
    sarif_finding = {
        "message": {"text": "synthetic"},
        "locations": [{"physicalLocation": {"region": {"snippet": {"text": "REDACTED"}}}}],
        "partialFingerprints": {"commitMessage": "commit message secret"},
    }
    # Summaries and exception comparisons only read finding identities.
    original = finding.copy()
    with attribute(security, "_load_report", returns([finding])):
        identities = security._secret_findings(Path("report.json"), "working", consumer.root)
    assert [item.rule for item in identities] == ["synthetic"]
    assert finding == original

    def run(binary, args, **kwargs):
        seen.append(args)
        assert {"--redact=100", "--ignore-gitleaks-allow", "--exit-code=3"}.issubset(args)
        assert not any(key.startswith("GITLEAKS_") for key in kwargs["env"])
        if args[0] == "dir":
            assert args[1] == "."
            assert (kwargs["cwd"] / "new file.txt").read_bytes() == b"new uncommitted synthetic secret\r\n"
        else:
            assert "--log-opts=--all --full-history --diff-merges=first-parent --no-renames" in args
        fmt = args[args.index("--report-format") + 1]
        record = finding | {"Commit": "a" * 40} if args[0] == "git" else finding
        Path(args[args.index("--report-path") + 1]).write_bytes(json.dumps([record] if fmt == "json" else sarif([sarif_finding])).encode())
        return subprocess.CompletedProcess([], 3, b"raw secret that must not be logged", b"")

    def git(args, **kwargs):
        if "config" in args:
            return subprocess.CompletedProcess(args, 1, b"", b"")
        return subprocess.CompletedProcess(args, 0, b"a" * 40 + b"\n" if "rev-list" in args else b"false\n", b"")

    with (
        attribute(security, "run_git_bytes", git),
        attribute(security, "security_inventory", returns(("new file.txt",))),
        attribute(security, "_binary", returns((Path("gitleaks"), {"GITLEAKS_CONFIG": "ambient"}))),
        attribute(security, "run_command_bytes", run),
    ):
        assert security.scan_secrets(consumer) == 1
    assert len(seen) == 4
    reports = list((consumer.root / "target/security").iterdir())
    assert len(reports) == 4
    for scope in ("working", "history"):
        expected = finding | {"Match": "REDACTED", "Message": "REDACTED", "Fragment": None}
        if scope == "history":
            expected["Commit"] = "a" * 40
        assert json.loads((consumer.root / f"target/security/gitleaks-{scope}.json").read_bytes()) == [expected]
        assert json.loads((consumer.root / f"target/security/gitleaks-{scope}.sarif").read_bytes()) == sarif(
            [sarif_finding | {"partialFingerprints": {"commitMessage": "REDACTED"}}]
        )


def test_unredacted_json_rejected():
    with pytest.raises(ValueError, match="unredacted"):
        security._redact_gitleaks_report([{"RuleID": "synthetic", "File": "file", "Secret": "not-redacted"}], "json", scope="working")


def test_scanner_does_not_publish_after_serialization_exceeds_read_limit(tmp_path):
    destination = tmp_path / "report.json"
    destination.write_bytes(b"old report")
    payload = b'{"values":[1,2,3]}'

    def native(_binary, args, **_kwargs):
        Path(args[0]).write_bytes(payload)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    with attribute(security, "REPORT_LIMIT", len(payload)), attribute(security, "run_command_bytes", native):
        assert (
            security._report_run(Path("scanner"), ["{report}"], destination, "json", root=tmp_path, env={}, prepare_report=lambda value, fmt: (value, False))
            == 1
        )
    assert not destination.exists()


@pytest.fixture
def managed_scanner(tmp_path, git_mutations_allowed, monkeypatch):
    binary = pinned_gitleaks()
    root = tmp_path.resolve() / "consumer"
    root.mkdir()
    fixture_git(root, "init", "--quiet", "--template=")
    (root / ".gitignore").write_bytes(b"target/\n")
    (root / ".python-version").write_bytes(b"3.15\n")
    (root / "pyproject.toml").write_bytes(b'[tool.uv]\nrequired-version="==0.14.0"\n[tool.research-repo-tools.toolchain.binaries]\ngitleaks="8.30.1"\n')
    (root / "report.toml").write_bytes(b'schema=2\ncurrent="docs/current.md"\narchive="docs/performance-runs"\ntitle="Timings"\n')
    settings = config.load(root=root)
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(root.parent / "managed tools"))
    runtime = toolchain.Runtime(toolchain_config.load(settings))
    managed = runtime.binary_path(runtime.plan.binaries[0])
    managed.parent.mkdir(parents=True)
    shutil.copy(binary, managed)
    return settings


def retained_run(root, *, split=False, data=TUKEY, neighbor=None):
    evidence = rendering_fixture(size=3 if split else 1, schema=RUN_SCHEMA_V3)
    document = json.loads(evidence.payload)
    for sample in document["phases"].values():
        for case in sample["cases"]:
            case["raw_files"]["tukey.json"] = base64.b64encode(data).decode("ascii")
            if neighbor is not None:
                case["storage_path"] = neighbor
    if split:
        # Align the second key and third value with real 8.30.1 directory scan boundaries.
        cases = document["phases"]["baseline"]["cases"]
        for index, offset in ((0, 124999), (1, 153620)):
            position = list(re.finditer(rb'tukey\.json": "', deterministic_json(document)))[index + 1].start()
            assert position < offset
            cases[index]["storage_path"] += "x" * (offset - position)
    return promote_run(root, replace(evidence, payload=deterministic_json(document)))


def promote_run(root, evidence):
    (root / "target").mkdir(exist_ok=True)
    for name, content in zip(("run.json", "evidence.json"), serialize_evidence(evidence), strict=True):
        (root / "target" / name).write_bytes(content)
    publish_publication(load_run_report_plan(root, "report.toml", payload="target/run.json", manifest="target/evidence.json"))
    return root / "docs/performance-runs/runs" / run_identity(evidence) / "run.json"


class TestEmbeddedScan(AcquisitionCase):
    def test_native_fragment_ends_inside_an_embedded_tukey_value(self, managed_scanner, monkeypatch):
        for tree in self.revisions.values():
            tree["bench.py"] = tree["bench.py"].replace(rb"[1, 2, 3, 4]\r\n", TUKEY)
        # Gitleaks only decodes printable ASCII. Keep host directory names out
        # of the retained commands even with a non-ASCII checkout or temp root.
        python = Path(sys.executable)
        monkeypatch.setenv("PATH", str(python.parent), prepend=os.pathsep)
        with attribute(suite_acquisition, "sys", SimpleNamespace(executable=python.name)):
            selected = suite_acquisition.plan(Path(os.devnull), ("shared",), owner="local")
        _, evidence = self.scheduled_fixture(TrialSchedule(1, SequentialOrder()), outputs=("x.md",), selected=selected)
        document = json.loads(evidence.payload)
        encoded = document["trials"][0]["payload"].encode("ascii")
        trial = base64.b64decode(encoded, validate=True)
        # Align a complete base64 quartet with the first native boundary,
        # cutting the inner Tukey value short without changing the trial.
        cut = (trial.index(base64.b64encode(TUKEY)) + 45) // 3 * 4
        padding = 125_000 - cut - evidence.payload.index(encoded)
        assert padding > 0
        document["declaration"]["outputs"] = ["x" * padding + "x.md"]
        root = managed_scanner.root
        run = promote_run(root, replace(evidence, payload=deterministic_json(document)))
        start = run.read_bytes().index(encoded)
        prefix = base64.b64decode(run.read_bytes()[start:125_000], validate=True)
        assert prefix.isascii()
        assert prefix == trial[: cut // 4 * 3]
        assert 42 < len(prefix.split(b'tukey.json": "')[-1]) <= 45
        commit_fixture_tree(root, "retain split trial")
        assert security.scan_secrets(managed_scanner, include_verified_tukey=True) == 1
        working = json.loads((root / "target/security/gitleaks-working.json").read_bytes())
        assert any("decoded:base64" in item["Tags"] and item["EndColumn"] - item["StartColumn"] + 1 == cut for item in working)
        assert security.scan_secrets(managed_scanner) == 0


def test_managed_gitleaks_verifies_full_and_split_retained_tukey_matches(managed_scanner, monkeypatch):
    root = managed_scanner.root
    run = retained_run(root, split=True)
    commit_fixture_tree(root, "promote existing run")
    native = {}
    original = security.run_command_bytes

    def observe(binary, args, **kwargs):
        result = original(binary, args, **kwargs)
        if args[args.index("--report-format") + 1] == "json":
            native[args[0]] = json.loads(Path(args[args.index("--report-path") + 1]).read_bytes())
        return result

    monkeypatch.setattr(security, "run_command_bytes", observe)
    status = security.scan_secrets(managed_scanner)
    assert {item["File"] for findings in native.values() for item in findings} == {run.relative_to(root).as_posix()}
    assert [item["Match"] for item in native["git"]] == ['tukey.json": "REDACTED"'] * 6
    assert sorted(item["Match"] for item in native["dir"]) == sorted(['tukey.json": "REDACTED"'] * 4 + ['ukey.json": "REDACTED"', 'tukey.json": "REDACTED'])
    assert status == 0
    second = retained_run(root)
    assert run.parent != second.parent
    commit_fixture_tree(root, "promote a different run")
    assert security.scan_secrets(managed_scanner) == 0
    assert {item["File"] for item in native["git"]} == {path.relative_to(root).as_posix() for path in (run, second)}
    assert not (root / ".gitleaks.toml").exists()
    for scope in ("history", "working"):
        report = root / f"target/security/gitleaks-{scope}.json"
        assert json.loads(report.read_bytes()) == []
        assert json.loads(report.with_suffix(".sarif").read_bytes())["runs"][0]["results"] == []


@pytest.mark.parametrize(
    "data",
    [
        b"[1,2,3]",
        b"[1,2,3,4,5]",
        b"[false,2,3,4]",
        b'[1,2,3,"4"]',
        b"[1,2,3,1e9999]",
        b"[1,2,NaN,4]",
        b"[1,2,3,Infinity]",
        b"[1,2.0000000000000001,2,4]",
        b'{"key": [1,2,3,4]}',
    ],
)
def test_only_four_ordered_finite_tukey_numbers_qualify(data):
    assert not _criterion_secrets._fences(base64.b64encode(data).decode("ascii"))


def test_tukey_only_visits_committed_observations_and_preserves_legacy_phases():
    assert not list(_criterion_secrets._fields(rendering_fixture(size=1).payload))
    unit = {"observations": {"current": {"sample": "observed"}}, "other": {"sample": "unrelated"}}
    assert list(_criterion_secrets._samples({"units": [unit]})) == ["observed"]
    events = [
        {"kind": "phase-complete", "sample": "abandoned"},
        {"kind": "abandoned"},
        {"kind": "phase-complete", "sample": "committed"},
        {"kind": "suite-complete", "unit": unit},
        {"kind": "phase-complete", "sample": "pending"},
    ]
    assert list(_criterion_secrets._samples({"trials": [{"lifecycle": {"events": events}}]})) == ["committed", "observed"]


def test_tukey_requires_exact_base64_and_utf8():
    raw = b"[-1.2,0,0,4e3]\r\n"
    encoded = base64.b64encode(raw).decode("ascii")
    assert _criterion_secrets._fences(encoded)
    assert encoded.endswith("==")
    noncanonical = encoded[:-3] + "h=="
    assert noncanonical != encoded and base64.b64decode(noncanonical) == raw
    for invalid in (noncanonical, encoded + "!", base64.b64encode(raw.decode().encode("utf-16")).decode("ascii")):
        with pytest.raises(ValueError):
            _criterion_secrets._fences(invalid)


def test_managed_gitleaks_keeps_credentials_and_other_rules(managed_scanner, capsys):
    root = managed_scanner.root
    credential = base64.b64encode(b"synthetic scanner regression credential").decode("ascii")
    neighbor = "api_key=" + credential
    run = retained_run(root, neighbor=neighbor)
    malformed = retained_run(root, data=json.dumps([1, 2, 3, credential]).encode())
    (root / "unrelated.json").write_bytes(deterministic_json({"tukey.json": credential}))
    (root / ".gitleaks.toml").write_bytes(rb"""[extend]
useDefault = true
[[rules]]
id = "fixture-rule"
regex = 'tukey\.json'
""")
    commit_fixture_tree(root, "synthetic scanner inputs")
    assert security.scan_secrets(managed_scanner) == 1
    for scope in ("history", "working"):
        report = root / f"target/security/gitleaks-{scope}.json"
        records = json.loads(report.read_bytes())
        results = json.loads(report.with_suffix(".sarif").read_bytes())["runs"][0]["results"]
        identities = sorted((item["File"], item["StartLine"], item["RuleID"]) for item in records)
        assert identities == sorted(
            (location["artifactLocation"]["uri"], location["region"]["startLine"], item["ruleId"])
            for item in results
            for location in [item["locations"][0]["physicalLocation"]]
        )
        for path, expected in ((run, b"storage_path"), (malformed, b"tukey.json"), (root / "unrelated.json", b"tukey.json")):
            lines = path.read_bytes().splitlines()
            relative = path.relative_to(root).as_posix()
            assert [line for name, line, rule in identities if name == relative and rule == "generic-api-key"] == [
                i for i, value in enumerate(lines, 1) if expected in value
            ]
            assert any(name == relative and rule == "fixture-rule" for name, _, rule in identities)
        assert all(item["Secret"] == item["Match"] == "REDACTED" for item in records)
        assert credential not in json.dumps([records, results])
    assert credential not in capsys.readouterr().out


def test_history_and_working_tukey_proofs_are_independent(managed_scanner):
    root = managed_scanner.root
    run = retained_run(root)
    manifest = run.with_name("evidence.json")
    original = manifest.read_bytes()
    manifest.unlink()
    commit_fixture_tree(root, "missing envelope")
    incomplete = fixture_git_text(root, "rev-parse", "HEAD")
    manifest.write_bytes(original)
    commit_fixture_tree(root, "only restore the envelope")
    assert security.scan_secrets(managed_scanner) == 1
    history = root / "target/security/gitleaks-history.json"
    working = root / "target/security/gitleaks-working.json"
    assert [item["Commit"] for item in json.loads(history.read_bytes())] == [incomplete] * 2
    assert json.loads(working.read_bytes()) == []
    manifest.write_bytes(original + b" ")
    assert security.scan_secrets(managed_scanner) == 1
    assert len(json.loads(working.read_bytes())) == 2
    manifest.write_bytes(original)
    run.write_bytes(run.read_bytes().replace(base64.b64encode(TUKEY), base64.b64encode(TUKEY + b" ")))
    assert security.scan_secrets(managed_scanner) == 1
    assert len(json.loads(working.read_bytes())) == 2


def test_policy_rejects_ambiguous_default_without_extension_path(tmp_path):
    policy = tmp_path / ".gitleaks.toml"
    policy.write_bytes(b"[extend]\nuseDefault = true\nusedefault = false\n")
    stage = tmp_path / "snapshot"
    stage.mkdir()
    with pytest.raises(ValueError, match="ambiguous usedefault keys"):
        security._GitleaksPolicySnapshot(tmp_path, stage).retain(policy)
    assert not list(stage.iterdir())


def test_partial_clone_identifies_missing_history_before_scanning(tmp_path, git_mutations_allowed):
    env = git_environment()
    source = tmp_path / "source"
    source.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()

    git = partial(fixture_git_text, source)
    git("init", "--quiet", "--template=")
    (source / "fixture.txt").write_bytes(b"original blob\n")
    git("add", "fixture.txt")
    git("commit", "-qm", "fixture")
    oid = git("rev-parse", "HEAD:fixture.txt")
    git("config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "partial"
    git("clone", "--no-checkout", "--filter=blob:none", source.as_uri(), str(clone))
    with pytest.raises(ValueError, match=f"partial clone .* lacks historical Git object {oid}"):
        security._capture_gitleaks_history(clone, stage, env)
    assert not (stage / "history.git").exists()
    assert fixture_git_text(clone, "cat-file", "blob", oid) == "original blob"
    mirror, verify = security._capture_gitleaks_history(clone, stage, env)
    assert fixture_git_text(mirror, "cat-file", "blob", oid) == "original blob"
    verify()


def test_pinned_gitleaks_matches_anchored_working_paths_with_relative_extensions(tmp_path, capsys, git_mutations_allowed):
    binary = pinned_gitleaks()

    root = tmp_path.resolve() / "repository"
    root.mkdir()
    env = git_environment()
    git = partial(fixture_git_text, root)
    git("init", "--quiet", "--template=")
    git("config", "diff.renames", "false")
    (root / "policies").mkdir()
    (root / "policies" / "shared.toml").write_bytes(b"extend.path = 'leaf.toml'\n")
    (root / "leaf.toml").write_bytes(
        rb"""[[rules]]
id = 'fixture-rule'
path = '^src[/\\]'
regex = 'synthetic-scanner-match'
"""
    )
    (root / ".gitleaks.toml").write_bytes(b"[extend]\npath = 'policies/shared.toml'\n")
    (root / "candidate.toml").write_bytes(b"Extend = { Path = 'policies/shared.toml' }\n")
    (root / "src").mkdir()
    (root / "src" / "new.txt").write_bytes(b"synthetic-scanner-match\n")
    (root / "outside.txt").write_bytes(b"synthetic-scanner-match\n")
    git("add", "src/new.txt", "outside.txt")
    git("commit", "-qm", "fixture")
    git("mv", "outside.txt", "src/renamed.txt")
    git("commit", "-qm", "rename fixture")
    renamed_commit = git("rev-parse", "HEAD")
    git("branch", "private-fixture", renamed_commit)
    hidden_ref = "refs/heads/private-fixture"
    git("config", "uploadpack.hideRefs", hidden_ref)
    assert git("ls-remote", str(root), hidden_ref) == ""
    git("rm", "src/renamed.txt")
    git("commit", "-qm", "remove rename fixture from the working tree")
    # A merge-only finding vanishes from the checkout. A local attributes rule
    # makes this file a text diff despite its committed binary declaration.
    primary = git("branch", "--show-current")
    (root / ".gitattributes").write_bytes(b"src/merge.txt -diff\n")
    git("add", ".gitattributes")
    git("commit", "-qm", "declare binary diff")
    git("switch", "-qc", "side-fixture")
    (root / "side.txt").write_bytes(b"side branch\n")
    git("add", "side.txt")
    git("commit", "-qm", "side branch")
    git("switch", "-q", primary)
    git("merge", "--no-ff", "--no-commit", "side-fixture")
    (root / "src" / "merge.txt").write_bytes(b"synthetic-scanner-match\n")
    git("add", "src/merge.txt")
    git("commit", "-qm", "merge fixture")
    merged_commit = git("rev-parse", "HEAD")
    git("rm", "src/merge.txt")
    git("commit", "-qm", "remove merge fixture")
    (root / ".git" / "info").mkdir(exist_ok=True)
    (root / ".git" / "info" / "attributes").write_bytes(b"src/merge.txt diff\n")
    captured_commit = git("rev-parse", "HEAD")
    (root / "src" / "late.txt").write_bytes(b"synthetic-scanner-match\n")
    git("add", "src/late.txt")
    git("commit", "-qm", "transient fixture")
    transient_commit = git("rev-parse", "HEAD")
    git("reset", "--hard", captured_commit)
    linked = root.parent / "linked worktree"
    git("worktree", "add", "--quiet", "--detach", str(linked), captured_commit)
    (linked / "src" / "linked.txt").write_bytes(b"synthetic-scanner-match\n")
    fixture_git_text(linked, "add", "src/linked.txt")
    fixture_git_text(linked, "commit", "-qm", "linked worktree fixture")
    linked_commit = fixture_git_text(linked, "rev-parse", "HEAD")
    settings = config.Config(root=root)

    native = security.run_command_bytes
    history_scans: list[Path] = []

    def scan(binary, args, **kwargs):
        if args[0] == "git":
            history_scans.append(kwargs["cwd"])
            assert fixture_git_text(kwargs["cwd"], "rev-parse", "--verify", hidden_ref) == renamed_commit
            if len(history_scans) == 2:
                git("update-ref", "refs/heads/transient", transient_commit)
                try:
                    return native(binary, args, **kwargs)
                finally:
                    git("update-ref", "-d", "refs/heads/transient")
        return native(binary, args, **kwargs)

    hook_environment = env | {"GIT_DIR": str(root / ".git"), "GIT_WORK_TREE": str(root)}
    with temporary_mapping(os.environ, hook_environment, clear=True), attribute(security, "_binary", returns((binary, hook_environment))):
        with attribute(security, "run_command_bytes", scan):
            security.check_secret_exceptions(settings, "candidate.toml")
        output = capsys.readouterr().out
        assert "Suppressed: 0 finding(s)" in output
        assert "Introduced: 0 finding(s)" in output
        assert "Matching locations: 5 finding(s)" in output
        assert "linked.txt" in output and f"at commit {linked_commit}" in output
        assert 'history "src/renamed.txt"' in output and f"at commit {renamed_commit}" in output
        assert 'working "src/new.txt"' in output
        assert "late.txt" not in output
        assert len(history_scans) == 2 and history_scans[0] == history_scans[1] != root
        assert "synthetic-scanner-match" not in output

        assert security.scan_secrets(settings) == 1
        report = root / "target" / "security" / "gitleaks-working.json"
        assert [finding["RuleID"] for finding in json.loads(report.read_bytes())] == ["fixture-rule"]
        native_history = json.loads(report.with_name("gitleaks-history.json").read_bytes())
        assert any(Path(finding["File"]).name == "renamed.txt" and finding["Commit"] == renamed_commit for finding in native_history)
        assert any(Path(finding["File"]).name == "merge.txt" and finding["Commit"] == merged_commit for finding in native_history)
        (root / ".gitleaksignore").write_bytes(b"src/new.txt:fixture-rule:1\n")
        with pytest.raises(ValueError, match=r"\.gitleaksignore.*absent"):
            security.check_secret_exceptions(settings, "candidate.toml")
        with pytest.raises(ValueError, match=r"\.gitleaksignore.*absent"):
            security.scan_secrets(settings)
        assert not report.exists()


def test_pinned_gitleaks_scopes_the_documented_allowlist(tmp_path, capsys, git_mutations_allowed):
    binary = pinned_gitleaks()
    runbook = (Path(__file__).resolve().parents[2] / "docs" / "RUNNING_CHECKS.md").read_text(encoding="utf-8")
    policy = next(block for block in re.findall(r"```toml\n(.*?)```", runbook, re.S) if "Reviewed numeric benchmark statistics" in block)
    match = re.search(r"regexes = \['\^([A-Za-z0-9]+)\$'\]", policy)
    assert match is not None
    root = tmp_path.resolve()
    (root / "proposed.toml").write_bytes(policy.encode("utf-8"))
    intended = "docs/performance-runs/example/run.json"
    nested = f"examples/{intended}"
    for name in (intended, nested):
        path = root / name
        path.parent.mkdir(parents=True)
        path.write_bytes(json.dumps({"api_key": match[1]}).encode("utf-8"))
    env = git_environment()
    with temporary_mapping(os.environ, env, clear=True), attribute(security, "_binary", returns((binary, env))):
        fixture_git(root, "init", "--quiet", "--template=")
        fixture_git(root, "add", "--", intended, nested)
        fixture_git(root, "commit", "-qm", "fixture")
        security.check_secret_exceptions(config.Config(root=root), "proposed.toml")
    output = capsys.readouterr().out
    suppressed, matching = output.split("Introduced: 0 finding(s)")
    assert "Suppressed: 2 finding(s)" in suppressed
    assert f'history "{intended}"' in suppressed and f'working "{intended}"' in suppressed
    assert nested not in suppressed
    assert "Matching locations: 2 finding(s)" in matching
    assert f'history "{nested}"' in matching and f'working "{nested}"' in matching
    assert match[1] not in output


def test_generated_inventory_exclusions(tmp_path):
    with attribute(security, "select_files", Recorder(returns(()))) as select:
        security.security_inventory(tmp_path, exclude=("private/**",))
    assert "**/.venv/**" in select.calls[-1].kwargs["exclude"]
    assert "private/**" in select.calls[-1].kwargs["exclude"]


@pytest.mark.parametrize("invocations", ["invalid", {}, [None], [{}], [{"executionSuccessful": "false"}]])
def test_malformed_sarif_invocations_are_rejected(invocations):
    value = sarif()
    value["runs"][0]["invocations"] = invocations
    with pytest.raises(ValueError, match="SARIF invocation"):
        security._sarif(value)
