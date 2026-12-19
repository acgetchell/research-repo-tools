"""Retain research-repo-tools release evidence and the reviewed draft identity."""

import argparse
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import Any

from research_repo_tools import cli, config, release_assets, release_validation
from research_repo_tools._console import console_text, write_stdout
from research_repo_tools._diagnostics import CommandParser, format_exception_diagnostics
from research_repo_tools._git_checkout import READ_ONLY_OPTIONS, git_context
from research_repo_tools.files import _publish_new_file
from research_repo_tools.process import ExecutableNotFoundError, run_command_bytes
from research_repo_tools.release_backup import _distribution_selection, accept_distribution_evidence, handoff_directory
from research_repo_tools.release_summary import render_distribution_summary
from research_repo_tools.release_validation import REPOSITORY, api, redact_release_diagnostic

# Allow both preparation jobs (15 and 150 minutes) plus runner queue time.
_PREPARATION_WAIT_SECONDS = 4 * 60 * 60


def _handoff_directory(root: Path, tag: str) -> Path:
    return handoff_directory(root, REPOSITORY, tag)


def _target_path(root: Path, tag: str, commit: str) -> Path:
    """Preserve the first captured draft identity for each tagged commit."""
    directory = _handoff_directory(root, tag)
    legacy = directory / "target.json"
    try:
        prior = release_assets._read_target(legacy)
    except FileNotFoundError:
        pass
    else:
        if (prior.repository, prior.tag) != (REPOSITORY, tag):
            raise ValueError(f"retained target belongs to a different release: {legacy}")
        if prior.commit == commit:
            return legacy
    return directory / release_assets._sha(commit) / "target.json"


def _inspect_release(root: Path) -> dict[str, Any]:
    """Accept pre-tag evidence at HEAD, or inspect a historical pushed release from its descendant."""
    tag, head = release_validation._checkout_identity(root)
    endpoint = f"git/ref/tags/{tag}"
    try:
        remote = release_validation.api(endpoint)
    except subprocess.CalledProcessError as error:
        if "HTTP 404" not in format_exception_diagnostics(error):
            raise
        commit = head
    else:
        commit = release_assets._resolve_tag_commit(tag, lambda address: remote if address == endpoint else release_validation.api(address))
    if commit == head:
        _, selection = accept_distribution_evidence(root)
        return release_validation.parse_release_json(selection)
    _require_merged_release(root, tag, commit)
    git, environment = git_context(root)
    ancestry = subprocess.run(
        [git, *READ_ONLY_OPTIONS, "merge-base", "--is-ancestor", commit, head], cwd=root, env=environment, capture_output=True, timeout=30
    )
    if ancestry.returncode == 1:
        raise ValueError("cannot establish that the remote release tag is an ancestor of the clean checkout")
    ancestry.check_returncode()
    with TemporaryDirectory() as temporary:
        proof = release_validation._retrieve_evidence(tag, commit, Path(temporary) / "dist", attempts=1, interval=0)
    if release_validation._checkout_identity(root) != (tag, head):
        raise ValueError("checkout changed during evidence inspection; retry from the reviewed release commit")
    return _evidence_result(proof)


def _evidence_result(proof: dict[str, Any]) -> dict[str, Any]:
    return {**release_validation._json(proof["manifest"]), "tag": proof["tag"], "evidence_artifact": proof["evidence_artifact"]}


def _listing(root: Path, endpoint: str, label: str) -> list[dict[str, Any]]:
    """Read every page before deciding that a release handoff record is absent."""
    address = f"repos/{REPOSITORY}/{endpoint}"
    response = release_validation.retry_github_read(address, lambda: run_command_bytes("gh", ["api", "--paginate", "--slurp", address], cwd=root))
    pages = release_validation.parse_release_json(response.stdout)
    if not isinstance(pages, list) or not pages or any(not isinstance(page, list) for page in pages):
        raise ValueError(f"malformed {label} listing")
    return [release_validation._object(row, f"{label} listing entry") for page in pages for row in page]


