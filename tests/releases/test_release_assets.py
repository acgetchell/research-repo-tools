"""Provenance must join one immutable producer, complete attempt and promotion."""

import copy
import gzip
import hashlib
import importlib
import inspect
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import yaml

from research_repo_tools import release_validation as release
from research_repo_tools.just_inspect import dry_run
from tests.fixtures import configure_fixture_git, fixture_git_text

ROOT = Path(__file__).resolve().parents[2]
COMMIT = "a" * 40
TAG = "v0.2.3"
NAMES = release.distribution_names(TAG)
WORKFLOW = {"id": 12, "path": ".github/workflows/ci.yml", "name": "Package checks", "state": "active"}


def run(commit=COMMIT):
    return {
        "id": 123,
        "run_attempt": 1,
        "workflow_id": 12,
        "path": WORKFLOW["path"],
        "name": WORKFLOW["name"],
        "event": "push",
        "head_branch": "main",
        "head_sha": commit,
        "repository": {"id": 99, "full_name": release.REPOSITORY},
        "head_repository": {"id": 99, "full_name": release.REPOSITORY},
        "pull_requests": [],
        "status": "completed",
        "conclusion": "success",
    }


def jobs(commit=COMMIT):
    return [
        {
            "id": index,
            "run_id": 123,
            "run_attempt": 1,
            "head_sha": commit,
            "head_branch": "main",
            "name": name,
            "status": "completed",
            "conclusion": "success",
            "steps": [{"name": step, "status": "completed", "conclusion": "success"} for step in steps],
        }
        for index, (name, steps) in enumerate(release.POLICY.required_steps, 10)
    ]


def distributions(*, version="0.2.3", package="research-repo-tools"):
    metadata = f"Metadata-Version: 2.3\nName: {package}\nVersion: {version}\n".encode()
    wheel, sdist = io.BytesIO(), io.BytesIO()
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(zipfile.ZipInfo("research_repo_tools-0.2.3.dist-info/METADATA"), metadata)
    with tarfile.open(fileobj=sdist, mode="w:") as archive:
        member = tarfile.TarInfo("research_repo_tools-0.2.3/PKG-INFO")
        member.size = len(metadata)
        archive.addfile(member, io.BytesIO(metadata))
    return dict(zip(NAMES, (wheel.getvalue(), gzip.compress(sdist.getvalue(), mtime=0)), strict=True))


def zipped(contents):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        for name, payload in contents.items():
            archive.writestr(zipfile.ZipInfo(name), payload)
    return result.getvalue()


def artifact(identifier, name, payload, *, commit=COMMIT):
    return {
        "id": identifier,
        "name": name,
        "digest": f"sha256:{hashlib.sha256(payload).hexdigest()}",
        "size_in_bytes": len(payload),
        "expired": False,
        "workflow_run": {"id": 123, "repository_id": 99, "head_repository_id": 99, "head_branch": "main", "head_sha": commit},
    }


def mock_remote(monkeypatch, *, commit=COMMIT):
    """Fake authenticated transport, not selection, extraction or verification policy."""
    run_command = subprocess.run
    contents = distributions()
    distribution_zip = zipped(contents)
    producer = artifact(31, "distributions-1", distribution_zip, commit=commit)
    manifest = {
        "schema": release.SCHEMA,
        "repository": release.REPOSITORY,
        "repository_id": 99,
        "run": release._identity(run(commit)),
        "jobs": {job["name"]: job["id"] for job in jobs(commit)},
        "artifact": release._artifact(producer, run(commit), "distributions-1"),
        "version": "0.2.3",
        "files": {name: hashlib.sha256(payload).hexdigest() for name, payload in contents.items()},
    }
    manifest_bytes = release._bytes(manifest)
    evidence_zip = zipped({release.MANIFEST: manifest_bytes, release.VALIDATION_BUNDLE: b"original signed main bundle"})
    evidence = artifact(32, "validated-evidence-1", evidence_zip, commit=commit)
    state: dict[str, Any] = {
        "run": run(commit),
        "runs": [run(commit)],
        "jobs": [*jobs(commit), {"id": 19, "name": "release-evidence", "run_attempt": 1, "status": "completed", "conclusion": "success"}],
        "artifacts": [producer, evidence],
        "zip": {31: distribution_zip, 32: evidence_zip},
        "contents": contents,
        "manifest": manifest_bytes,
        "calls": [],
        "release": None,
        "tag_commit": commit,
        "signature_defect": None,
        "downloads": {},
        "listing": [],
        "uploaded": None,
    }

    def api(endpoint, *, repository=release.REPOSITORY):
        state["calls"].append(endpoint)
        state["calls"].append(("api-repository", repository))
        if endpoint == "actions/workflows/ci.yml":
            return copy.deepcopy(WORKFLOW)
        if endpoint.startswith("actions/workflows/12/runs?"):
            return {"workflow_runs": copy.deepcopy(state["runs"])}
        if endpoint == "actions/runs/123":
            return copy.deepcopy(state["run"])
        if "/attempts/" in endpoint and "/jobs?" in endpoint:
            return {"jobs": copy.deepcopy(state["jobs"])}
        if endpoint.startswith("actions/runs/123/artifacts?"):
            return {"artifacts": copy.deepcopy(state["artifacts"])}
        if endpoint.startswith("actions/artifacts/"):
            return copy.deepcopy(next(entry for entry in state["artifacts"] if entry["id"] == int(endpoint.rsplit("/", 1)[1])))
        if endpoint == f"git/ref/tags/{TAG}":
            return {"ref": f"refs/tags/{TAG}", "object": {"type": "tag", "sha": "b" * 40}}
        if endpoint == f"git/tags/{'b' * 40}":
            return {"sha": "b" * 40, "object": {"type": "commit", "sha": state["tag_commit"]}}
        if endpoint == "releases/17":
            return copy.deepcopy(state["release"])
        pytest.fail(f"unexpected API endpoint {endpoint}")

    def gh(*args, cwd=None):
        state["calls"].append(args)
        if args[:2] == ("attestation", "verify"):
            # Preserve verification as an explicit trust boundary: verify CLI
            # constraints and emulate only its already-authenticated JSON output.
            expected = {"--repo": release.REPOSITORY, "--signer-digest": commit, "--source-digest": commit, "--format": "json"}
            assert "--deny-self-hosted-runners" in args
            for flag, value in expected.items():
                assert args[args.index(flag) + 1] == value
            origin = Path(args[2]).name == release.MANIFEST
            assert args[args.index("--source-ref") + 1] == ("refs/heads/main" if origin else f"refs/tags/{TAG}")
            assert args[args.index("--signer-workflow") + 1] == f"{release.REPOSITORY}/.github/workflows/{'ci' if origin else 'prepare-release'}.yml"
            bundle = Path(args[args.index("--bundle") + 1]).read_bytes()
            assert bundle == (b"original signed main bundle" if origin else b"signed promotion bundle")
            if state["signature_defect"] == "signature":
                raise subprocess.CalledProcessError(1, ["gh"], stderr="invalid signed digest")
            if origin:
                assert Path(args[2]).read_bytes() == state["manifest"]
                predicate = {}
            else:
                subject = Path(args[2])
                if subject.read_bytes() != state["contents"][subject.name]:
                    raise subprocess.CalledProcessError(1, ["gh"], stderr="subject differs from signed distribution")
                predicate = json.loads(state["signed_predicate"])
            run_id, attempt = (123, 1) if origin else (456, 1)
            certificate = {"runInvocationURI": f"https://github.com/{release.REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}", "buildTrigger": "push"}
            if state["signature_defect"] == "attempt":
                certificate["runInvocationURI"] += "9"
            elif state["signature_defect"] == "event":
                certificate["buildTrigger"] = "pull_request"
            elif state["signature_defect"] == "predicate":
                predicate = {"wrong": "predicate"}
            return json.dumps([{"verificationResult": {"signature": {"certificate": certificate}, "statement": {"predicate": predicate}}}])
        if args[:3] == ("api", "--paginate", "--slurp"):
            return json.dumps([state["listing"]])
        if args == ("repo", "view", "--json", "url", "--jq", ".url"):
            return f"https://github.com/{release.REPOSITORY}\n"
        if args[:2] == ("release", "create"):
            assert cwd is None and "--draft" in args and "--verify-tag" in args and "--repo" not in args
            return ""
        if args[:2] == ("release", "upload"):
            assert "--clobber" not in args
            assert cwd is not None and all(not Path(name).is_absolute() and "#" not in name for name in args[-3:])
            state["uploaded"] = {Path(name).name: (cwd / name).read_bytes() for name in args[-3:]}
            return ""
        pytest.fail(f"unexpected gh args {args}")

    def execute(args, **kwargs):
        if Path(args[0]).name.lower() in {"git", "git.exe"}:
            assert Path(args[0]).is_absolute()
            return run_command(args, **kwargs)
        state["calls"].append(tuple(args))
        assert args[:2] == ["gh", "api"] and kwargs["timeout"] == 120 and kwargs["check"]
        identifier = int(args[2].split("/")[-2] if args[2].endswith("/zip") else args[2].split("/")[-1])
        data = state["zip"][identifier] if "/actions/artifacts/" in args[2] else state["downloads"][identifier]
        kwargs["stdout"].write(data)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(release, "api", api)
    monkeypatch.setattr(release, "gh", gh)
    monkeypatch.setattr(release.subprocess, "run", execute)
    monkeypatch.setenv("GITHUB_RUN_ID", "456")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_REPOSITORY", release.REPOSITORY)
    return state


@pytest.fixture
def remote(monkeypatch):
    return mock_remote(monkeypatch)


def prepare(tmp_path, remote, commit=COMMIT):
    """Seal the simulated signer's predicate once, independently of subsequent checkout edits."""
    release.promote(TAG, commit, tmp_path / "dist", tmp_path / "promotion.json", attempts=1, interval=0)
    remote["signed_predicate"] = (tmp_path / "promotion.json").read_bytes()
    bundle = tmp_path / "promotion.sigstore.json"
    bundle.write_bytes(b"signed promotion bundle")
    return bundle


@pytest.fixture
def checkout(tmp_path, monkeypatch, git_mutations_allowed):
    """Exercise checkout identity with real Git, isolated from user configuration."""
    root = tmp_path / "release café with spaces"
    root.mkdir()
    git = partial(fixture_git_text, root)
    git("init", "--quiet", "--template=", "--initial-branch=main", "--object-format=sha1")
    (root / "pyproject.toml").write_bytes(b'[project]\nname = "research-repo-tools"\nversion = "0.2.3"\n')
    (root / ".gitignore").write_bytes(b"/dist/\n")
    (root / "dist").mkdir()
    (root / "dist/existing.whl").write_bytes(b"preserve existing local artifacts")
    git("add", "--", ".gitignore", "pyproject.toml")
    git("commit", "--quiet", "-m", "Release fixture")
    assert git("status", "--porcelain", "--untracked-files=all") == ""
    remote = mock_remote(monkeypatch, commit=git("rev-parse", "HEAD"))
    select_run = release.select_main_run

    def select_without_waiting(*args, **kwargs):
        return select_run(*args, **kwargs, sleep=lambda _: pytest.fail("local inspection must not wait for pending CI"))

    monkeypatch.setattr(release, "select_main_run", select_without_waiting)
    monkeypatch.chdir(root)
    for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(release.sys, "argv", ["release_assets.py", "evidence"])
    return root, git, remote


