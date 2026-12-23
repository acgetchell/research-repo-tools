"""Public Actions CLI contracts, also run from isolated distributions."""

import base64
import io
import json
import os
import shlex
import subprocess
import sys
import sysconfig
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path

import pytest

from research_repo_tools import action_updates, cli, files
from research_repo_tools.action_policy import ActionPolicy, ReviewedActionRelease, load_policy
from research_repo_tools.changelog import template
from research_repo_tools.process import get_safe_executable, resolve_executable
from tests.doubles import Recorder, attribute, raises, returns, substitute
from tests.fixture_environment import uv_environment
from tests.fixtures import snapshot

OLD = "1" * 40
NEW = "2" * 40


class TestActionsConsumer:
    @pytest.fixture(autouse=True)
    def prepare_actions_consumer(self, resources):
        self.temporary = tempfile.TemporaryDirectory()
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.policy = self.root / "selected.json"
        self.policy.write_bytes(json.dumps({"github_owned_allowed": False, "verified_allowed": False, "patterns_allowed": ["approved/action@*"]}).encode())
        self.workflow = self.root / "ci.yml"
        self.workflow.write_bytes(
            (
                f"name: example\r\non: push\r\npermissions: {{}}\r\njobs:\r\n  test:\r\n    steps:\r\n      - uses: 'approved/action@{OLD}' # v1.0.0 keep\r\n"
                f"      - uses: '$/.github/actions/setup' # v1.0.0 {OLD}\r\n"
                f"  same_repository:\r\n    uses: $/.github/workflows/check.yml # v1.0.0 {OLD}\r\n"
            ).encode()
        )
        self.update_policy = self.root / "updates.toml"
        self.update_policy.write_bytes(b'[actions]\n"approved/action" = "latest"\n')

    @pytest.mark.parametrize("action", ["allowlist", "check", "update"])
    def test_invalid_workflow_encoding_names_the_file_before_resolution(self, action):
        self.update_policy.write_bytes(b'[actions]\n"approved/action"="latest"\n[consistency]\nactions=["approved/action"]\n')
        policy = self.policy if action == "allowlist" else self.update_policy
        invalid = self.root / "invalid.yml"
        invalid.write_bytes(b"jobs: \xff")
        with attribute(action_updates, "resolve", raises(AssertionError("unexpected remote resolution"))):
            status, out, err = self.invoke(action, "--policy", str(policy), "ci.yml", invalid.name)
        assert (status, out) == (1, "")
        assert invalid.name in err and "UTF-8" in err
        assert invalid.read_bytes() == b"jobs: \xff"

    def test_reviewed_release_pins_subpaths_and_refuses_a_moved_upstream_tag(self):
        actions = ("approved/action/init", "approved/action/analyze")
        declaration = "[actions]\n" + "".join(f'"{action}" = "v1.0.0"\n' for action in actions)
        members = json.dumps(actions)
        declaration += f'\n[consistency]\nactions={members}\n[[consistency.releases]]\nactions={members}\ntag="v1.0.0"\ncommit="{OLD}"\n'
        self.update_policy.write_bytes(declaration.encode())
        parsed = load_policy(self.update_policy)
        assert parsed.reviewed_commits == dict.fromkeys(actions, OLD)
        with pytest.raises(TypeError):
            parsed.reviewed_commits[actions[0]] = NEW  # ty: ignore[invalid-assignment]  Exercise mutation by an untyped caller.
        original = self.workflow.read_bytes().replace(b"approved/action@", b"approved/action/init@")
        original = original.replace(b"  same_repository:", f"      - uses: approved/action/analyze@{OLD} # v1.0.0\r\n  same_repository:".encode())
        self.workflow.write_bytes(original)
        for refs in (original, original.replace(OLD.encode(), NEW.encode())):
            self.workflow.write_bytes(refs)
            code, _, error = self.invoke("check", "--policy", str(self.update_policy), "ci.yml")
            assert code == int(refs != original), error
            if refs != original:
                assert "differs from the reviewed release" in error
        self.workflow.write_bytes(original)
        with attribute(action_updates, "resolve", returns((NEW, "v1.0.0"))):
            code, _, error = self.invoke("update", "--policy", str(self.update_policy), "ci.yml")
        assert code == 1
        assert "upstream resolution differs" in error
        assert self.workflow.read_bytes() == original

    def test_installed_cli_reconciles_dependabot_candidates_in_workflows_composite_and_policy(self):
        setup, codeql = "astral-sh/setup-uv", "github/codeql-action"
        members = [f"{codeql}/{name}" for name in ("init", "analyze", "upload-sarif")]
        actions = json.dumps([setup, *members])
        old_setup, new_setup = f"{setup}@{OLD} # v10.4.0", f"{setup}@{NEW} # v10.4.1"
        codeql_sha = "3" * 40
        declaration = (
            (
                f'[actions]\n"{setup}" = "latest"\n"actions/upload-artifact" = "latest"\n'
                + "".join(f"'{action}' = 'v4.39.3' # reviewed\n" for action in members)
                + f"[consistency]\nactions = {actions}\n[[consistency.releases]]\nactions = {json.dumps(members)}\n"
                + f'tag = "v4.39.3"\ncommit = "{OLD}" # review record\n'
            )
            .replace("\n", "\r\n")
            .encode()
        )
        self.update_policy.write_bytes(declaration)
        workflow = (
            (
                f"jobs:\n  verify:\n    steps:\n      - uses: {new_setup}\n"
                f"      - uses: {members[0]}@{codeql_sha} # v4.39.5\n"
                + "".join(f"      - uses: {action}@{OLD} # v4.39.3\n" for action in members[1:])
                + f"      - uses: actions/upload-artifact@{OLD} # v7\n"
                + "        with: &receipt\n          name: café\n          path: receipt.json\n"
                + f"      - uses: actions/upload-artifact@{OLD} # v7\n        with: *receipt\n"
            )
            .replace("\n", "\r\n")
            .encode()
        )
        self.workflow.write_bytes(workflow)
        composite = self.root / "composites" / "setup" / "action.yml"
        composite.parent.mkdir(parents=True)
        # The unprefixed ref is distinct from the exact v10.4.1 candidate.
        unprefixed = f"{setup}@{OLD} # 10.4.1"
        original_composite = f"runs:\n  using: composite\n  steps:\n    - uses: {old_setup}\n    - uses: {unprefixed}\n".encode()
        composite.write_bytes(original_composite)

        # The real console entry point and gh argument transport run in both artifact installations.
        # Serve fixture API responses by exact endpoint, including annotated tag peeling.
        registry = self.root / "registry"

        def response(endpoint, data):
            path = registry / "repos" / endpoint
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(json.dumps(data).encode())

        annotated = "4" * 40
        for repo, tag, sha, kind in ((setup, "v10.4.1", NEW, "commit"), (codeql, "v4.39.5", annotated, "tag")):
            response(f"{repo}/git/ref/tags/{tag}", {"ref": f"refs/tags/{tag}", "object": {"sha": sha, "type": kind}})
        response(f"{codeql}/git/tags/{annotated}", {"object": {"type": "commit", "sha": codeql_sha}})
        response(f"{setup}/releases/latest", {"draft": False, "prerelease": False, "tag_name": "v10.4.1"})
        if os.name == "nt":
            (self.root / "gh.cmd").write_bytes(b'@echo off\r\nif not "%1"=="api" exit /b 2\r\nset "endpoint=%~2"\r\ntype "registry\\%endpoint:/=\\%"\r\n')
        else:
            gh = self.root / "gh"
            gh.write_bytes(b'#!/bin/sh\n[ "$1" = api ] || exit 2\nexec cat "registry/$2"\n')
            gh.chmod(0o755)
        executable = resolve_executable(Path(sysconfig.get_path("scripts")) / "research-repo-tools")
        env = {**os.environ, "PATH": str(self.root) + os.pathsep + os.environ["PATH"], "PYTHONIOENCODING": "utf-8"}

        def run(command, *flags, status=0):
            result = subprocess.run(
                [executable, "--root", self.root, "actions", command, "--policy", self.update_policy, "ci.yml", "composites", *flags],
                cwd=self.root,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )
            assert result.returncode == status, (result.stdout, result.stderr)
            return result.stderr if status else result.stdout

        def selected_bytes():
            return tuple(path.read_bytes() for path in (self.workflow, composite, self.update_policy))

        before = selected_bytes()
        diagnostic = run("check", status=1)
        assert "inconsistent astral-sh/setup-uv" in diagnostic and "differs from the reviewed release" in diagnostic
        candidates = ("--candidate", f"{setup}@v10.4.1={NEW}", "--candidate", f"{codeql}@v4.39.5")
        preview = run("update", *candidates, "--dry-run")
        plan = next(line.removeprefix("Plan ID: ") for line in preview.splitlines() if line.startswith("Plan ID: "))
        for path in ("ci.yml", "composites/setup/action.yml", "updates.toml"):
            assert f"+++ b/{path}" in preview
        assert selected_bytes() == before
        apply = (*candidates, "--apply-plan", plan)
        response(f"{setup}/releases/latest", {"draft": False, "prerelease": False, "tag_name": "v10.4.2"})
        response(f"{codeql}/git/tags/{annotated}", {"object": {"type": "commit", "sha": OLD}})
        assert "already names v4.39.5 with a different commit" in run("update", *apply, status=1)
        assert selected_bytes() == before
        response(f"{codeql}/git/tags/{annotated}", {"object": {"type": "commit", "sha": codeql_sha}})
        run("update", *apply)
        assert selected_bytes() == (
            workflow.replace(f"@{OLD} # v4.39.3".encode(), f"@{codeql_sha} # v4.39.5".encode()),
            original_composite.replace(old_setup.encode(), new_setup.encode()).replace(unprefixed.encode(), new_setup.encode()),
            declaration.replace(b"v4.39.3", b"v4.39.5").replace(OLD.encode(), codeql_sha.encode()),
        )
        assert "Actions pin consistency passed" in run("check")
        assert "0 files changed" in run("update", *apply)
        assert "+++ " not in run("update", *candidates, "--check")

    def test_action_policy_snapshots_the_caller_mappings(self):
        action = "approved/action"
        targets = {action: "v1.0.0"}
        checks = {action: ("action.yml", "scanner")}
        releases = [ReviewedActionRelease((action,), "v1.0.0", OLD)]
        policy = ActionPolicy(targets, checks, (action,), releases)  # ty: ignore[invalid-argument-type]  Exercise an untyped caller's mutable sequence.
        targets.clear()
        checks.clear()
        releases.clear()
        assert policy.targets == {action: "v1.0.0"}
        assert policy.compatibility == {action: ("action.yml", "scanner")}
        assert policy.reviewed_commits == {action: OLD}
        with pytest.raises(ValueError, match="reviewed tag"):
            replace(policy, targets={action: "v2.0.0"})
        with pytest.raises(ValueError, match="exactly once"):
            replace(policy, releases=policy.releases * 2)
        updated = replace(policy, targets={action: "v2.0.0"}, releases=(ReviewedActionRelease((action,), "v2.0.0", NEW),))
        assert updated.reviewed_commits == {action: NEW}
        assert policy.releases[0].tag == "v1.0.0"
        with pytest.raises(TypeError):
            policy.targets[action] = "v2.0.0"  # ty: ignore[invalid-assignment]  Exercise mutation by an untyped caller.
        with pytest.raises(TypeError):
            policy.compatibility[action] = ("other.yml", "scanner")  # ty: ignore[invalid-assignment]  Exercise mutation by an untyped caller.

    def invoke(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = cli.main(["--root", str(self.root), "actions", *arguments])
        return status, stdout.getvalue(), stderr.getvalue()

    def consistency_policy(self, target="latest"):
        self.update_policy.write_bytes(f'[actions]\n"approved/action" = "{target}"\n[consistency]\nactions = ["APPROVED/Action"]\n'.encode())

    def test_offline_consistency_accepts_synchronized_workflows_and_composites_without_writes(self):
        self.consistency_policy()
        composite = self.root / "composites" / "café setup" / "action.yaml"
        composite.parent.mkdir(parents=True)
        sha = "abcdef01" * 5
        self.workflow.write_bytes(self.workflow.read_bytes().replace(OLD.encode(), sha.upper().encode()))
        composite.write_bytes(
            (
                "\ufeffname: café setup\r\nruns:\r\n  using: composite\r\n  steps:\r\n"
                f"    - uses: &pin approved/action@{sha} # v1.0.0 another explanation\r\n"
                "    - uses: *pin\r\n"
                f"    - uses: approved/action/nested@{NEW} # v2\r\n"
                "    - uses: ./local\r\n    - uses: '$/.github/actions/setup'\r\n    - uses: docker://image:latest\r\n"
            ).encode("utf-8")
        )
        before = snapshot(self.root)
        # No subprocess (including gh), sockets, or pin resolution may be used.
        with (
            attribute(subprocess, "Popen", raises(AssertionError("offline check launched a process"))),
            substitute("socket.socket", raises(AssertionError("offline check opened a socket"))),
            attribute(action_updates, "resolve", raises(AssertionError("offline check resolved latest"))),
        ):
            status, output, error = self.invoke("check", "--policy", str(self.update_policy), "ci.yml", "composites", str(composite))
        assert status == 0, error
        assert "1 identities in 2 files" in output
        assert snapshot(self.root) == before

    def test_workflow_only_bump_reports_stale_composite_and_each_kind_of_drift(self, subtests):
        self.consistency_policy()
        composite = self.root / "action.yml"
        composite.write_bytes(f"runs:\n  using: composite\n  steps:\n    - uses: approved/action@{OLD} # v1.0.0\n".encode())
        original = self.workflow.read_bytes()
        for sha, tag in ((NEW, "v1.0.0"), (OLD, "v2.0.0"), (NEW, "v2.0.0")):
            with subtests.test(sha=sha, tag=tag):
                changed = original.replace(OLD.encode(), sha.encode()).replace(b"v1.0.0", tag.encode())
                self.workflow.write_bytes(changed)
                status, output, error = self.invoke("check", "--policy", str(self.update_policy), "ci.yml", "action.yml")
                assert status == 1
                assert output == ""
                for diagnostic in ("inconsistent approved/action", "ci.yml:7", "action.yml:4", OLD, sha, "v1.0.0", tag):
                    assert diagnostic in error
                assert self.workflow.read_bytes() == changed
                assert f"approved/action@{OLD} # v1.0.0".encode() in composite.read_bytes()

    def test_explicit_policy_tag_must_match_even_with_a_single_workflow_pin(self, subtests):
        before = self.workflow.read_bytes()
        for target, expected in (("v1.0.0", 0), ("latest", 0), ("v2.0.0", 1), ("1.0.0", 1)):
            with subtests.test(target=target):
                self.consistency_policy(target)
                status, _, error = self.invoke("check", "--policy", str(self.update_policy), "ci.yml")
                assert status == expected, error
                if expected:
                    for diagnostic in ("ci.yml:7", "version comment 'v1.0.0'", f"explicit policy tag '{target}'", "updates.toml"):
                        assert diagnostic in error
                assert self.workflow.read_bytes() == before

    def test_consistency_identities_are_independent_of_update_and_compatibility_targets(self):
        self.update_policy.write_bytes(
            b'[actions]\n"unrelated/target"="v3"\n[consistency]\nactions=["approved/action"]\n'
            b'[compatibility."unrelated/wrapper"]\npath="support/versions"\ntool="scanner"\n'
        )
        status, _, error = self.invoke("check", "--policy", str(self.update_policy), "ci.yml")
        assert status == 0, error

    def test_missing_identity_names_the_declared_scan_scope(self, subtests):
        self.update_policy.write_bytes(b'[actions]\n[consistency]\nactions=["approved/action/Nested"]\n')
        for scope in (("ci.yml",), ("empty workflows",)):
            with subtests.test(scope=scope):
                (self.root / "empty workflows").mkdir(exist_ok=True)
                status, _, error = self.invoke("check", "--policy", str(self.update_policy), *scope)
                assert status == 1
                assert "approved/action/Nested" in error
                assert "configured scope" in error
                # Config resolves the CLI root, including Windows short names.
                assert str(self.root.resolve() / scope[0]) in error

    def test_missing_identity_reports_scope_from_a_resolved_root_alias(self, subtests):
        (self.root / "nested").mkdir()
        alias = self.root / "nested" / ".."
        assert str(alias) != str(alias.resolve())
        assert alias.samefile(self.root)
        with attribute(self, "root", alias):
            self.test_missing_identity_names_the_declared_scan_scope(subtests)

    def test_invalid_policy_identities_name_the_file_and_section(self, subtests):
        for section, declaration in (
            ("actions", '[actions]\n"approved/*"="latest"\n'),
            ("compatibility", '[actions]\n[compatibility."approved/*"]\npath="support/versions"\ntool="scanner"\n'),
        ):
            with subtests.test(section=section):
                self.update_policy.write_bytes(declaration.encode())
                for command in ("check", "update"):
                    status, output, error = self.invoke(command, "--policy", str(self.update_policy), "ci.yml")
                    assert status == 1
                    assert output == ""
                    assert str(self.update_policy) in error
                    assert f"{section}.approved/*" in error
                    assert "expected exact owner/repo" in error
                    assert "Traceback" not in error

    def test_packaged_check_uses_provisioned_environment_without_sync(self, monkeypatch, tmp_path):
        monkeypatch.setenv("UV_WORKING_DIR", str(tmp_path))
        self.consistency_policy()
        workflows = self.root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_bytes(self.workflow.read_bytes())
        (workflows.parent / "action-updates.toml").write_bytes(self.update_policy.read_bytes())
        (self.root / "justfile").write_text(template("justfile"), encoding="utf-8", newline="\n")
        # Synchronizing this manifest would require unavailable dependencies.
        (self.root / "pyproject.toml").write_bytes(
            b'[project]\nname="offline-consumer"\nversion="0.0.0"\nrequires-python=">=3.15"\n'
            b'[dependency-groups]\ntooling=["rrt-offline-fixture-unavailable==0.0.0"]\n[tool.uv]\npackage=false\n'
        )
        before = snapshot(self.root)
        with tempfile.TemporaryDirectory() as cache:
            env = {
                **uv_environment(Path(cache)),
                "PYTHONDONTWRITEBYTECODE": "1",
                "UV_OFFLINE": "1",
                "UV_PROJECT_ENVIRONMENT": sys.prefix,
                "UV_PYTHON_DOWNLOADS": "never",
            }
            result = subprocess.run(
                [get_safe_executable("just"), "--justfile", str(self.root / "justfile"), "actions-check"],
                timeout=60,
                cwd=self.root,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        assert result.returncode == 0, result.stderr
        assert "Actions pin consistency passed" in result.stdout
        assert snapshot(self.root) == before

    def test_malformed_selected_pins_report_file_and_line(self, subtests):
        self.consistency_policy()
        for scalar, diagnostic in (
            ("approved/action@v1 # v1", "full commit SHA"),
            (f"approved/action@{OLD[:7]} # v1", "full commit SHA"),
            (f"approved/action@{'g' * 40} # v1", "full commit SHA"),
            (f"approved/action@{OLD}", "inline version comment"),
            (f"approved/action@{OLD} # v1-beta", "inline version comment"),
            (f"approved/action@{OLD} # v01.0", "invalid stable version comment"),
            (f">-\n        approved/action@{OLD}\n    # v1", "inline version comment"),
            ("approved/action", "unsupported uses reference"),
            (f"approved/action/../bad@{OLD} # v1", "expected exact"),
        ):
            with subtests.test(scalar=scalar):
                before = f"jobs:\n  call:\n    uses: {scalar}\n".encode()
                self.workflow.write_bytes(before)
                status, output, error = self.invoke("check", "--policy", str(self.update_policy), "ci.yml")
                assert status == 1
                assert output == ""
                assert "ci.yml:3" in error
                assert diagnostic in error
                assert "Traceback" not in error
                assert self.workflow.read_bytes() == before

    def test_packaged_recipes_share_workflow_only_or_explicit_composite_scope(self, subtests):
        source = template("justfile")
        justfile = self.root / "justfile"
        for composite in (None, ".github/actions/café setup/action.yml"):
            with subtests.test(composite=composite):
                configured = source
                if composite is not None:
                    configured = configured.replace(
                        'actions_inputs := quote(".github/workflows")',
                        f'actions_inputs := quote(".github/workflows") + " " + quote("{composite}")',
                    )
                justfile.write_text(configured, encoding="utf-8", newline="\n")
                for recipe, command in (("actions-check", "check"), ("update-actions", "update")):
                    result = subprocess.run(
                        [get_safe_executable("just"), "--justfile", str(justfile), "--dry-run", recipe],
                        timeout=60,
                        cwd=self.root,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        check=True,
                    )
                    arguments = shlex.split(result.stderr)
                    assert arguments[arguments.index("actions") :] == [
                        "actions",
                        command,
                        "--policy",
                        ".github/action-updates.toml",
                        ".github/workflows",
                        *([composite] if composite else []),
                        *(["$@"] if command == "update" else []),
                    ]

    def test_allowlist_checks_job_calls_and_sequence_steps(self):
        original = self.workflow.read_bytes()
        assert self.invoke("allowlist", "--policy", str(self.policy), str(self.workflow))[0] == 0
        self.workflow.write_bytes(original + f"  call:\r\n    uses: other/repo/.github/workflows/test.yml@{OLD}\r\n".encode())
        before = self.workflow.read_bytes()
        status, _, error = self.invoke("allowlist", "--policy", str(self.policy), str(self.workflow))
        assert status == 1
        assert "ci.yml:12" in error
        assert "no approved identity 'other/repo/.github/workflows/test.yml'" in error
        assert self.workflow.read_bytes() == before

    def test_publishing_policy_retains_exact_authentication_commit(self):
        auth = "rust-lang/crates-io-auth-action"
        sha = "c6f97d42243bad5fab37ca0427f495c86d5b1a18"
        self.policy.write_bytes(
            json.dumps({"github_owned_allowed": False, "verified_allowed": False, "patterns_allowed": ["actions/checkout@*", f"{auth}@{sha}"]}).encode()
        )
        original = (
            "name: publish\non: workflow_dispatch\npermissions: {}\njobs:\n  publish:\n"
            "    runs-on: ubuntu-latest\n    permissions:\n      contents: read\n      id-token: write\n"
            f"    steps:\n      - uses: actions/checkout@{OLD}\n      - uses: {auth}@{sha}\n"
        ).encode()
        self.workflow.write_bytes(original)
        args = ("allowlist", "--policy", str(self.policy), str(self.workflow))
        status, _, error = self.invoke(*args)
        assert status == 0, error
        changed = original.replace(f"{auth}@{sha}".encode(), f"{auth}@{NEW}".encode())
        self.workflow.write_bytes(changed)
        status, output, error = self.invoke(*args)
        assert status == 1
        assert output == ""
        assert f"permitted references: {auth}@{sha}" in error
        assert "@*" not in error
        assert self.workflow.read_bytes() == changed

    def test_exact_constraints_on_steps_job_calls_and_composites(self, subtests):
        sha = "abcdef01" * 5
        action = "approved/action/Nested"
        self.policy.write_bytes(
            json.dumps(
                {"github_owned_allowed": False, "verified_allowed": False, "patterns_allowed": [f"APPROVED/Action/Nested@{sha.upper()}", "approved/action@*"]}
            ).encode()
        )
        for prefix, context in [
            ("jobs:\n  call:\n    uses:", "jobs.call.uses"),
            ("jobs:\n  check:\n    steps:\n      - uses:", "jobs.check.steps[0].uses"),
            ("runs:\n  using: composite\n  steps:\n    - uses:", "runs.steps[0].uses"),
        ]:
            for ref in (sha, sha.upper(), NEW, sha[:7], "v1", "main", "bad ref", f"{sha}@other"):
                with subtests.test(context=context, ref=ref):
                    before = f"{prefix} '{action}@{ref}'\n".encode()
                    self.workflow.write_bytes(before)
                    status, _, error = self.invoke("allowlist", "--policy", str(self.policy), str(self.workflow))
                    expected = 0 if ref.lower() == sha else 1
                    assert status == expected, error
                    if expected:
                        assert "ci.yml:" in error
                        assert f"{action}@{ref}" in error
                        assert "@*" not in error
                    assert self.workflow.read_bytes() == before

    def test_composite_allowlist_handles_styles_aliases_and_exact_nested_identity(self):
        composite = self.root / "action.yml"
        original = (
            "name: setup\ndescription: nested setup action\nruns:\n  using: composite\n  steps:\n"
            f"    - uses: &approved 'approved/action@{OLD}'\n    - uses: *approved\n"
            f'    - name: quoted\n      uses: "approved/action@{OLD}"\n'
            f"    - uses: >-\n        approved/action@{OLD}\n"
            "    - uses: ./local\n    - uses: '$/.github/actions/setup'\n    - uses: docker://image:latest\n"
            "    - run: echo 'uses are data here'\n      shell: bash\n"
            f"    - uses: approved/action/nested@{OLD}\n"
        ).encode()
        composite.write_bytes(original)
        args = ("allowlist", "--policy", str(self.policy), str(self.workflow), str(composite))
        status, _, error = self.invoke(*args)
        assert status == 1
        assert "action.yml:17" in error
        assert "runs.steps[8].uses" in error
        assert "no approved identity 'approved/action/nested'" in error
        self.policy.write_bytes(
            json.dumps(
                {"github_owned_allowed": False, "verified_allowed": False, "patterns_allowed": [f"approved/action@{OLD}", f"approved/action/nested@{OLD}"]}
            ).encode()
        )
        status, _, error = self.invoke(*args)
        assert status == 0, error
        composite.write_bytes(original.replace(f"approved/action@{OLD}".encode(), f"approved/action@{NEW}".encode(), 1))
        status, _, error = self.invoke(*args)
        assert status == 1
        assert "action.yml:6" in error
        assert "runs.steps[0].uses" in error
        assert "runs.steps[1].uses" in error

    def test_composite_update_previews_and_publishes_only_selected_reference_bytes(self, subtests):
        directory = self.root / "actions" / "setup"
        directory.mkdir(parents=True)
        composite = directory / "action.yaml"
        for newline in ("\n", "\r\n"):
            with subtests.test(newline=repr(newline)):
                original = (
                    (
                        "\ufeffname: café setup\ndescription: 🧪 keep these bytes\nruns:\n  using: composite\n  steps:\n"
                        f'    - uses: "approved/action@{OLD}" # v1.0.0 keep\n'
                        f"    - uses: approved/action/nested@{OLD} # v1.0.0 keep\n"
                        f"    - uses: '$/.github/actions/setup' # v1.0.0 {OLD}\n"
                    )
                    .replace("\n", newline)
                    .encode("utf-8")
                )
                composite.write_bytes(original)
                before_workflow = self.workflow.read_bytes()
                args = ("update", "--policy", str(self.update_policy), str(self.workflow), str(directory.parent))
                with attribute(action_updates, "resolve", returns((NEW, "v2.0.0"))):
                    assert self.invoke(*args, "--dry-run")[0] == 0
                    assert self.invoke(*args, "--check")[0] == 1
                    assert composite.read_bytes() == original
                    assert self.workflow.read_bytes() == before_workflow
                    status, report, error = self.invoke(*args)
                    assert status == 0, error
                    assert "runs.steps[0].uses" in report
                    assert "Skipped" in report
                    expected = original.replace(f'approved/action@{OLD}" # v1.0.0'.encode(), f'approved/action@{NEW}" # v2.0.0'.encode())
                    assert composite.read_bytes() == expected
                    expected_workflow = before_workflow.replace(f"approved/action@{OLD}' # v1.0.0".encode(), f"approved/action@{NEW}' # v2.0.0".encode())
                    assert self.workflow.read_bytes() == expected_workflow
                    assert self.invoke(*args, "--check")[0] == 0
                    assert composite.read_bytes() == expected
                self.workflow.write_bytes(before_workflow)

    def test_invalid_composite_aborts_updates_to_all_inputs(self, subtests):
        # Sort after ci.yml so a valid workflow candidate is prepared first.
        composite = self.root / "z-action.yml"
        workflow_before = self.workflow.read_bytes()
        for scalar in (
            "approved/action@v1 # v1",
            f"approved/action@{OLD}",
            f"&pin approved/action@{OLD} # v1",
            f">-\n        approved/action@{OLD}\n      # v1",
        ):
            with subtests.test(scalar=scalar):
                before = f"runs:\n  using: composite\n  steps:\n    - uses: {scalar}\n".encode()
                composite.write_bytes(before)
                with attribute(action_updates, "resolve", returns((NEW, "v2.0.0"))):
                    status, output, error = self.invoke("update", "--policy", str(self.update_policy), str(self.workflow), str(composite))
                assert status == 1, error
                assert "action.yml:" in error
                assert "Applied" not in output
                assert "Update " not in output
                assert composite.read_bytes() == before
                assert self.workflow.read_bytes() == workflow_before

    def test_preview_check_apply_and_idempotence_keep_other_bytes(self):
        def run(command, arguments, **_kwargs):
            assert command == "gh"
            assert arguments[0] == "api"
            endpoint = arguments[1]
            if endpoint.endswith("/releases/latest"):
                value = {"draft": False, "prerelease": False, "tag_name": "v2.0.0"}
            else:
                assert endpoint.endswith("/git/ref/tags/v2.0.0"), endpoint
                value = {"ref": "refs/tags/v2.0.0", "object": {"type": "commit", "sha": NEW}}
            return subprocess.CompletedProcess([command, *arguments], 0, json.dumps(value), "")

        before = self.workflow.read_bytes()
        args = ("update", "--policy", str(self.update_policy), str(self.workflow))
        with attribute(action_updates, "run_safe_command", run):
            assert self.invoke(*args, "--dry-run")[0] == 0
            assert self.invoke(*args, "--check")[0] == 1
            assert self.workflow.read_bytes() == before
            status, report, error = self.invoke(*args)
            assert status == 0, error
            assert f"{OLD} (# v1.0.0) -> {NEW} (# v2.0.0)" in report
            expected = before.replace(f"approved/action@{OLD}' # v1.0.0".encode(), f"approved/action@{NEW}' # v2.0.0".encode())
            assert self.workflow.read_bytes() == expected
            assert self.invoke(*args, "--check")[0] == 0
            assert self.workflow.read_bytes() == expected

    def test_retained_wrapper_uses_upstream_support_and_authoritative_tool_pin(self):
        wrapper = "example/wrapper"
        self.workflow.write_bytes(f"jobs:\n  check:\n    steps:\n      - uses: {wrapper}@{OLD} # v1\n".encode())
        (self.root / "pyproject.toml").write_bytes(b'[dependency-groups]\ndev=["scanner==1.2.3"]\n')
        self.update_policy.write_bytes(b'[actions]\n[compatibility."example/wrapper"]\npath="support/versions"\ntool="scanner"\n')
        args = ("update", "--policy", str(self.update_policy), str(self.workflow), "--check")
        for content, status in [(b"1.2.2 sha\n", 1), (b"1.2.3 sha\n", 0)]:
            data = {"encoding": "base64", "content": base64.b64encode(content).decode()}
            with attribute(action_updates, "run_safe_command", returns(subprocess.CompletedProcess([], 0, json.dumps(data), ""))):
                result, _, error = self.invoke(*args)
            assert result == status, error
            if status:
                assert "does not support tool version 1.2.3" in error

    def test_failed_lookup_preserves_workflow_and_has_no_completion_report(self, subtests):
        before = self.workflow.read_bytes()
        for payload in (
            "invalid JSON",
            '{"draft":true,"draft":false,"prerelease":false,"tag_name":"v2.0.0"}',
            '{"draft":false,"prerelease":false,"tag_name":"v2.0.0","unknown":NaN}',
            "[" * 2000 + "0" + "]" * 2000,
        ):
            with subtests.test(payload=payload[:80]):
                with attribute(action_updates, "run_safe_command", Recorder(returns(subprocess.CompletedProcess([], 0, payload, "")))) as command:
                    status, output, error = self.invoke("update", "--policy", str(self.update_policy), str(self.workflow))
                assert status == 1
                assert "GitHub API returned invalid JSON" in error
                assert len(command.calls) == 1
                assert "Applied" not in output
                assert self.workflow.read_bytes() == before

    def test_decoder_limits_report_policy_path_and_preserve_workflow(self, subtests):
        before = self.workflow.read_bytes()
        for payload in (b"[" * 2000 + b"0" + b"]" * 2000, b'{"number":' + b"1" * 10000 + b"}"):
            with subtests.test(payload_length=len(payload)):
                self.policy.write_bytes(payload)
                status, output, error = self.invoke("allowlist", "--policy", str(self.policy), str(self.workflow))
                assert status == 1
                assert "selected.json" in error
                assert "Traceback" not in error
                assert output == ""
                assert self.workflow.read_bytes() == before

    def test_staging_edit_to_unchanged_input_prevents_all_publication(self):
        before = self.workflow.read_bytes()
        other = self.root / "unchanged.yml"
        original_other = f"jobs:\n  call:\n    uses: other/action@{OLD} # v1\n".encode()
        other.write_bytes(original_other)
        edited = original_other + b"# editor save\r\n"
        names = sorted(path.name for path in self.root.iterdir())
        stage = files._stage_bytes

        def edit_during_staging(target, payload):
            staged = stage(target, payload)
            other.write_bytes(edited)
            return staged

        with (
            attribute(action_updates, "resolve", returns((NEW, "v2.0.0"))),
            attribute(files, "_stage_bytes", edit_during_staging),
        ):
            status, output, error = self.invoke("update", "--policy", str(self.update_policy), str(self.workflow), str(other))
        assert status == 1
        assert "file changed before publication" in error
        assert "Applied" not in output
        assert "Update " not in output
        assert self.workflow.read_bytes() == before
        assert other.read_bytes() == edited
        assert sorted(path.name for path in self.root.iterdir()) == names