def _tracker(root: Path, tag: str) -> str | None:
    """Select only a unique open issue with the repository's release tracker title."""
    title = f"release: validate and publish research-repo-tools {tag}"
    matches = []
    for issue in _listing(root, "issues?state=open&per_page=100", "issue"):
        if not isinstance(issue.get("title"), str) or type(issue.get("number")) is not int or issue["number"] <= 0:
            raise ValueError("malformed issue listing entry")
        if "pull_request" not in issue and issue["title"] == title:
            matches.append(issue["number"])
    if len(matches) > 1:
        raise ValueError(f"multiple open release trackers match {tag}")
    return str(matches[0]) if matches else None


def _comment_url(url: str, issue: str) -> str:
    if not re.fullmatch(rf"https://github\.com/{re.escape(REPOSITORY)}/(?:issues|pull)/{re.escape(issue)}#issuecomment-[1-9][0-9]*", url):
        raise ValueError(f"could not confirm the GitHub comment URL for {REPOSITORY}#{issue}")
    return url


def _post_summary(root: Path, issue: str, body: str) -> str:
    """Post the summary or return the URL of its existing comment."""
    for comment in _listing(root, f"issues/{issue}/comments?per_page=100", "comment"):
        url = comment.get("html_url")
        if not isinstance(comment.get("body"), str) or not isinstance(url, str) or not url:
            raise ValueError("malformed comment listing entry")
        if comment["body"] == body:
            return _comment_url(url, issue)
    posted = run_command_bytes("gh", ["issue", "comment", issue, "--repo", REPOSITORY, "--body-file", "-"], input=body.encode("utf-8"), cwd=root)
    return _comment_url(posted.stdout.decode("utf-8").removesuffix("\n").removesuffix("\r"), issue)


def _evidence_record(root: Path, result: dict[str, Any]) -> tuple[Path, str, str]:
    """Render the retained run-specific record from authenticated distribution evidence."""
    tag, run, proof = result["tag"], result["run"], result["evidence_artifact"]
    summary = render_distribution_summary(result) + f"Signed evidence artifact: {proof['id']}, {proof['digest']}\n"
    body = f"### {tag} release evidence\n\n```text\n{summary}```"
    path = _handoff_directory(root, tag) / f"evidence-{run['id']}-{run['run_attempt']}.md"
    return path, body, summary


def record_evidence(root: Path, issue: str | None = None) -> str:
    """Retain verified evidence locally and optionally mirror it to a release issue."""
    if issue is not None and re.fullmatch(r"[1-9][0-9]*", issue) is None:
        raise ValueError("expected a positive release tracker issue number")
    result = _inspect_release(root)
    path, body, summary = _evidence_record(root, result)
    payload = (body + "\n").encode("utf-8")
    try:
        _publish_new_file(path, payload)
    except FileExistsError:
        if path.read_bytes() != payload:
            raise ValueError(f"retained evidence differs for the same run and attempt: {path}") from None
    if issue is not None:
        return _post_summary(root, issue, body)
    receipt = f"{summary}Saved evidence: {path}"
    if "signer" in result:
        from research_repo_tools.release_backup import evidence_directory

        receipt += f"\nAccepted pre-tag evidence: {evidence_directory(root, REPOSITORY, result['tag'], result['commit'])}"

    try:
        tracker = _tracker(root, result["tag"])
        if tracker is not None:
            receipt += f"\nRelease tracker: {_post_summary(root, tracker, body)}"
    except (ExecutableNotFoundError, OSError, ValueError, subprocess.SubprocessError) as error:
        diagnostic = redact_release_diagnostic(format_exception_diagnostics(error))
        print(console_text(f"Optional issue handoff incomplete: {diagnostic}", sys.stderr), file=sys.stderr)
    return receipt