def test_local_evidence_verifies_retained_bytes_without_writing_checkout(checkout, capsys):
    root, git, remote = checkout
    commit = git("rev-parse", "HEAD")
    before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert release.main() == 0
    selection = json.loads(capsys.readouterr().out)
    assert selection == {
        "tag": TAG,
        "commit": commit,
        "run": release._identity(run(commit)),
        "artifact": release._artifact(remote["artifacts"][0], run(commit), "distributions-1"),
        "evidence_artifact": release._artifact(remote["artifacts"][1], run(commit), "validated-evidence-1"),
        "files": {name: hashlib.sha256(payload).hexdigest() for name, payload in remote["contents"].items()},
    }
    assert {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()} == before
    verified = [call for call in remote["calls"] if isinstance(call, tuple) and call[:2] == ("attestation", "verify")]
    assert len(verified) == 1
    assert not Path(verified[0][2]).is_relative_to(root) and not Path(verified[0][2]).exists()
    assert remote["uploaded"] is None and remote["release"] is None
    assert not any(isinstance(call, tuple) and call[0] == "release" for call in remote["calls"])


def test_maintainer_summary_invokes_the_existing_inspector_once(monkeypatch, capsys):
    result = {"tag": TAG, "commit": COMMIT, "run": release._identity(run()), "artifact": {"id": 42, "digest": "sha256:" + "a" * 64}}
    calls = []

    def inspect(root):
        calls.append(root)
        return result

    monkeypatch.setattr(release, "inspect_evidence", inspect)
    monkeypatch.setattr(release.sys, "argv", ["release_assets.py", "evidence", "--format", "summary"])
    assert release.main() == 0
    summary = capsys.readouterr().out
    assert COMMIT in summary and "Signature: passed" in summary
    assert "Benchmark evidence: not configured" in summary
    assert calls == [Path.cwd()]

    def failure(root):
        raise ValueError("missing retained evidence; inspect the complete original attempt")

    monkeypatch.setattr(release, "inspect_evidence", failure)
    assert release.main() == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "missing retained evidence" in output.err


@pytest.mark.parametrize(
    ("damage", "diagnostic"),
    [
        ("untracked", "requires a clean checkout"),
        ("modified", "requires a clean checkout"),
        ("staged", "requires a clean checkout"),
        ("wrong-root", "requires the repository root"),
        ("wrong-package", "requires the research-repo-tools package"),
        ("unstable-version", "require a canonical stable vX.Y.Z tag"),
        ("missing-commit", "HEAD"),
    ],
)
def test_local_evidence_rejects_invalid_checkout_before_remote_access(checkout, monkeypatch, damage, diagnostic, capsys):
    root, git, remote = checkout
    if damage == "untracked":
        (root / "untracked café.txt").write_bytes(b"untracked\n")
    elif damage in {"modified", "staged"}:
        (root / "pyproject.toml").write_bytes((root / "pyproject.toml").read_bytes() + b"# changed\n")
        if damage == "staged":
            git("add", "--", "pyproject.toml")
    elif damage == "wrong-root":
        monkeypatch.chdir(root / "dist")
    elif damage == "wrong-package":
        (root / "pyproject.toml").write_bytes(b'[project]\nname = "other-package"\nversion = "0.2.3"\n')
        git("commit", "--quiet", "-am", "Wrong package")
    elif damage == "unstable-version":
        (root / "pyproject.toml").write_bytes(b'[project]\nname = "research-repo-tools"\nversion = "0.2.3rc1"\n')
        git("commit", "--quiet", "-am", "Unstable version")
    else:
        git("symbolic-ref", "HEAD", "refs/heads/unborn")
    assert release.main() == 1
    assert not remote["calls"]
    output = capsys.readouterr()
    assert output.out == "" and "Release assets failed:" in output.err
    assert diagnostic in output.err


def test_commit_identity_rejects_abbreviated_sha():
    with pytest.raises(ValueError, match="expected a full lowercase commit SHA"):
        release._commit("abcdef")


@pytest.mark.parametrize("damage", ["pending", "missing-evidence", "bad-signature", "moved-tag", "changed-checkout"])
def test_local_evidence_failure_preserves_files_and_emits_no_selection(checkout, monkeypatch, damage, capsys):
    root, git, remote = checkout
    if damage == "pending":
        remote["runs"][0].update(status="in_progress", conclusion=None)
    elif damage == "missing-evidence":
        remote["artifacts"].pop()
    elif damage == "bad-signature":
        remote["signature_defect"] = "signature"
    elif damage == "moved-tag":
        remote["tag_commit"] = "c" * 40
    else:
        gh = release.gh

        def change_checkout(*args):
            nonlocal before
            result = gh(*args)
            if args[:2] == ("attestation", "verify"):
                assert {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()} == before
                git("commit", "--quiet", "--allow-empty", "-m", "Changed checkout")
                assert git("rev-parse", "HEAD") != remote["tag_commit"]
                before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
            return result

        monkeypatch.setattr(release, "gh", change_checkout)
    before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert release.main() == 1
    output = capsys.readouterr()
    assert output.out == "" and "Release assets failed:" in output.err
    if damage == "changed-checkout":
        assert "checkout changed during evidence inspection" in output.err
    assert {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()} == before
    assert remote["uploaded"] is None and remote["release"] is None


def test_maintainer_evidence_recipe_accepts_local_and_shared_commands():
    local = dry_run(ROOT, "release-evidence").stderr
    assert 'scripts/release_handoff.py evidence "$@"' in local
    shared = dry_run(ROOT, "release-evidence", ["verify", "policy with spaces.toml", "--output", "selection.json"]).stderr
    assert 'research-repo-tools release evidence "$@"' in shared
    guide = (ROOT / "docs/RELEASING.md").read_text(encoding="utf-8")
    assert "```bash\njust release-evidence\n```" in guide
    assert "scripts/release_handoff.py evidence" in dry_run(ROOT, "release-evidence", ["268"]).stderr
    assert "scripts/release_handoff.py draft" in dry_run(ROOT, "release-draft", [TAG]).stderr


