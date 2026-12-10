"""Execute the documented writer against inert handoff/provider fixtures."""

import contextlib
import copy
import io
import json
import os
import shlex
from pathlib import Path

import pytest
import yaml

from research_repo_tools import cli, release_interfaces, release_validation
from research_repo_tools.changelog import template
from research_repo_tools.release_assets import ReleaseTarget, parse_release_target
from research_repo_tools.release_receipts import TagSource, retrieve_draft_receipt
from tests.fixtures.receipts import Provider
from tests.fixtures.release_evidence import COMMIT, AuthenticatedDraft

SHA = "a" * 40


def test_benchmark_dispatch_retains_the_original_receipt_before_bootstrap(tmp_path, run_workflow_step):
    jobs = yaml.safe_load(template("release-benchmarks.yml", owner="example", repository="package"))["jobs"]
    record, retain, checkout = jobs["runtime"]["steps"][:3]
    assert '"$GITHUB_EVENT_PATH"' in record["run"]
    assert retain["uses"].startswith("actions/upload-artifact@")
    assert retain["with"]["name"] == "benchmark-dispatch-${{ github.run_id }}-${{ github.run_attempt }}"
    assert retain["with"]["path"] == "${{ runner.temp }}/benchmark-dispatch.json"
    assert checkout["uses"].startswith("actions/checkout@")
    assert "run_attempt" not in jobs["runtime"]["if"]
    retrieve = next(step for step in jobs["fetch"]["steps"] if step.get("id") == "retrieve")
    assert "release workflow receive-benchmark" in retrieve["run"]
    marker = next(step for step in jobs["fetch"]["steps"] if step.get("name") == "Confirm exhausted GitHub read retries")
    assert marker["if"] == "failure() && steps.retrieve.outcome == 'failure' && steps.retrieve.outputs.transient_read == 'true'"
    assert jobs["fetch"]["permissions"] == {"actions": "read", "contents": "write"}
    assert all("checkout@" not in step.get("uses", "") for step in jobs["fetch"]["steps"])
    assert all(permission == "read" for permission in jobs["verify"]["permissions"].values())
    confirm = jobs["confirm-draft"]
    assert set(confirm["needs"]) == {"runtime", "verify"}
    assert confirm["permissions"] == jobs["fetch"]["permissions"]
    assert confirm["env"] == jobs["fetch"]["env"]
    assert all("checkout@" not in step.get("uses", "") for step in confirm["steps"])
    confirmation = next(step for step in confirm["steps"] if step.get("id") == "confirm")
    assert confirmation["name"] == "Confirm live draft inventory"
    assert "release workflow confirm-benchmark --repository 'example/package'" in confirmation["run"]
    assert next(step["if"] for step in confirm["steps"] if step.get("name") == marker["name"]) == marker["if"].replace("retrieve", "confirm")
    inputs = {"tag": "v1.2.3", "transfer": "original", "digest": "a" * 64}
    (tmp_path / "event.json").write_bytes(json.dumps({"inputs": inputs}).encode())
    env = dict(os.environ, RELEASE_TAG=inputs["tag"], GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1", GITHUB_EVENT_PATH="event.json", RUNNER_TEMP=".")
    receipt = tmp_path / "benchmark-dispatch.json"
    for workflow_ref in ("refs/heads/main", "refs/tags/v1.2.3"):
        result = run_workflow_step(record["run"], cwd=tmp_path, env=env | {"GITHUB_REF": workflow_ref}, timeout=30)
        if workflow_ref == "refs/heads/main":
            assert result.returncode != 0 and b"Select the release tag" in result.stderr
            assert not receipt.exists()
        else:
            assert result.returncode == 0, result.stderr
            assert json.loads(receipt.read_bytes()) == {"run": "123", "attempt": "1", "inputs": inputs}


def test_documented_receipt_policy_retrieves_the_example_target(tmp_path, monkeypatch):
    guide = Path(__file__).resolve().parents[2] / "docs/PREPARING_DRAFTS.md"
    text = guide.read_text(encoding="utf-8")
    source = template("prepare-draft.yml", owner="example", repository="package")
    document = text.split("```toml\n", 1)[1].split("\n```", 1)[0]
    configuration = tmp_path / "receipt.toml"
    configuration.write_text(document.replace("OWNER/REPO", "example/package"), encoding="utf-8", newline="\n")
    policy = release_interfaces.load_receipt_policy(configuration)
    provider = Provider(policy)
    provider.workflow_text = source.encode("utf-8")
    monkeypatch.setattr(release_validation.subprocess, "run", provider.execute)
    result = retrieve_draft_receipt(policy, TagSource("refs/tags/v1.2.3", SHA), provider.read)
    assert result.target == parse_release_target(result.target_bytes) == ReleaseTarget("example/package", "v1.2.3", 91, SHA, "v1.2.3")


@pytest.fixture
def authenticated_draft():
    """Keep the provider patches and both checkouts alive for one writer scenario."""
    with contextlib.ExitStack() as stack:
        yield AuthenticatedDraft(stack)


@pytest.mark.parametrize(
    "scenario",
    (
        "first-run",
        "prior-run",
        "prior-run-next-page",
        "missing-current",
        "duplicate-run",
        "incomplete-history",
        "wrong-workflow",
        "artifact-digest",
        "attempt-changed-during-download",
    ),
)
def test_documented_writer_requires_original_handoff_and_first_tag_intent(authenticated_draft, monkeypatch, scenario):
    source = template("prepare-draft.yml", owner="example", repository="package")
    workflow = yaml.safe_load(source)
    command = next(
        step["run"] for step in workflow["jobs"]["prepare"]["steps"] if step.get("name") == "Authenticate inert handoff and prepare unpublished draft"
    )
    provider = authenticated_draft.provider
    monkeypatch.chdir(authenticated_draft.writer)
    policy_file = authenticated_draft.writer / "handoff-policy.toml"
    policy_file.write_text(command.split("<<'TOML'\n", 1)[1].split("\nTOML", 1)[0].replace("OWNER/REPO", "example/package"), encoding="utf-8", newline="\n")
    policy = release_interfaces.load_receipt_policy(policy_file)
    provider.tag_workflow.update(path=policy.workflow, name=policy.workflow_name)
    provider.tag_run.update(path=policy.workflow, name=policy.workflow_name)
    provider.tag_jobs[0].update(
        name=policy.required_steps[0][0],
        steps=[{"name": step, "status": "completed", "conclusion": "success"} for step in policy.required_steps[0][1]],
        labels=["ubuntu-24.04"],
    )
    provider.workflow_text = source.encode("utf-8")
    for name, value in {
        "GITHUB_REPOSITORY": policy.repository,
        "GITHUB_RUN_ID": "101",
        "GITHUB_RUN_ATTEMPT": "1",
        "RELEASE_TAG": "v1.2.3",
        "RELEASE_COMMIT": COMMIT,
        "HANDOFF_ID": "301",
        "HANDOFF_SHA256": authenticated_draft.selected.sha256,
        "RUNNER_TEMP": str(authenticated_draft.writer),
    }.items():
        monkeypatch.setenv(name, value)
    current = provider.tag_run
    history = [copy.deepcopy(current)]
    if scenario == "prior-run":
        history.append({**current, "id": 100})
    elif scenario == "prior-run-next-page":
        history.extend({**current, "id": index, "head_branch": "v0.1.0"} for index in range(1, 100))
        history.append({**current, "id": 100})
    elif scenario == "missing-current":
        history = []
    elif scenario == "duplicate-run":
        history.append(dict(current))
    elif scenario == "wrong-workflow":
        history[0]["workflow_id"] = 8
    elif scenario == "artifact-digest":
        provider.handoff_artifact["digest"] = "sha256:" + "c" * 64
    elif scenario == "attempt-changed-during-download":
        provider.after_handoff = lambda: current.update(run_attempt=2)
    provider.history = history
    original_read = provider.read

    def read(endpoint):
        result = original_read(endpoint)
        if scenario == "incomplete-history" and endpoint.startswith("actions/workflows/7/runs?"):
            result["total_count"] += 1
        return result

    monkeypatch.setattr(provider, "read", read)
    arguments = command.split("python -I -m research_repo_tools", 1)[1].replace("\\\n", "")
    args = [os.path.expandvars(value) for value in shlex.split(arguments)]
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as errors:
        status = cli.main(["--root", str(authenticated_draft.writer), *args])
    state = authenticated_draft.writer / "draft-state"
    if scenario == "first-run":
        assert status == 0, errors.getvalue()
        assert len(provider.posts) == 1
        assert parse_release_target((state / "target.json").read_bytes()).release_id == 91
    else:
        assert status == 1
        assert provider.posts == []
        assert not (state / "draft-receipt.json").exists()
        assert not (state / "target.json").exists()
    if scenario == "prior-run-next-page":
        assert "actions/workflows/7/runs?per_page=100&page=2" in provider.requests