def _require_merged_release(root: Path, tag: str, commit: str) -> None:
    """Identify the release or recovery PR for this exact tagged merge commit."""
    release_assets._stable_tag(tag)
    endpoint = f"commits/{release_assets._sha(commit)}/pulls?per_page=100"
    matches = 0
    for pr in _listing(root, endpoint, "pull request"):
        if "merged_at" not in pr or "merge_commit_sha" not in pr:
            raise ValueError("malformed pull request listing entry")
        merged_at = pr["merged_at"]
        if merged_at is None or pr["merge_commit_sha"] != commit:
            continue
        if not isinstance(merged_at, str) or datetime.fromisoformat(merged_at).tzinfo is None:
            raise ValueError("expected a timestamp with a timezone for the merged pull request")
        match pr:
            case {"base": {"ref": "main", "repo": {"full_name": base}}, "head": {"ref": head, "repo": {"full_name": source}}}:
                if base == source == REPOSITORY and head in (f"release/{tag}", f"fix/recover-{tag}"):
                    matches += 1
            case _:
                continue
    if matches != 1:
        raise ValueError(f"expected one merged release or recovery PR into main for remote release tag {tag} at {commit}")


def _wait_for_preparation(tag: str, commit: str) -> None:
    """Wait for the unique tag-push preparation run before accepting its draft."""
    endpoint = f"actions/workflows/prepare-release.yml/runs?event=push&branch={tag}&head_sha={commit}&per_page=2"
    started = monotonic()
    visible_by = started + 120
    deadline = started + _PREPARATION_WAIT_SECONDS
    timeout_message = f"GitHub has not listed preparation for {tag} at {commit}; verify the tag push and retry just release-draft {tag}"
    run_id = None
    print(f"Checking GitHub draft preparation for {tag} at {commit[:7]}...", file=sys.stderr)
    while monotonic() < deadline:
        try:
            result = api(endpoint, deadline=deadline)
        except (ValueError, subprocess.TimeoutExpired) as error:
            if monotonic() < deadline:
                raise
            raise ValueError(timeout_message) from error
        observed = monotonic()
        if observed > deadline:
            break
        if not isinstance(result, dict) or type(result.get("total_count")) is not int or not isinstance(result.get("workflow_runs"), list):
            raise ValueError("malformed draft preparation run listing")
        runs = result["workflow_runs"]
        if run_id is None and result["total_count"] == 0 and runs == []:
            if observed >= visible_by:
                break
            sleep(min(10, visible_by - observed, deadline - observed))
            continue
        if result["total_count"] != 1 or len(runs) != 1:
            raise ValueError(f"expected one tag-push preparation run for {tag} at {commit}; inspect the workflow history")
        run = runs[0]
        if not isinstance(run, dict) or not {"path", "event", "head_branch", "head_sha", "id", "status", "conclusion"} <= run.keys():
            raise ValueError("malformed draft preparation run")
        if (run["path"], run["event"], run["head_branch"], run["head_sha"]) != (".github/workflows/prepare-release.yml", "push", tag, commit):
            raise ValueError("draft preparation run differs from the expected workflow, tag or commit")
        identifier = run["id"]
        if type(identifier) is not int or identifier <= 0 or (run_id is not None and identifier != run_id):
            raise ValueError("draft preparation run identity is invalid or changed while waiting")
        url = f"https://github.com/{REPOSITORY}/actions/runs/{identifier}"
        if run["status"] == "completed":
            if run["conclusion"] != "success":
                raise ValueError(f"draft preparation ended with {run['conclusion']}: {url}")
            print(f"Draft preparation passed: {url}", file=sys.stderr)
            return
        if run["status"] not in ("requested", "queued", "pending", "waiting", "in_progress"):
            raise ValueError(f"unexpected draft preparation status {run['status']}: {url}")
        timeout_message = f"draft preparation is still {run['status']}: {url}; inspect the run and retry just release-draft {tag}"
        if run_id is None:
            print(f"Waiting for draft preparation: {url}", file=sys.stderr)
        run_id = identifier
        sleep(min(15, deadline - observed))
    raise ValueError(timeout_message)