@pytest.fixture
def release_handoff(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("release_handoff")


@pytest.mark.parametrize(
    "option, value, diagnostic",
    [("--res", "101", "unrecognized arguments"), ("--resume-fetch", "0", "positive GitHub ID"), ("--recover-run", "-1", "positive GitHub ID")],
)
def test_recovery_requires_an_exact_option_and_positive_id(release_handoff, monkeypatch, capsys, option, value, diagnostic):
    args = ["workflow", "benchmarks", TAG, option, value]
    monkeypatch.setattr("sys.argv", ["release_handoff.py", *args])
    for invoke in (release_handoff.main, lambda: release_handoff.cli.main(["release", *args])):
        with pytest.raises(SystemExit) as stopped:
            invoke()
        assert stopped.value.code == 2
        output = capsys.readouterr()
        assert output.out == ""
        assert diagnostic in output.err


def test_handoff_reports_a_missing_executable_on_stderr(release_handoff, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RRT_RELEASE_CHECKOUT", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["release_handoff.py", "target-path", TAG])
    assert release_handoff.main() == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "Required executable 'gh' not found in PATH or at the explicit path\n"


@pytest.mark.parametrize("operation", ["event-receipt", "check-dispatch"])
def test_release_handoff_routes_hosted_operations_through_the_event_guard(release_handoff, tmp_path, monkeypatch, capsys, operation):
    output = tmp_path / "dispatch-output"
    monkeypatch.setenv("RRT_RELEASE_CHECKOUT", str(ROOT))
    monkeypatch.setenv("GITHUB_REPOSITORY", "other/project")
    monkeypatch.setattr("sys.argv", ["release_handoff.py", "workflow", operation, "--output", str(output)])
    assert release_handoff.main() == 1
    assert "unexpected workflow repository" in capsys.readouterr().err
    assert not output.exists()


def release_pr(commit, branch=f"release/{TAG}"):
    repo = {"full_name": release.REPOSITORY}
    return {"merge_commit_sha": commit, "merged_at": "2026-11-23T03:24:38Z", "head": {"ref": branch, "repo": repo}, "base": {"ref": "main", "repo": repo}}


def test_incomplete_github_listings_cannot_select_a_tracker_or_post_a_duplicate(tmp_path, monkeypatch, release_handoff):
    def incomplete(tool, args, *, cwd):
        assert args[:3] == ["api", "--paginate", "--slurp"]
        return subprocess.CompletedProcess(args, 0, b"[[{}]]")

    monkeypatch.setattr(release_handoff, "run_command_bytes", incomplete)
    with pytest.raises(ValueError, match="issue listing"):
        release_handoff._tracker(tmp_path, TAG)
    with pytest.raises(ValueError, match="comment listing"):
        release_handoff._post_summary(tmp_path, "8", "signed evidence")
    with pytest.raises(ValueError, match="pull request listing"):
        release_handoff._require_merged_release(tmp_path, TAG, COMMIT)


@pytest.mark.parametrize("merged_at", [True, "yesterday", "2026-11-23"])
def test_release_pr_requires_a_merge_timestamp(tmp_path, monkeypatch, release_handoff, merged_at):
    pr = {**release_pr(COMMIT), "merged_at": merged_at}
    result = subprocess.CompletedProcess([], 0, json.dumps([[pr]]).encode())
    monkeypatch.setattr(release_handoff, "run_command_bytes", lambda *args, **kwargs: result)
    with pytest.raises(ValueError, match="timestamp|[Ii]soformat"):
        release_handoff._require_merged_release(tmp_path, TAG, COMMIT)


def test_tracker_handoff_posts_only_verified_evidence_and_reuses_comment(checkout, monkeypatch, release_handoff):
    root, git, remote = checkout
    commit = git("rev-parse", "HEAD")
    url = f"https://github.com/{release.REPOSITORY}/issues/8#issuecomment-1"
    comments = []

    def transport(tool, args, *, cwd, input=None):
        assert tool == "gh" and cwd == root
        if args[-1].endswith("/pulls?per_page=100"):
            return subprocess.CompletedProcess(args, 0, json.dumps([[release_pr(commit)]]).encode())
        if args == ["api", "--paginate", "--slurp", f"repos/{release.REPOSITORY}/issues?state=open&per_page=100"]:
            return subprocess.CompletedProcess(
                args, 0, json.dumps([[], [{"title": f"release: validate and publish research-repo-tools {TAG}", "number": 8}]]).encode()
            )
        if args == ["api", "--paginate", "--slurp", f"repos/{release.REPOSITORY}/issues/8/comments?per_page=100"]:
            return subprocess.CompletedProcess(args, 0, json.dumps([[], comments]).encode())
        assert args == ["issue", "comment", "8", "--repo", release.REPOSITORY, "--body-file", "-"]
        assert isinstance(input, bytes)
        comments.append({"body": input.decode("utf-8"), "html_url": url})
        return subprocess.CompletedProcess(args, 0, url.encode())

    monkeypatch.setattr(release_handoff, "run_command_bytes", transport)
    git("commit", "--allow-empty", "-m", "Later main commit")
    head = git("rev-parse", "HEAD")
    assert release_handoff.record_evidence(root).endswith(url)
    assert release_handoff.record_evidence(root, "8") == url
    assert git("rev-parse", "HEAD") == head and git("status", "--porcelain") == ""
    (comment,) = comments
    body = comment["body"]
    saved = root.parent / "release-handoffs" / "research-repo-tools" / TAG / "evidence-123-1.md"
    assert saved.read_bytes() == (body + "\n").encode()
    assert commit in body and "run 123, attempt 1" in body
    for artifact in remote["artifacts"]:
        assert artifact["digest"] in body and str(artifact["id"]) in body
    for name, payload in remote["contents"].items():
        assert f"{hashlib.sha256(payload).hexdigest()}  {name}" in body
    remote["tag_commit"] = "f" * 40
    with pytest.raises(ValueError, match="remote release tag"):
        release_handoff.record_evidence(root, "8")
    assert comments == [comment]


@pytest.mark.parametrize("existing", [False, True], ids=["post", "listing"])
@pytest.mark.parametrize("receipt", ["", f"https://github.com/{release.REPOSITORY}/issues/9#issuecomment-1", "unexpected stdout"])
def test_handoff_requires_a_comment_receipt_for_the_requested_issue(tmp_path, monkeypatch, release_handoff, existing, receipt):
    calls = []

    def transport(tool, args, *, cwd, input=None):
        calls.append(args[0])
        if args[0] == "api":
            entries = [{"body": "evidence", "html_url": receipt}] if existing else []
            return subprocess.CompletedProcess(args, 0, json.dumps([entries]).encode())
        assert args[:3] == ["issue", "comment", "8"] and input == b"evidence"
        return subprocess.CompletedProcess(args, 0, receipt.encode())

    monkeypatch.setattr(release_handoff, "run_command_bytes", transport)
    with pytest.raises(ValueError, match="comment"):
        release_handoff._post_summary(tmp_path, "8", "evidence")
    assert calls == (["api"] if existing else ["api", "issue"])


@pytest.mark.parametrize("tracking", ["none", "ambiguous", "disabled"])
def test_default_recipe_saves_evidence_without_a_tracker(checkout, release_handoff, monkeypatch, capsys, tracking):
    root, git, _remote = checkout
    title = f"release: validate and publish research-repo-tools {TAG}"
    issues = [{"title": title, "number": 7, "pull_request": {}}, {"title": f"{title}0", "number": 8}]
    if tracking == "ambiguous":
        issues += [{"title": title, "number": 9}, {"title": title, "number": 10}]

    def list_only(tool, args, *, cwd):
        assert tool == "gh" and args == ["api", "--paginate", "--slurp", f"repos/{release.REPOSITORY}/issues?state=open&per_page=100"]
        if tracking == "disabled":
            raise subprocess.CalledProcessError(1, args, stderr=b"Issues disabled")
        return subprocess.CompletedProcess(args, 0, json.dumps([issues]).encode())

    monkeypatch.setattr(release_handoff, "run_command_bytes", list_only)
    monkeypatch.delenv("RELEASE_ISSUE", raising=False)
    monkeypatch.delenv("RRT_RELEASE_CHECKOUT", raising=False)
    monkeypatch.setattr(release_handoff.sys, "argv", ["release_handoff.py", "evidence"])
    assert release_handoff.main() == 0
    saved = root.parent / "release-handoffs" / "research-repo-tools" / TAG / "evidence-123-1.md"
    assert git("rev-parse", "HEAD") in saved.read_text(encoding="utf-8")
    console = capsys.readouterr()
    assert str(saved) in console.out and "Signature: passed" in console.out
    assert ("Optional issue handoff incomplete" in console.err) == (tracking != "none")
    assert git("status", "--porcelain") == ""


def test_before_tag_backup_requires_both_original_signed_zips(checkout, release_handoff, monkeypatch):
    from research_repo_tools.release_backup import accept_distribution_evidence, evidence_directory

    root, git, remote = checkout
    commit = git("rev-parse", "HEAD")
    directory = evidence_directory(root, release.REPOSITORY, TAG, commit)
    original = release.api

    def before_tag(endpoint, **kwargs):
        if endpoint == f"git/ref/tags/{TAG}":
            raise subprocess.CalledProcessError(1, ["gh", "api"], stderr="gh: Not Found (HTTP 404)")
        return original(endpoint, **kwargs)

    monkeypatch.setattr(release, "api", before_tag)
    with pytest.raises(ValueError, match="missing accepted"):
        accept_distribution_evidence(root, require_saved=True)
    signed = remote["zip"][31]
    remote["zip"][31] = b"interrupted distribution transport"
    with pytest.raises(ValueError, match="ZIP size or SHA-256"):
        release_handoff._inspect_release(root)
    assert not directory.exists()
    remote["zip"][31] = signed
    # Simulate interruption at the single publication boundary after both
    # transfers, signatures and checkout checks succeeded.
    with monkeypatch.context() as interrupt:
        interrupt.setattr(Path, "rename", lambda *_: (_ for _ in ()).throw(InterruptedError("interrupted backup")))
        with pytest.raises(InterruptedError, match="interrupted backup"):
            release_handoff._inspect_release(root)
    assert not directory.exists()
    rename = Path.rename

    def interrupt_after_rename(source, destination):
        rename(source, destination)
        raise KeyboardInterrupt("interrupted after acceptance")

    with monkeypatch.context() as interrupt:
        interrupt.setattr(Path, "rename", interrupt_after_rename)
        with pytest.raises(KeyboardInterrupt, match="interrupted after acceptance"):
            release_handoff._inspect_release(root)
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    assert {name for name in before if name.endswith(".zip")} == {"31.zip", "32.zip"}
    assert all(before[f"{identifier}.zip"] == data for identifier, data in remote["zip"].items())
    acceptance = json.loads(before["acceptance.json"])
    assert acceptance["selection_sha256"] == hashlib.sha256(before["selection.json"]).hexdigest()
    remote["calls"].clear()
    assert release_handoff._inspect_release(root)["commit"] == commit
    assert accept_distribution_evidence(root, require_saved=True) == (directory, before["selection.json"])
    assert not any(isinstance(call, tuple) and str(call[-1]).endswith("/zip") for call in remote["calls"])
    assert any(isinstance(call, tuple) and call[:2] == ("attestation", "verify") for call in remote["calls"])
    (directory / "31.zip").unlink()
    with pytest.raises(ValueError, match="ZIP is missing"):
        accept_distribution_evidence(root, require_saved=True)
    assert not (directory / "31.zip").exists()
    assert (directory / "32.zip").read_bytes() == before["32.zip"]


def test_tag_requires_accepted_zips_then_creates_annotation_at_verified_head(checkout, monkeypatch):
    from research_repo_tools import changelog, config
    from research_repo_tools.release_backup import accept_distribution_evidence

    root, git, _ = checkout
    (root / "CHANGELOG.md").write_bytes(f"# Changelog\n\n## [{TAG[1:]}] - 2026-11-28\n\n- Release candidate.\n".encode())
    git("add", "CHANGELOG.md")
    git("commit", "-m", "Prepare release")
    configure_fixture_git(root)
    commit = git("rev-parse", "HEAD")
    mock_remote(monkeypatch, commit=commit)
    settings = config.parse(
        {
            "release": {"date-policy": "declared"},
            "publishing": {
                "registry": "pypi",
                "package": "research-repo-tools",
                "repository": release.REPOSITORY,
                "required-checks": [{"name": "package", "app-id": 7}],
            },
        },
        root=root,
    )
    with pytest.raises(ValueError, match="missing accepted pre-tag"):
        changelog.tag(settings, TAG, commit=commit)
    assert git("tag", "--list") == ""
    accept_distribution_evidence(root)
    changelog.tag(settings, TAG, commit=commit)
    assert git("cat-file", "-t", TAG) == "tag"
    assert git("rev-parse", f"{TAG}^{{commit}}") == commit


def test_reviewed_tag_outside_checkout_history_cannot_supply_evidence(checkout, monkeypatch, release_handoff):
    root, git, _remote = checkout
    git("switch", "--orphan", "unrelated")
    (root / "pyproject.toml").write_bytes(b'[project]\nname = "research-repo-tools"\nversion = "0.2.3"\n')
    (root / ".gitignore").write_bytes(b"/dist/\n")
    git("add", "pyproject.toml", ".gitignore")
    git("commit", "-m", "Unrelated release checkout")
    monkeypatch.setattr(release_handoff, "_require_merged_release", lambda root, tag, commit: None)
    with pytest.raises(ValueError, match="ancestor of the clean checkout"):
        release_handoff.record_evidence(root)


def preparation_run(**changes):
    return {
        "id": 42,
        "path": ".github/workflows/prepare-release.yml",
        "head_branch": TAG,
        "head_sha": COMMIT,
        "event": "push",
        "status": "completed",
        "conclusion": "success",
    } | changes


def test_draft_waits_for_the_same_preparation_run(monkeypatch, capsys, release_handoff):
    pages = iter([[], [preparation_run(status="queued", conclusion=None)], [preparation_run()]])
    sleeps = []

    def list_runs(endpoint, *, deadline):
        assert endpoint == f"actions/workflows/prepare-release.yml/runs?event=push&branch={TAG}&head_sha={COMMIT}&per_page=2"
        runs = next(pages)
        return {"total_count": len(runs), "workflow_runs": runs}

    monkeypatch.setattr(release_handoff, "api", list_runs)
    monkeypatch.setattr(release_handoff, "sleep", sleeps.append)
    release_handoff._wait_for_preparation(TAG, COMMIT)
    result = capsys.readouterr()
    assert not result.out and "Waiting for draft preparation" in result.err and "Draft preparation passed" in result.err
    assert "/actions/runs/42" in result.err and len(sleeps) == 2


def test_visible_preparation_has_an_overall_deadline(monkeypatch, release_handoff):
    budget = release_handoff._PREPARATION_WAIT_SECONDS
    now = 0
    reads = []

    def list_runs(endpoint, *, deadline):
        nonlocal now
        reads.append(deadline)
        now = budget - 2
        return {"total_count": 1, "workflow_runs": [preparation_run(status="in_progress", conclusion=None)]}

    def sleep(seconds):
        nonlocal now
        assert seconds == 2
        now += seconds

    monkeypatch.setattr(release_handoff, "monotonic", lambda: now)
    monkeypatch.setattr(release_handoff, "sleep", sleep)
    monkeypatch.setattr(release_handoff, "api", list_runs)
    with pytest.raises(ValueError, match=f"still in_progress: https://github.com/.*/actions/runs/42; inspect the run and retry just release-draft {TAG}"):
        release_handoff._wait_for_preparation(TAG, COMMIT)
    assert reads == [budget]


def test_preparation_transport_expiry_keeps_run_identity(monkeypatch, release_handoff):
    now = 0

    def list_runs(endpoint, *, deadline):
        nonlocal now
        if now:
            now = deadline
            raise ValueError("deadline expired while verifying the workflow attempt")
        return {"total_count": 1, "workflow_runs": [preparation_run(status="queued", conclusion=None)]}

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(release_handoff, "api", list_runs)
    monkeypatch.setattr(release_handoff, "monotonic", lambda: now)
    monkeypatch.setattr(release_handoff, "sleep", sleep)
    with pytest.raises(ValueError, match=f"still queued: https://github.com/.*/actions/runs/42; inspect the run and retry just release-draft {TAG}"):
        release_handoff._wait_for_preparation(TAG, COMMIT)


def test_preparation_preserves_transport_error_before_deadline(monkeypatch, release_handoff):
    def unavailable(endpoint, *, deadline):
        raise ValueError("GitHub denied access to the preparation run")

    monkeypatch.setattr(release_handoff, "monotonic", lambda: 0)
    monkeypatch.setattr(release_handoff, "api", unavailable)
    with pytest.raises(ValueError, match="denied access to the preparation run"):
        release_handoff._wait_for_preparation(TAG, COMMIT)


@pytest.mark.parametrize("delay", [0, 1])
def test_preparation_response_must_arrive_within_budget(monkeypatch, release_handoff, delay):
    now = 0

    def list_runs(endpoint, *, deadline):
        nonlocal now
        now = deadline + delay
        return {"total_count": 1, "workflow_runs": [preparation_run()]}

    monkeypatch.setattr(release_handoff, "monotonic", lambda: now)
    monkeypatch.setattr(release_handoff, "api", list_runs)
    if delay:
        with pytest.raises(ValueError, match="retry just release-draft"):
            release_handoff._wait_for_preparation(TAG, COMMIT)
    else:
        release_handoff._wait_for_preparation(TAG, COMMIT)


@pytest.mark.parametrize("reply", [{}, {"total_count": True, "workflow_runs": [preparation_run()]}, {"total_count": 1, "workflow_runs": [{}]}])
def test_malformed_preparation_listing_reports_a_cli_error(tmp_path, monkeypatch, capsys, release_handoff, reply):
    monkeypatch.setenv("RRT_RELEASE_CHECKOUT", str(tmp_path))
    monkeypatch.setattr(release_handoff.sys, "argv", ["release_handoff.py", "draft", TAG])
    monkeypatch.setattr(release_handoff.release_assets, "_remote_commit", lambda *args: COMMIT)
    monkeypatch.setattr(release_handoff, "_require_merged_release", lambda *args: None)
    monkeypatch.setattr(release_handoff, "api", lambda _, **kwargs: reply)
    monkeypatch.setattr(release_handoff.release_assets, "preflight_release_target", lambda *a, **kw: pytest.fail("unexpected draft capture"))
    assert release_handoff.main() == 1
    assert "malformed draft preparation run" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("pages", "error"),
    [
        ([[]], "has not listed preparation"),
        ([[preparation_run(conclusion="failure")]], "ended with failure"),
        ([[preparation_run(), preparation_run(id=43)]], "expected one tag-push"),
        ([[preparation_run(head_sha="f" * 40)]], "differs from the expected"),
        ([[preparation_run(status="in_progress", conclusion=None)], [preparation_run(id=43)]], "identity is invalid or changed"),
    ],
)
def test_incomplete_preparation_cannot_capture_a_target(tmp_path, monkeypatch, release_handoff, pages, error):
    root = tmp_path / "checkout"
    root.mkdir()
    now = 0
    replies = iter(pages)

    def list_runs(endpoint, *, deadline):
        nonlocal now
        now = 121
        runs = next(replies)
        return {"total_count": len(runs), "workflow_runs": runs}

    monkeypatch.setattr(release_handoff, "api", list_runs)
    monkeypatch.setattr(release_handoff.release_assets, "_remote_commit", lambda *args: COMMIT)
    monkeypatch.setattr(release_handoff, "_require_merged_release", lambda *args: None)
    monkeypatch.setattr(release_handoff, "monotonic", lambda: now)
    monkeypatch.setattr(release_handoff, "sleep", lambda _: None)
    monkeypatch.setattr(release_handoff.release_assets, "preflight_release_target", lambda *a, **kw: pytest.fail("draft inspected before preparation passed"))
    with pytest.raises(ValueError, match=error):
        release_handoff.capture_draft(root, TAG)
    assert not (root.parent / "release-handoffs").exists()


def test_maintainer_draft_revalidates_without_replacing_original(tmp_path, monkeypatch, capsys, release_handoff):
    root = tmp_path / "release café"
    root.mkdir()
    old_commit = "b" * 40
    foreign_pr = release_pr(COMMIT)
    foreign_pr["head"]["repo"] = {"full_name": "fork/research-repo-tools"}
    other_base = release_pr(COMMIT)
    other_base["base"]["ref"] = "staging"
    prs = [release_pr(old_commit), foreign_pr, other_base, release_pr(COMMIT)]

    def transport(tool, args, *, cwd):
        assert tool == "gh" and cwd == root
        assert args == ["api", "--paginate", "--slurp", f"repos/{release.REPOSITORY}/commits/{COMMIT}/pulls?per_page=100"]
        return subprocess.CompletedProcess(args, 0, json.dumps([prs[:1], prs[1:]]).encode())

    release_id = 91

    def preflight(directory, repo, tag, commit, *, expected_title):
        assert (directory, repo, tag, commit, expected_title) == (root, release.REPOSITORY, TAG, COMMIT, TAG)
        return release_handoff.release_assets.ReleaseTarget(repo, tag, release_id, commit, expected_title)

    monkeypatch.setattr(release_handoff, "run_command_bytes", transport)
    monkeypatch.setattr(release_handoff.release_assets, "_remote_commit", lambda root, repo, tag: COMMIT)
    monkeypatch.setattr(release_handoff, "api", lambda endpoint, **kwargs: {"total_count": 1, "workflow_runs": [preparation_run()]})
    monkeypatch.setattr(release_handoff, "sleep", lambda _: pytest.fail("completed preparation should return immediately"))
    monkeypatch.setattr(release_handoff.release_assets, "preflight_release_target", preflight)
    monkeypatch.setenv("RRT_RELEASE_CHECKOUT", str(root))
    monkeypatch.setattr(release_handoff.sys, "argv", ["release_handoff.py", "draft", TAG])
    handoff = tmp_path / "release-handoffs" / "research-repo-tools" / TAG
    handoff.mkdir(parents=True)
    legacy = handoff / "target.json"
    old_target = release_handoff.release_assets.ReleaseTarget(release.REPOSITORY, TAG, 90, old_commit, TAG)
    old_payload = release_handoff.release_assets.serialize_release_target(old_target)
    legacy.write_bytes(old_payload)
    assert release_handoff._target_path(root, TAG, old_commit) == legacy
    assert release_handoff.main() == 0
    path = handoff / COMMIT / "target.json"
    assert capsys.readouterr().out == f"{path.as_posix()}\n"
    monkeypatch.setattr(release_handoff.sys, "argv", ["release_handoff.py", "target-path", TAG])
    assert release_handoff.main() == 0
    assert capsys.readouterr().out == f"{path.as_posix()}\n"
    original = path.read_bytes()
    assert json.loads(original)["release_id"] == release_id
    assert release_handoff.capture_draft(root, TAG) == path
    release_id += 1
    with pytest.raises(ValueError, match="retained target differs"):
        release_handoff.capture_draft(root, TAG)
    prs.clear()
    with pytest.raises(ValueError, match="expected one merged"):
        release_handoff.capture_draft(root, TAG)
    assert path.read_bytes() == original
    assert legacy.read_bytes() == old_payload


@pytest.fixture
def published(remote, tmp_path):
    return promoted_release(remote, tmp_path)


def promoted_release(remote, tmp_path, commit=COMMIT):
    bundle = prepare(tmp_path, remote, commit)
    release.stage(TAG, tmp_path / "dist", bundle, tmp_path / "promotion.json")
    uploaded = remote["uploaded"]
    assert set(uploaded) == {*NAMES, release.BUNDLE}
    assert {name: uploaded[name] for name in NAMES} == remote["contents"]
    envelope = json.loads(uploaded[release.BUNDLE])
    assert envelope["evidence"]["manifest"].encode() == remote["manifest"]
    assert envelope["evidence"]["validation_bundle"] == "original signed main bundle"
    assets = [
        {"id": index, "name": name, "digest": f"sha256:{hashlib.sha256(payload).hexdigest()}", "size": len(payload), "state": "uploaded"}
        for index, (name, payload) in enumerate(uploaded.items(), 1)
    ]
    remote["release"] = {"id": 17, "tag_name": TAG, "draft": False, "prerelease": False, "immutable": True, "assets": assets}
    remote["downloads"] = {asset["id"]: uploaded[asset["name"]] for asset in assets}
    return {"action": "published", "repository": {"full_name": release.REPOSITORY}, "release": remote["release"]}


def test_maintainer_handoff_retries_listing_and_reports_uncertain_publication(release_handoff, tmp_path, monkeypatch, capsys):
    attempts = []

    def listing(*args, **kwargs):
        attempts.append(args)
        if len(attempts) == 1:
            raise subprocess.CalledProcessError(1, args, stderr=b"net/http: TLS handshake timeout")
        return subprocess.CompletedProcess(args, 0, stdout=b'[[{"number":17}]]')

    monkeypatch.setattr(release_handoff, "run_command_bytes", listing)
    monkeypatch.setattr(release_handoff.release_validation.time, "sleep", lambda _: None)
    assert release_handoff._listing(tmp_path, "pulls", "pull request") == [{"number": 17}]
    assert len(attempts) == 2

    def uncertain(*_args):
        raise release_handoff.release_assets.ReleasePublicationUnknownError("publication outcome unknown for release 17")

    monkeypatch.setattr(release_handoff, "_workflow", uncertain)
    monkeypatch.setattr(release_handoff.sys, "argv", ["release_handoff.py", "workflow", "publish", TAG, "--approve"])
    assert release_handoff.main() == 1
    assert "publication outcome unknown for release 17" in capsys.readouterr().err


def test_split_signed_release_workflow_stages_reviews_and_publishes_original_files(checkout, release_handoff, tmp_path, monkeypatch, capsys):
    from research_repo_tools import cli, registry_dispatch, release_assets, release_publishing, release_staging
    from research_repo_tools.registry import AbsentVersion, RegistryVersion
    from research_repo_tools.release_backup import accept_distribution_evidence
    from research_repo_tools.release_receipts import TagPushPolicy
    from tests.fixtures.receipts import Provider

    root, git, _ = checkout
    (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [0.2.3] - 2026-11-28\n\n- Release the distribution.\n")
    with (root / "pyproject.toml").open("ab") as stream:
        stream.write(
            f'\n[tool.research-repo-tools.release]\ndate-policy = "declared"\n'
            f'[tool.research-repo-tools.publishing]\nregistry = "pypi"\npackage = "research-repo-tools"\nrepository = "{release.REPOSITORY}"\n'
            'required-checks = [{name = "package", app-id = 7}]\nexpected-title = "tag"\nrequire-immutable = true\n'.encode()
        )
    git("add", "CHANGELOG.md", "pyproject.toml")
    git("commit", "-m", "Prepare release")
    commit = git("rev-parse", "HEAD")
    remote = mock_remote(monkeypatch, commit=commit)
    evidence, original = accept_distribution_evidence(root)
    git("tag", "-a", TAG, "-m", TAG)
    promoted_release(remote, tmp_path, commit)
    current = remote["release"]
    current.update(
        url=f"https://api.github.com/repos/{release.REPOSITORY}/releases/17",
        html_url=f"https://github.com/{release.REPOSITORY}/releases/tag/untagged-17",
        name=TAG,
        draft=True,
        immutable=False,
    )

    def github(directory, args):
        assert directory == root
        if args == ["api", "--method", "PATCH", f"repos/{release.REPOSITORY}/releases/17", "--field", "draft=false"]:
            assert current["draft"]
            current.update(draft=False, immutable=True)
            return json.dumps(current).encode()
        if args[0] == "release":
            assert args[:3] == ["release", "view", TAG]
            return json.dumps({"tagName": TAG, "databaseId": 17}).encode()
        endpoint = args[-1].removeprefix(f"repos/{release.REPOSITORY}/")
        if endpoint == "releases?per_page=100":
            return json.dumps([[current]]).encode()
        if endpoint == "releases/17/assets?per_page=100":
            return json.dumps([current["assets"]]).encode()
        assert args[0] == "api" and "POST" not in args
        return json.dumps(release.api(endpoint)).encode()

    def download(directory, repository, identifier, limit):
        assert directory == root and repository == release.REPOSITORY
        assert len(remote["downloads"][identifier]) <= limit
        return remote["downloads"][identifier]

    protected = True

    def checks(directory, repository, endpoint, *, paginate=False):
        assert directory == root and repository == release.REPOSITORY
        if endpoint == "immutable-releases":
            return {"enabled": True, "enforced_by_owner": False}
        if endpoint == "":
            return {"default_branch": "main", "full_name": repository}
        if endpoint == "branches/main":
            return {"name": "main", "protected": protected}
        if endpoint == f"compare/{commit}...main":
            return {"status": "identical"}
        assert paginate and endpoint == f"commits/{commit}/check-runs?filter=latest&per_page=100"
        return [
            {
                "total_count": 1,
                "check_runs": [{"id": 10, "app": {"id": 7}, "name": "package", "head_sha": commit, "status": "completed", "conclusion": "success"}],
            }
        ]

    monkeypatch.setattr(release_assets, "_gh", github)
    monkeypatch.setattr(release_assets, "_download", download)
    monkeypatch.setattr(release_staging, "_download", download)
    monkeypatch.setattr(release_publishing, "_api", checks)
    monkeypatch.setattr(release_handoff, "_listing", lambda directory, endpoint, label: [release_pr(commit)])
    monkeypatch.setattr(release_handoff, "api", lambda endpoint, **kwargs: {"total_count": 1, "workflow_runs": [preparation_run(head_sha=commit)]})
    monkeypatch.setenv("RRT_RELEASE_CHECKOUT", str(root))
    for action in ("stage", "review", "publish"):
        if action == "publish":
            monkeypatch.setattr(release_handoff.sys, "argv", ["release_handoff.py", "workflow", action, "", "--approve"])
            assert release_handoff.main() == 1
            assert "requested tag differs from the retained release evidence" in capsys.readouterr().err
            assert current["draft"]
        monkeypatch.setattr(release_handoff.sys, "argv", ["release_handoff.py", "workflow", action, TAG, *(["--approve"] if action != "review" else [])])
        assert release_handoff.main() == 0, capsys.readouterr()
        assert current["draft"] is (action != "publish")
    state = evidence.parent
    assert {p.name: p.read_bytes() for p in (state / "reviewed").iterdir()} == remote["uploaded"]
    transfer = (state / "transfer.json").read_bytes()
    digest = hashlib.sha256(transfer).hexdigest()
    assert (state / "reviewed.sha256").read_bytes() == (digest + "\n").encode()
    target = release_assets._read_target(state / "draft" / "target.json")
    immutable = release_staging.verify_published_inventory(root, target, transfer, transfer_sha256=digest)
    settings = release_handoff.config.load(root=root)
    selection = json.loads(original)
    policy = registry_dispatch._policy(settings, target.commit).validation
    event = Provider(TagPushPolicy(policy.repository, policy.workflow, policy.workflow_name, policy.required_steps), target)
    event.retain_published()
    remote["zip"][201] = event.zip
    monkeypatch.setattr(registry_dispatch, "api", lambda endpoint, *, repository: event.read(endpoint))
    monkeypatch.setattr(
        registry_dispatch,
        "lookup_version",
        lambda registry, package, version: RegistryVersion(package=package, version=version, status=AbsentVersion(registry)),
    )
    dispatch = tmp_path / "dispatch.json"
    proof = {"run": 101, "attempt": 1, "artifact": 201, "digest": event.artifact["digest"], "transfer": digest, "native": selection}
    dispatch.write_bytes(json.dumps({"inputs": {"tag": TAG, "transfer": transfer.decode(), "proof": json.dumps(proof)}}).encode())
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(dispatch))
    monkeypatch.setenv("GITHUB_REF", f"refs/tags/{TAG}")
    monkeypatch.setenv("GITHUB_SHA", commit)
    output = tmp_path / "approved-distributions"
    actions_output = tmp_path / "actions-output"
    actions_output.write_bytes(b"")
    arguments = ["--root", str(root), "release", "workflow", "check-dispatch", "--output", str(output), "--github-output", str(actions_output)]
    protected = False
    assert cli.main(arguments) == 1
    assert "protected default branch" in capsys.readouterr().err
    assert not output.exists()
    assert actions_output.read_bytes() == b""
    protected = True
    assert cli.main([*arguments, "--print-upload-deadline"]) == 1
    assert "an upload deadline requires verified Python distribution evidence with a freshness policy" in capsys.readouterr().err
    assert not output.exists()
    assert actions_output.read_bytes() == b""
    assert cli.main(arguments) == 0, capsys.readouterr()
    assert {p.name: p.read_bytes() for p in output.iterdir()} == remote["contents"]
    assert actions_output.read_bytes() == b"published_run_id=101\npublished_run_attempt=1\npublished_release_id=17\npypi_project=research-repo-tools\n"
    for change in ({"signer": {**selection["signer"], "ref": "refs/heads/other"}}, {"run": {**selection["run"], "run_attempt": True}}, {"schema": "other"}):
        with pytest.raises(ValueError, match="original signed Python distribution selection changed"):
            registry_dispatch._native_files(settings, target, immutable, {**selection, **change}, None)
    # Keep the exact signed promotion bytes but change the receipt's asset ID in the release.
    next(asset for asset in current["assets"] if asset["name"] == release.BUNDLE)["id"] = 88
    remote["downloads"][88] = remote["uploaded"][release.BUNDLE]
    with pytest.raises(ValueError, match="signed promotion inventory differs"):
        registry_dispatch._native_files(settings, target, immutable, selection, None)


@pytest.mark.parametrize("damage", [None, "distribution", "receipt"])
def test_maintainer_publish_binds_draft_to_signed_bytes_and_saved_receipt(remote, tmp_path, published, release_handoff, monkeypatch, capsys, damage):
    from research_repo_tools import release_assets, release_publishing

    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setenv("RRT_RELEASE_CHECKOUT", str(root))
    monkeypatch.setattr(release_handoff.sys, "argv", ["release_handoff.py", "publish", TAG, "--approve"])
    monkeypatch.setattr(release_assets, "_remote_commit", lambda *args: COMMIT)
    target = release_assets.ReleaseTarget(release.REPOSITORY, TAG, 17, COMMIT, expected_title=TAG)
    path = release_handoff._target_path(root, TAG, COMMIT)
    path.parent.mkdir(parents=True)
    path.write_bytes(release_assets.serialize_release_target(target))
    document = json.loads(remote["uploaded"][release.BUNDLE])["evidence"]
    result = {**json.loads(remote["manifest"]), "tag": TAG, "evidence_artifact": document["evidence_artifact"]}
    monkeypatch.setattr(release_handoff, "_inspect_release", lambda _: result)
    monkeypatch.setattr(release_handoff, "_tracker", lambda *args: None)
    release_handoff.record_evidence(root)

    remote["release"].update(draft=True, immutable=False)
    assets = remote["release"]["assets"]
    if damage == "distribution":
        sdist = next(asset for asset in assets if asset["name"].endswith(".tar.gz"))
        # Change gzip's timestamp. GitHub reports the new digest and the same size.
        data = bytearray(remote["downloads"][sdist["id"]])
        data[4] ^= 1
        remote["downloads"][sdist["id"]] = bytes(data)
        sdist["digest"] = f"sha256:{hashlib.sha256(data).hexdigest()}"
    elif damage == "receipt":
        receipt = path.parent.parent / "evidence-123-1.md"
        receipt.write_bytes(receipt.read_bytes().replace(COMMIT.encode(), b"f" * 40))
    publications = []
    monkeypatch.setattr(release_publishing, "publish_reviewed_release", lambda settings, tag, **kwargs: publications.append((tag, kwargs)))
    if damage is None:
        assert release_handoff.main() == 0
        expected = frozenset((a["name"], a["id"], a["size"], a["digest"].removeprefix("sha256:")) for a in assets)
        assert publications == [(TAG, {"reuse_evidence": None, "target": target, "expected_assets": expected})]
    else:
        assert release_handoff.main() == 1
        assert ("subject differs from signed distribution" if damage == "distribution" else "saved release evidence") in capsys.readouterr().err
        assert not publications


@pytest.mark.parametrize("immutable", [False, None, "true"])
def test_pypi_requires_live_immutable_release_before_download(remote, tmp_path, published, immutable):
    """A published event cannot substitute for the current repository immutability guarantee."""
    event = copy.deepcopy(published)
    if immutable is None:
        del remote["release"]["immutable"]
    else:
        remote["release"]["immutable"] = immutable
    remote["calls"].clear()
    output = tmp_path / "published" / "verified-dist"
    with pytest.raises(ValueError, match="immutable GitHub Release"):
        release.verify(event, COMMIT, output)
    assert not output.parent.exists()
    assert not any(isinstance(call, tuple) and "/releases/assets/" in str(call) for call in remote["calls"])


def test_draft_upload_uses_verified_snapshot_after_checkout_inputs_change(remote, tmp_path, monkeypatch):
    """Changing local artifacts at draft creation cannot change the uploaded bytes."""
    bundle = prepare(tmp_path, remote)
    dist = tmp_path / "dist"
    gh = release.gh

    temporary = tmp_path / "build#1"
    temporary.mkdir()
    monkeypatch.setattr(release.tempfile, "tempdir", str(temporary))

    def change_inputs(*args, cwd=None):
        if args[:2] == ("release", "create"):
            for path in (*dist.iterdir(), bundle, tmp_path / release.BUNDLE):
                path.write_bytes(b"concurrent edit")
        if args[:2] == ("release", "upload"):
            assert cwd is not None and cwd.is_relative_to(temporary)
        return gh(*args, cwd=cwd)

    monkeypatch.setattr(release, "gh", change_inputs)
    release.stage(TAG, dist, bundle, tmp_path / "promotion.json")
    assert {name: remote["uploaded"][name] for name in NAMES} == remote["contents"]
    assert json.loads(remote["uploaded"][release.BUNDLE])["promotion_bundle"] == "signed promotion bundle"


def test_draft_creation_rejects_a_different_selected_repository(remote, tmp_path, monkeypatch):
    bundle = prepare(tmp_path, remote)
    gh = release.gh
    monkeypatch.setattr(release, "gh", lambda *args: "https://github.com/other/project" if args[:2] == ("repo", "view") else gh(*args))
    with pytest.raises(ValueError, match="selected GitHub repository"):
        release.stage(TAG, tmp_path / "dist", bundle, tmp_path / "promotion.json")
    assert not any(isinstance(call, tuple) and call[0] == "release" for call in remote["calls"])
    assert not (tmp_path / release.BUNDLE).exists()


def test_evidence_comparison_preserves_json_types_and_ignores_object_key_order():
    """Compare nested signed data without conflating numeric spellings or array order."""
    assert release._same_json({"runs": [1, True], "jobs": []}, {"jobs": [], "runs": [1, True]})
    for observed, expected in ((True, 1), (1, 1.0), (-0.0, 0.0), ([1, 2], [2, 1])):
        assert not release._same_json({"runs": [observed]}, {"runs": [expected]})


def test_modified_promotion_predicate_requires_a_new_signature(remote, tmp_path):
    """A valid local edit after signing must fail before GitHub receives a write."""
    bundle = prepare(tmp_path, remote)
    evidence = tmp_path / "promotion.json"
    evidence.write_bytes(json.dumps({**json.loads(evidence.read_bytes()), "extra": "unsigned edit"}).encode("utf-8"))
    with pytest.raises(ValueError, match="predicate"):
        release.stage(TAG, tmp_path / "dist", bundle, evidence)
    assert not (tmp_path / release.BUNDLE).exists()
    assert not any(isinstance(call, tuple) and call[0] == "release" for call in remote["calls"])


def test_end_to_end_promotes_exact_original_bytes_and_verifies_both_signatures(remote, tmp_path, published, monkeypatch):
    """A fresh publisher needs only retained assets, even when GitHub reorders them."""
    (tmp_path / "promotion.json").unlink()
    (tmp_path / "promotion.sigstore.json").unlink()
    (tmp_path / release.BUNDLE).unlink()
    shutil.rmtree(tmp_path / "dist")
    api = release.api
    reads = 0

    def reordered(endpoint, **kwargs):
        nonlocal reads
        data = api(endpoint, **kwargs)
        if endpoint == "releases/17":
            reads += 1
            if reads == 2:
                data["assets"].reverse()
        return data

    monkeypatch.setattr(release, "api", reordered)
    output = tmp_path / "published" / "verified-dist"
    release.verify(published, COMMIT, output)
    assert reads == 2
    assert {path.name: path.read_bytes() for path in output.iterdir()} == remote["contents"]
    assert any(isinstance(call, tuple) and "/actions/artifacts/31/zip" in call[2] for call in remote["calls"] if len(call) > 2)


@pytest.mark.parametrize("failure", ["digest", "signature", "publication"])
def test_failed_verification_keeps_output_and_proof_absent(remote, tmp_path, published, monkeypatch, failure):
    output = tmp_path / "published" / "verified-dist"
    output.parent.mkdir()
    proof = output.parent / release.BUNDLE
    if failure == "digest":
        original = remote["downloads"][1]
        remote["downloads"][1] = bytes([original[0] ^ 1]) + original[1:]
    elif failure == "signature":
        remote["signature_defect"] = "predicate"
    else:
        replace = os.replace

        def fail_proof(source, target):
            if Path(target) == proof:
                raise OSError("injected proof publication failure")
            return replace(source, target)

        monkeypatch.setattr(os, "replace", fail_proof)
    with pytest.raises((ValueError, OSError)) as caught:
        release.verify(published, COMMIT, output)
    assert ("digest" if failure == "digest" else "predicate" if failure == "signature" else "injected proof publication") in str(caught.value)
    assert list(output.parent.iterdir()) == []


def test_verification_refuses_existing_proof_without_leaving_distributions(tmp_path, published):
    output = tmp_path / "published" / "verified-dist"
    output.parent.mkdir()
    proof = output.parent / release.BUNDLE
    proof.write_bytes(b"prior proof")
    with pytest.raises(FileExistsError):
        release.verify(published, COMMIT, output)
    assert list(output.parent.iterdir()) == [proof]
    assert proof.read_bytes() == b"prior proof"


def test_failed_promotion_publication_keeps_prior_evidence_and_no_distribution(remote, tmp_path, monkeypatch):
    evidence = tmp_path / "promotion.json"
    evidence.write_bytes(b"prior promotion")
    replace = os.replace

    def fail_evidence(source, target):
        if Path(target) == evidence and Path(source).read_bytes() != b"prior promotion":
            raise OSError("injected evidence publication failure")
        return replace(source, target)

    monkeypatch.setattr(os, "replace", fail_evidence)
    with pytest.raises(OSError, match="injected evidence publication"):
        prepare(tmp_path, remote)
    assert evidence.read_bytes() == b"prior promotion"
    assert not (tmp_path / "dist").exists()


@pytest.mark.parametrize("failure", ["existing", "write"])
def test_local_attachment_failure_precedes_remote_release_creation(remote, tmp_path, monkeypatch, failure):
    bundle = prepare(tmp_path, remote)
    attachment = tmp_path / release.BUNDLE
    if failure == "existing":
        attachment.write_bytes(b"prior attachment")
    else:
        operation = "rename" if os.name == "nt" else "link"
        publish = getattr(os, operation)

        def fail_attachment(source, target):
            if Path(target) == attachment:
                raise OSError("injected attachment publication failure")
            return publish(source, target)

        monkeypatch.setattr(os, operation, fail_attachment)
    with pytest.raises(OSError):
        release.stage(TAG, tmp_path / "dist", bundle, tmp_path / "promotion.json")
    assert remote["uploaded"] is None
    assert not any(isinstance(call, tuple) and call[:2] == ("release", "create") for call in remote["calls"])
    assert attachment.read_bytes() == b"prior attachment" if failure == "existing" else not attachment.exists()


@pytest.mark.parametrize("replacement", ["truncated", "same-bytes", "removed"])
def test_failed_draft_upload_preserves_concurrent_attachment_change(remote, tmp_path, monkeypatch, replacement):
    """A failed upload leaves concurrent edits alone and reports its original transport error."""
    bundle = prepare(tmp_path, remote)
    attachment = tmp_path / release.BUNDLE
    gh = release.gh
    failure = subprocess.CalledProcessError(1, ["gh", "release", "upload"])

    def fail(*arguments, cwd=None):
        if arguments[:2] == ("release", "upload"):
            if replacement == "truncated":
                attachment.write_bytes(b"")
            elif replacement == "same-bytes":
                copy = tmp_path / "independent-copy"
                copy.write_bytes(attachment.read_bytes())
                copy.replace(attachment)
            else:
                attachment.unlink()
            raise failure
        return gh(*arguments, cwd=cwd)

    monkeypatch.setattr(release, "gh", fail)
    with pytest.raises(subprocess.CalledProcessError) as caught:
        release.stage(TAG, tmp_path / "dist", bundle, tmp_path / "promotion.json")
    assert caught.value is failure
    if replacement == "same-bytes":
        assert json.loads(attachment.read_bytes())["promotion_bundle"] == "signed promotion bundle"
    elif replacement == "truncated":
        assert attachment.read_bytes() == b""
    else:
        assert not attachment.exists()


@pytest.mark.parametrize("operation", ["create", "upload"])
def test_remote_staging_failure_retains_evidence_until_operator_inspection(remote, tmp_path, monkeypatch, operation):
    """Keep the signed envelope and block a retry before any further GitHub requests."""
    bundle = prepare(tmp_path, remote)
    gh = release.gh
    failure = subprocess.CalledProcessError(1, ["gh", "release", operation], stderr="fixture transport failed")

    def fail(*arguments, cwd=None):
        if arguments[:2] == ("release", operation):
            raise failure
        return gh(*arguments, cwd=cwd)

    monkeypatch.setattr(release, "gh", fail)
    with pytest.raises(subprocess.CalledProcessError) as caught:
        release.stage(TAG, tmp_path / "dist", bundle, tmp_path / "promotion.json")
    assert caught.value is failure
    attachment = tmp_path / release.BUNDLE
    diagnostic = release.format_exception_diagnostics(caught.value)
    assert "fixture transport failed" in diagnostic
    assert str(attachment) in diagnostic and f"GitHub release for {TAG}" in diagnostic and "before retrying" in diagnostic
    retained = attachment.read_bytes()
    assert json.loads(retained) == {
        "schema": release.PROMOTION,
        "evidence": json.loads(remote["signed_predicate"]),
        "promotion_bundle": bundle.read_text(encoding="utf-8"),
    }
    monkeypatch.setattr(release, "gh", gh)
    remote["calls"].clear()
    with pytest.raises(FileExistsError, match="Inspect"):
        release.stage(TAG, tmp_path / "dist", bundle, tmp_path / "promotion.json")
    assert remote["calls"] == []
    assert attachment.read_bytes() == retained
    if operation == "upload":
        remote["listing"] = [{"tag_name": TAG, "draft": True, "prerelease": False, "assets": []}]
    attachment.rename(tmp_path / "inspected-attestation.json")
    release.stage(TAG, tmp_path / "dist", bundle, tmp_path / "promotion.json")
    assert remote["uploaded"][release.BUNDLE] == retained


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("event", "pull_request"),
        ("event", "workflow_dispatch"),
        ("event", "workflow_call"),
        ("head_branch", "feature"),
        ("head_sha", "c" * 40),
        ("workflow_id", 13),
        ("path", ".github/workflows/other.yml"),
        ("run_attempt", 0),
        ("id", True),
        ("pull_requests", [{"id": 1}]),
        ("pull_requests", False),
        ("pull_requests", {}),
    ],
)
def test_wrong_run_identity_never_reaches_artifact_retrieval(remote, tmp_path, field, value):
    remote["runs"][0][field] = value
    diagnostic = {"run_attempt": "run attempt must be a positive integer", "id": "run ID must be a positive integer"}.get(
        field, "exact commit's trusted main-push"
    )
    with pytest.raises(ValueError, match=diagnostic):
        prepare(tmp_path, remote)
    assert not any(isinstance(call, str) and "/artifacts" in call for call in remote["calls"])
    assert not (tmp_path / "dist").exists()


def test_wrong_static_workflow_name_never_reaches_artifact_retrieval(remote, tmp_path, monkeypatch):
    monkeypatch.setitem(WORKFLOW, "name", "Untrusted")
    with pytest.raises(ValueError, match="active workflow identity"):
        prepare(tmp_path, remote)
    assert not any(isinstance(call, str) and "/artifacts" in call for call in remote["calls"])
    assert not (tmp_path / "dist").exists()


@pytest.mark.parametrize("field", ["repository", "head_repository"])
def test_wrong_repository_or_fork_is_not_trusted(remote, tmp_path, field):
    remote["runs"][0][field] = {"id": 100, "full_name": "fork/research-repo-tools"}
    with pytest.raises(ValueError, match="repository"):
        prepare(tmp_path, remote)


@pytest.mark.parametrize(
    ("state", "diagnostic"),
    [
        ("missing", "missing or failed"),
        ("failed", "missing or failed"),
        ("cancelled", "missing or failed"),
        ("ambiguous", "ambiguous"),
        ("pending", "still pending"),
    ],
)
def test_missing_failed_ambiguous_and_bounded_pending_validation(remote, tmp_path, state, diagnostic):
    if state == "missing":
        remote["runs"] = []
    elif state in {"failed", "cancelled"}:
        remote["runs"][0]["conclusion"] = state
    elif state == "ambiguous":
        remote["runs"].append({**run(), "id": 124})
    else:
        remote["runs"][0].update(status="in_progress", conclusion=None)
    with pytest.raises(ValueError, match=diagnostic):
        prepare(tmp_path, remote)
    assert not (tmp_path / "dist").exists()