def capture_draft(root: Path, tag: str) -> Path:
    """Wait for the reviewed release's preparation, then capture or revalidate its draft."""
    commit = release_assets._remote_commit(root, REPOSITORY, tag)
    _require_merged_release(root, tag, commit)
    _wait_for_preparation(tag, commit)
    target = release_assets.preflight_release_target(root, REPOSITORY, tag, commit, expected_title=tag)
    path = _target_path(root, tag, commit)
    try:
        _publish_new_file(path, release_assets.serialize_release_target(target))
    except FileExistsError:
        if release_assets._read_target(path) != target:
            raise ValueError(f"retained target differs from the live draft at {path}; inspect the original handoff") from None
    return path


def _publish_draft(root: Path, args: argparse.Namespace) -> None:
    """Bind the signed draft files to the saved handoff and the final GitHub publication check."""
    commit = release_assets._remote_commit(root, REPOSITORY, args.tag)
    target = release_assets._read_target(_target_path(root, args.tag, commit))
    if (target.repository, target.tag, target.commit) != (REPOSITORY, args.tag, commit):
        raise ValueError("retained target differs from the requested repository, tag or commit")
    settings = config.load(root=root)
    if args.target is not None and release_assets._read_target(settings.path(str(args.target))) != target:
        raise ValueError("supplied target differs from the retained draft target")
    print("Verifying draft distributions and signatures against the saved release evidence.", flush=True)
    document, assets = release_validation._verify_release_assets(args.tag, commit, target.release_id)
    path, body, _ = _evidence_record(root, _evidence_result(document))
    expected = (body + "\n").encode("utf-8")
    with path.open("rb") as stream:
        if stream.read(len(expected) + 1) != expected:
            raise ValueError(f"signed draft distributions differ from the saved release evidence: {path}")
    cli._publish(args, settings, target, expected_assets=assets)


def _workflow(root: Path, args: argparse.Namespace) -> None:
    from research_repo_tools.release_workflow import run_workflow

    settings = config.load(root=root)
    if args.operation in {"stage", "review", "publish"}:
        _, original = accept_distribution_evidence(root, require_saved=True)
        selected = release_validation.parse_release_json(original)
        tag = selected["tag"] if args.tag is None else args.tag
        if selected["tag"] != tag:
            raise ValueError("requested tag differs from the retained release evidence")
        target = release_assets._read_target(capture_draft(root, tag))
        if selected["commit"] != target.commit:
            raise ValueError("captured draft and pre-tag evidence commits differ")
        files: dict[str, bytes] = {}
        document, _ = release_validation._verify_release_assets(tag, target.commit, target.release_id, collect_files=files)
        if original != _distribution_selection(document):
            raise ValueError("signed draft files differ from the pre-tag selection")
        run_workflow(settings, args, prepared=(target, files))
    else:
        run_workflow(settings, args)


def main() -> int:
    """Run one maintainer handoff and print its comment URL or target path."""
    from research_repo_tools.release_workflow import add_commands

    parser = CommandParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("draft").add_argument("tag")
    commands.add_parser("evidence").add_argument("issue", nargs="?")
    cli._publish_arguments(commands.add_parser("publish", allow_abbrev=False))
    commands.add_parser("target-path").add_argument("tag")
    add_commands(commands)
    args = parser.parse_args()
    root = Path(os.environ.get("RRT_RELEASE_CHECKOUT", ".")).resolve()
    try:
        if args.command == "workflow":
            _workflow(root, args)
            return 0
        if args.command == "publish":
            _publish_draft(root, args)
            return 0
        if args.command == "draft":
            output = capture_draft(root, args.tag).as_posix()
        elif args.command == "target-path":
            commit = release_assets._remote_commit(root, REPOSITORY, args.tag)
            output = _target_path(root, args.tag, commit).as_posix()
        else:
            output = record_evidence(root, args.issue)
        write_stdout(f"{output}\n".encode("utf-8"))
    except (ExecutableNotFoundError, OSError, ValueError, subprocess.SubprocessError, release_assets.ReleasePublicationUnknownError) as error:
        print(console_text(redact_release_diagnostic(format_exception_diagnostics(error)), sys.stderr), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