def test_pending_wait_is_bounded_and_can_observe_exact_success(remote):
    remote["runs"][0].update(status="in_progress", conclusion=None)
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        remote["runs"] = [run()]

    selected = release.select_main_run(release.POLICY, COMMIT, release.api, attempts=2, interval=3, sleep=sleep)
    assert selected["id"] == 123 and waits == [3]


@pytest.mark.parametrize(
    "defect", ["producer-missing", "duplicate", "job-failed", "job-skipped", "step-skipped", "step-missing", "wrong-run", "wrong-attempt", "wrong-commit"]
)
def test_complete_attempt_and_installed_validation_are_required(remote, tmp_path, defect):
    selected = remote["jobs"]
    if defect == "producer-missing":
        selected.pop(0)
    elif defect == "duplicate":
        selected.append(copy.deepcopy(selected[1]))
    elif defect.startswith("job-"):
        selected[1]["conclusion"] = defect[4:]
    elif defect == "step-skipped":
        selected[1]["steps"][-1]["conclusion"] = "skipped"
    elif defect == "step-missing":
        selected[1]["steps"].pop()
    else:
        selected[1][{"wrong-run": "run_id", "wrong-attempt": "run_attempt", "wrong-commit": "head_sha"}[defect]] = 999
    with pytest.raises(ValueError):
        prepare(tmp_path, remote)
    assert not (tmp_path / "dist").exists()


@pytest.mark.parametrize("name", [name for name, _ in release.POLICY.required_steps])
@pytest.mark.parametrize("defect", ["missing", "wrong-attempt", "skipped"])
def test_every_parallel_stage_is_bound_to_the_complete_successful_attempt(name, defect):
    selected = jobs()
    target = next(job for job in selected if job["name"] == name)
    if defect == "missing":
        selected.remove(target)
    elif defect == "wrong-attempt":
        target["run_attempt"] = 2
    else:
        target["conclusion"] = "skipped"
    with pytest.raises(ValueError):
        release.validate_jobs(release.POLICY, run(), selected)


@pytest.mark.parametrize(
    ("defect", "diagnostic"),
    [
        ("missing", "missing or ambiguous distributions-1"),
        ("expired", "expired or mismatched distributions-1"),
        ("duplicate", "missing or ambiguous distributions-1"),
        ("wrong-run", "artifact is associated with another"),
        ("wrong-repo", "artifact is associated with another"),
        ("wrong-commit", "artifact is associated with another"),
        ("missing-digest", "lacks an authoritative SHA-256 digest"),
        ("wrong-digest", "ZIP size or SHA-256 differs"),
        ("wrong-size", "ZIP size or SHA-256 differs"),
        ("wrong-inventory", "artifact must contain exactly"),
        ("symlink", "artifact entries must be regular"),
    ],
)
def test_artifact_identity_integrity_and_inventory_fail_closed(remote, tmp_path, defect, diagnostic):
    original = remote["artifacts"][0]
    if defect == "missing":
        remote["artifacts"].pop(0)
    elif defect == "expired":
        original["expired"] = True
    elif defect == "duplicate":
        remote["artifacts"].append(copy.deepcopy(original))
    elif defect in {"wrong-run", "wrong-repo", "wrong-commit"}:
        original["workflow_run"][{"wrong-run": "id", "wrong-repo": "head_repository_id", "wrong-commit": "head_sha"}[defect]] = (
            "b" * 40 if defect == "wrong-commit" else 999
        )
    elif defect == "missing-digest":
        original.pop("digest")
    elif defect == "wrong-digest":
        # Same valid members and length. Only a digest check can distinguish this ZIP.
        reordered = zipped(dict(reversed(remote["contents"].items())))
        assert len(reordered) == original["size_in_bytes"] and reordered != remote["zip"][31]
        remote["zip"][31] = reordered
    elif defect == "wrong-size":
        original["size_in_bytes"] += 1
    else:
        contents = {"../escape": b"unsafe"} if defect == "wrong-inventory" else remote["contents"]
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            for name, payload in contents.items():
                entry = zipfile.ZipInfo(name)
                if defect == "symlink":
                    entry.create_system = 3
                    entry.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(entry, payload)
        remote["zip"][31] = data.getvalue()
        original.update(digest=f"sha256:{hashlib.sha256(data.getvalue()).hexdigest()}", size_in_bytes=len(data.getvalue()))
    if defect in {"wrong-size", "wrong-inventory", "symlink"}:
        # The provider and signer agree. The transfer or archive check must reject the bytes.
        manifest = json.loads(remote["manifest"])
        manifest["artifact"] = release._artifact(original, run(), "distributions-1")
        remote["manifest"] = release._bytes(manifest)
        proof = zipped({release.MANIFEST: remote["manifest"], release.VALIDATION_BUNDLE: b"original signed main bundle"})
        remote["zip"][32] = proof
        remote["artifacts"][1].update(digest=f"sha256:{hashlib.sha256(proof).hexdigest()}", size_in_bytes=len(proof))
    with pytest.raises(ValueError, match=diagnostic):
        prepare(tmp_path, remote)
    assert remote["uploaded"] is None
    for output in ("dist", "promotion.json", "escape"):
        assert not (tmp_path / output).exists()


@pytest.mark.parametrize("defect", ["signature", "attempt", "event", "predicate"])
def test_origin_and_promotion_signatures_are_both_required(remote, tmp_path, defect):
    if defect == "predicate":
        bundle = prepare(tmp_path, remote)
        remote["signature_defect"] = defect
        with pytest.raises(ValueError, match="predicate"):
            release.stage(TAG, tmp_path / "dist", bundle, tmp_path / "promotion.json")
    else:
        remote["signature_defect"] = defect
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            prepare(tmp_path, remote)
    assert remote["uploaded"] is None


@pytest.mark.parametrize("defect", ["moved-tag", "rerun", "changed-job", "changed-artifact", "changed-bytes", "published", "prerelease", "partial-assets"])
def test_state_is_rechecked_before_any_release_write(remote, tmp_path, defect):
    bundle = prepare(tmp_path, remote)
    if defect == "moved-tag":
        remote["tag_commit"] = "c" * 40
    elif defect == "rerun":
        remote["run"]["run_attempt"] = 2
    elif defect == "changed-job":
        remote["jobs"][0]["id"] = 999
    elif defect == "changed-artifact":
        remote["artifacts"][0]["digest"] = f"sha256:{'0' * 64}"
    elif defect == "changed-bytes":
        (tmp_path / "dist" / NAMES[0]).write_bytes(distributions(version="0.2.2")[NAMES[0]])
    else:
        remote["listing"] = [
            {
                "tag_name": TAG,
                "draft": defect != "published",
                "prerelease": defect == "prerelease",
                "assets": [{"name": NAMES[0]}] if defect == "partial-assets" else [],
            }
        ]
    with pytest.raises(ValueError):
        release.stage(TAG, tmp_path / "dist", bundle, tmp_path / "promotion.json")
    assert remote["uploaded"] is None
    assert not any(isinstance(call, tuple) and call[:2] == ("release", "create") for call in remote["calls"])


@pytest.mark.parametrize("pages", [[], {}, [None], [[{}]], [[{"tag_name": TAG, "draft": True, "prerelease": False, "assets": None}]]])
def test_invalid_release_listing_cannot_authorize_staging(remote, tmp_path, monkeypatch, pages):
    bundle = prepare(tmp_path, remote)
    gh = release.gh

    def read(*arguments):
        if arguments[:3] == ("api", "--paginate", "--slurp"):
            return json.dumps(pages)
        return gh(*arguments)

    monkeypatch.setattr(release, "gh", read)
    with pytest.raises(ValueError):
        release.stage(TAG, tmp_path / "dist", bundle, tmp_path / "promotion.json")
    assert not (tmp_path / release.BUNDLE).exists()
    assert not any(isinstance(call, tuple) and call[:1] == ("release",) for call in remote["calls"])


@pytest.mark.parametrize(("field", "value"), [("state", "new"), ("size", True), ("size", 1), ("digest", None)])
def test_invalid_asset_metadata_leaves_no_retained_output(remote, published, tmp_path, field, value):
    remote["release"]["assets"][0][field] = value
    output = tmp_path / "published" / "verified-dist"
    with pytest.raises(ValueError, match="asset"):
        release.verify(published, COMMIT, output)
    assert not output.parent.exists()


@pytest.mark.parametrize(("version", "package"), [("0.2.2", "research-repo-tools"), ("0.2.3", "other-package")])
def test_both_distribution_metadata_contracts(tmp_path, version, package):
    dist = tmp_path / "dist"
    dist.mkdir()
    for name, payload in distributions(version=version, package=package).items():
        (dist / name).write_bytes(payload)
    with pytest.raises(ValueError, match="name or version"):
        release.verify_distributions(dist, TAG)


def test_standard_library_entry_point_loads_without_installed_package(tmp_path):
    (tmp_path / "sitecustomize.py").write_bytes(b'print("UNTRUSTED-SITE-STARTUP")\n')
    (tmp_path / ".python-version").write_bytes((ROOT / ".python-version").read_bytes())
    (tmp_path / "pyproject.toml").write_bytes(
        b'[project]\nname="must-not-install"\nversion="0.0.0"\ndependencies=["rrt-deliberately-unresolvable-fixture==0.0.0"]\n'
    )
    commands = set()
    for filename, job_name, expected in (
        ("ci.yml", "release-evidence", ["seal"]),
        ("prepare-release.yml", "stage", ["promote", "stage"]),
        ("verify-release.yml", "published-release", ["verify"]),
    ):
        workflow = yaml.load((ROOT / ".github/workflows" / filename).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        steps = workflow["jobs"][job_name]["steps"]
        provision = next(index for index, step in enumerate(steps) if step.get("run") == "uv python install")
        subcommands = []
        for index, step in enumerate(steps):
            arguments = shlex.split(step.get("run", ""))
            if "scripts/release_assets.py" in arguments:
                assert provision < index
                script = arguments.index("scripts/release_assets.py")
                commands.add(tuple(arguments[:script]))
                subcommands.append(arguments[script + 1])
        assert subcommands == expected, (filename, job_name)
    assert len(commands) == 1
    prefix = list(commands.pop())
    assert prefix[:2] == ["uv", "run"]
    uv = shutil.which("uv")
    assert uv is not None
    prefix[0] = uv
    env = {key: value for key, value in os.environ.items() if not key.startswith(("UV_", "PYTHON")) and key not in {"VIRTUAL_ENV", "CONDA_PREFIX"}}
    env.update(UV_NO_CACHE="1", UV_OFFLINE="1", PYTHONPATH=str(tmp_path))
    probe = subprocess.run(
        [
            *prefix,
            "-c",
            "import importlib.util, json, sys; print(json.dumps({"
            "'version': f'{sys.version_info.major}.{sys.version_info.minor}', "
            "'isolated': sys.flags.isolated, 'no_site': sys.flags.no_site, "
            "'package': importlib.util.find_spec('research_repo_tools') is not None}))",
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert json.loads(probe.stdout) == {
        "version": (ROOT / ".python-version").read_text(encoding="utf-8").strip(),
        "isolated": 1,
        "no_site": 1,
        "package": False,
    }
    result = subprocess.run(
        [*prefix, str(ROOT / "scripts/release_assets.py"), "--help"],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert "promote" in result.stdout and "seal" in result.stdout
    assert "UNTRUSTED-SITE-STARTUP" not in result.stdout
    assert not (tmp_path / ".venv").exists()
    assert not (tmp_path / "uv.lock").exists()


def test_main_push_attempts_preserve_evidence_independent_of_coverage_upload():
    ci = yaml.load((ROOT / ".github/workflows/ci.yml").read_bytes(), Loader=yaml.BaseLoader)
    group = ci["concurrency"]["group"]
    assert "github.event_name == 'pull_request'" in group and "github.run_id" in group
    assert ci["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    workflow = ci["jobs"]["codecov"]["uses"]
    assert workflow == "$/.github/workflows/codecov.yml"
    codecov = yaml.load((ROOT / workflow.removeprefix("$/")).read_bytes(), Loader=yaml.BaseLoader)
    (upload,) = (step for step in codecov["jobs"]["upload"]["steps"] if step.get("uses", "").startswith("codecov/codecov-action@"))
    assert upload["continue-on-error"] == "${{ github.event_name == 'push' && github.ref == 'refs/heads/main' }}"
    assert upload["with"]["fail_ci_if_error"] == "true"


def test_workflows_preserve_native_gates_and_promote_without_rebuilding():
    ci = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
    prepare = yaml.load((ROOT / ".github/workflows/prepare-release.yml").read_text(), Loader=yaml.BaseLoader)
    publish = yaml.load((ROOT / ".github/workflows/publish.yml").read_text(), Loader=yaml.BaseLoader)
    assert "pull_request" in ci["on"] and ci["on"]["push"]["branches"] == ["main"]
    required = dict(release.POLICY.required_steps)
    for stage in ("source", "distributions", "setup", "check"):
        native = ci["jobs"][stage]
        native_steps = {step["name"] for step in native["steps"] if "name" in step and "if" not in step}
        check_steps = {step["name"] for step in native["steps"] if " just " in step.get("run", "")}
        for host in native["strategy"]["matrix"]["os"]:
            assert check_steps <= set(required[f"{stage} ({host})"]) <= native_steps
        assert native["if"] == "${{ !cancelled() }}"
        if stage != "check":
            assert native["needs"] == "build"  # No stage waits for another native stage.
            assert native["runs-on"] == "${{ matrix.os }}"
    aggregate = ci["jobs"]["check"]
    assert set(aggregate["needs"]) == {"build", "source", "distributions", "setup"}
    gate = aggregate["steps"][0]
    assert set(gate["env"].values()) == {f"${{{{ needs.{stage}.result }}}}" for stage in aggregate["needs"]}
    assert all(f'test "${variable}" = success' in gate["run"] for variable in gate["env"])
    evidence = ci["jobs"]["release-evidence"]
    assert set(evidence["needs"]) == {"build", "source", "distributions", "setup", "check", "changelog-integration"}
    assert "github.event_name == 'push'" in evidence["if"] and "refs/heads/main" in evidence["if"]
    assert prepare["on"] == {"push": {"tags": ["v*"]}}
    assert set(prepare["jobs"]) == {"preflight", "stage"}
    stage = prepare["jobs"]["stage"]
    assert stage["needs"] == "preflight" and "environment" not in stage and "if" not in stage
    stage_text = json.dumps(stage)
    assert "release_assets.py promote" in stage_text and "release_assets.py stage" in stage_text
    assert "ci.yml" not in stage_text and "just build" not in stage_text and "just ci" not in stage_text
    assert "predicate-path" in stage_text and release.PROMOTION in stage_text
    assert "just audit" in json.dumps(prepare["jobs"]["preflight"])
    draft, recovery = stage["steps"][-2:]
    assert draft["id"] == "draft" and "release_assets.py stage" in draft["run"]
    assert recovery["uses"].startswith("actions/upload-artifact@")
    assert recovery["with"]["path"] == release.BUNDLE and recovery["with"]["name"] == "draft-recovery-${{ github.run_attempt }}"
    assert recovery["if"] == "${{ failure() && steps.draft.outcome == 'failure' && hashFiles('release-attestation.json') != '' }}"
    verifier = yaml.load((ROOT / ".github/workflows/verify-release.yml").read_bytes(), Loader=yaml.BaseLoader)
    assert verifier["on"] == {"release": {"types": ["published"]}} and set(verifier["jobs"]) == {"published-release"}
    assert set(publish["on"]) == {"workflow_dispatch"}
    for job in [*prepare["jobs"].values(), *verifier["jobs"].values(), *publish["jobs"].values()]:
        assert job.get("continue-on-error", "false") == "false"
        for step in job.get("steps", []):
            assert step.get("continue-on-error", "false") == "false"
            if step is not recovery:
                assert "if" not in step
    final = publish["jobs"]["publish"]
    assert final["needs"] == "verify" and final["environment"]["name"] == "pypi"
    assert final["permissions"] == {"actions": "read", "contents": "read", "id-token": "write"}
    attempt_guard, download, recheck, upload = final["steps"]
    assert download["with"]["artifact-ids"] == "${{ needs.verify.outputs.artifact-id }}"
    assert upload["uses"].startswith("pypa/gh-action-pypi-publish@")
    template = yaml.load((ROOT / "src/research_repo_tools/templates/publish-python.yml").read_bytes(), Loader=yaml.BaseLoader)
    template_steps = template["jobs"]["publish"]["steps"]
    assert attempt_guard == template_steps[0]
    assert recheck == template_steps[2]
    verify = publish["jobs"]["verify"]
    for key in ("attempt", "pypi-project", "published-release-id", "published-run-id", "published-run-attempt"):
        assert verify["outputs"][key] == template["jobs"]["verify"]["outputs"][key]
    assert '--github-output "$GITHUB_OUTPUT"' in next(step["run"] for step in verify["steps"] if step.get("id") == "verify")
    assert int(next(step["with"]["retention-days"] for step in verify["steps"] if step.get("id") == "distributions")) > 30


def test_preparation_wait_covers_the_producer_critical_path_and_leaves_promotion_time(release_handoff):
    ci = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    prepare = yaml.load((ROOT / ".github/workflows/prepare-release.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)

    def budget(name):
        job = ci["jobs"][name]
        needs = job.get("needs", [])
        if isinstance(needs, str):
            needs = [needs]
        return int(job["timeout-minutes"]) + max((budget(parent) for parent in needs), default=0)

    defaults = inspect.signature(release.promote).parameters
    delay = (defaults["attempts"].default - 1) * defaults["interval"].default
    assert delay >= budget("release-evidence") * 60
    assert int(prepare["jobs"]["stage"]["timeout-minutes"]) * 60 >= delay + 30 * 60
    assert release_handoff._PREPARATION_WAIT_SECONDS > sum(int(job["timeout-minutes"]) * 60 for job in prepare["jobs"].values())


def test_promotion_accepts_matching_branch_suffixes_across_observations(remote, tmp_path):
    remote["runs"][0]["path"] += "@main"
    remote["run"]["path"] += "@refs/heads/main"
    prepare(tmp_path, remote)
    promotion = json.loads((tmp_path / "promotion.json").read_bytes())
    assert json.loads(promotion["manifest"])["run"]["path"] == WORKFLOW["path"]


@pytest.mark.parametrize("defect", ["run-changed", "tag-moved"])
def test_changes_during_promotion_fail_before_emitting_signable_evidence(remote, tmp_path, monkeypatch, defect):
    read = release.api
    reads = 0

    def changed(endpoint):
        nonlocal reads
        watched = "actions/runs/123" if defect == "run-changed" else f"git/ref/tags/{TAG}"
        if endpoint == watched:
            reads += 1
            if reads == 2:
                if defect == "run-changed":
                    remote["run"]["run_attempt"] = 2
                else:
                    remote["tag_commit"] = "d" * 40
        return read(endpoint)

    monkeypatch.setattr(release, "api", changed)
    with pytest.raises(ValueError, match="changed|moved"):
        prepare(tmp_path, remote)
    assert not (tmp_path / "promotion.json").exists()


@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ([], "event"),
        ({"repository": None}, "event.repository"),
        ({"action": "published", "repository": {"full_name": release.REPOSITORY}, "release": []}, "event.release"),
    ],
)
def test_malformed_event_cli_diagnostics_have_no_side_effects(tmp_path, monkeypatch, capsys, payload, field):
    source = tmp_path / "event.json"
    source.write_bytes(json.dumps(payload).encode())
    monkeypatch.setattr(release.sys, "argv", ["release_assets.py", "verify", "--event", str(source), "--commit", COMMIT])
    monkeypatch.setattr(release, "api", lambda _: pytest.fail("unexpected remote access"))
    assert release.main() == 1
    assert f"{field} must be a JSON object" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("failure", [subprocess.CalledProcessError, subprocess.TimeoutExpired, ExceptionGroup, OSError, ValueError])
def test_cli_retains_transport_diagnostics_but_redacts_signed_urls(monkeypatch, capsys, failure):
    def fail(*args, **kwargs):
        detail = 'Get "https://storage.example/blob?sig=secret&token=private": Forbidden ghp_fixture_token'
        transport = subprocess.CalledProcessError(1, ["gh"], output=b"partial transfer\r\n", stderr=detail.encode())
        if failure is subprocess.CalledProcessError:
            raise transport
        if failure is subprocess.TimeoutExpired:
            raise subprocess.TimeoutExpired(["gh"], 120, output=transport.output, stderr=transport.stderr)
        if failure is ExceptionGroup:
            raise ExceptionGroup("publication and rollback failed", [transport, OSError("backup retained at fixture-backup")])
        raise failure(detail)

    monkeypatch.setattr(release, "promote", fail)
    monkeypatch.setattr(release.sys, "argv", ["release_assets.py", "promote", TAG, "--commit", COMMIT])
    assert release.main() == 1
    detail = capsys.readouterr().err
    assert "Forbidden" in detail and "storage.example/blob?<redacted>" in detail
    assert "secret" not in detail and "private" not in detail
    assert "ghp_fixture_token" not in detail
    if failure in (subprocess.CalledProcessError, subprocess.TimeoutExpired, ExceptionGroup):
        assert "partial transfer" in detail
    if failure is ExceptionGroup:
        assert "backup retained at fixture-backup" in detail


@pytest.mark.parametrize("arguments", [["--help"], ["consume", "--help"], ["seal", "--help"]])
def test_release_help_ignores_unrelated_invalid_run_environment(monkeypatch, capsys, arguments):
    monkeypatch.setenv("GITHUB_RUN_ID", "not-an-integer")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "not-an-integer")
    monkeypatch.setattr(release.sys, "argv", ["release_assets.py", *arguments])
    with pytest.raises(SystemExit) as exit_status:
        release.main()
    assert exit_status.value.code == 0
    captured = capsys.readouterr()
    assert "usage:" in captured.out and captured.err == ""


def test_seal_validates_environment_defaults_and_allows_explicit_overrides(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_RUN_ID", "not-an-integer")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "not-an-integer")
    monkeypatch.setattr(release.sys, "argv", ["release_assets.py", "seal", "--artifact", "31"])
    with pytest.raises(SystemExit) as exit_status:
        release.main()
    assert exit_status.value.code == 2
    assert "--run" in capsys.readouterr().err
    calls = []
    monkeypatch.setattr(release, "seal", lambda *args: calls.append(args))
    monkeypatch.setattr(release.sys, "argv", ["release_assets.py", "seal", "--artifact", "31", "--run", "123", "--attempt", "2"])
    assert release.main() == 0
    assert calls == [(123, 2, 31, Path(release.MANIFEST))]


def test_install_free_runner_requires_exact_options_and_redacts_bad_values(tmp_path):
    secret = "ghp_inert_fixture"
    for args, detail in (
        (["consume", "--artifact", "31", "--dis", "new-dist"], "unrecognized arguments: --dis new-dist"),
        (["consume", "--artifact", secret], "<redacted-token>"),
    ):
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(ROOT / "scripts/release_assets.py"), *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert result.returncode == 2 and result.stdout == ""
        assert detail in result.stderr and secret not in result.stderr
        assert list(tmp_path.iterdir()) == []


def test_seal_records_original_producer_and_every_required_validator(remote, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_SHA", COMMIT)
    (tmp_path / "pyproject.toml").write_bytes(b'[project]\nversion = "0.2.3"\n')
    output = tmp_path / "validation.json"
    release.seal(123, 1, 31, output)
    manifest = json.loads(output.read_bytes())
    assert manifest["run"]["head_sha"] == COMMIT and manifest["run"]["run_attempt"] == 1
    assert manifest["artifact"]["id"] == 31
    assert manifest["jobs"] == {job["name"]: job["id"] for job in jobs()}
    assert manifest["files"] == {name: hashlib.sha256(payload).hexdigest() for name, payload in remote["contents"].items()}


@pytest.mark.parametrize("repository", [release.REPOSITORY, "fork-owner/research-repo-tools"])
def test_validator_retrieves_same_immutable_artifact_without_release_side_effects(remote, tmp_path, monkeypatch, repository):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_REPOSITORY", repository)
    remote["run"]["repository"]["full_name"] = repository
    (tmp_path / "pyproject.toml").write_bytes(b'[project]\nversion = "0.2.3"\n')
    release.consume(31, tmp_path / "dist")
    assert {path.name: path.read_bytes() for path in (tmp_path / "dist").iterdir()} == remote["contents"]
    assert not any(isinstance(call, tuple) and call[0] == "release" for call in remote["calls"])
    assert ("api-repository", repository) in remote["calls"]
    assert ("gh", "api", f"repos/{repository}/actions/artifacts/31/zip") in remote["calls"]
