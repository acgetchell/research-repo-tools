"""Original tag-push receipt policy and GitHub provider fixture."""

import base64
import copy
import hashlib
import io
import json
import subprocess
from pathlib import Path
from typing import Any

from research_repo_tools.release_assets import ReleaseTarget, serialize_release_target
from research_repo_tools.release_receipts import TagPushPolicy, TagSource
from tests.fixtures.archives import zip_asset

COMMIT = "a" * 40


SOURCE = TagSource("refs/tags/v1.2.3", COMMIT)


POLICY = TagPushPolicy(
    "example/package", ".github/workflows/prepare.yml", "Prepare draft", (("verify", ("Verify source",)), ("prepare", ("Prepare", "Retain")))
)


class Provider:
    """Serve a tag workflow, original run history, and a retained receipt archive for one policy."""

    def __init__(self, policy: TagPushPolicy = POLICY, target: ReleaseTarget | None = None):
        self.policy = policy
        self.target = target or ReleaseTarget(policy.repository, SOURCE.tag, 91, COMMIT, SOURCE.tag)
        self.calls = []
        self.downloads = []
        self.after_download = lambda: None
        self.workflow = {"id": 7, "path": self.policy.workflow, "name": self.policy.workflow_name, "state": "active"}
        self.workflow_text = b'name: Prepare draft\non:\n  push:\n    tags: ["v*"]\njobs: {}\n'
        self.run: dict[str, Any] = {
            "id": 101,
            "run_attempt": 1,
            "workflow_id": 7,
            "path": self.policy.workflow,
            "name": self.policy.workflow_name,
            "head_sha": self.target.commit,
            "head_branch": self.target.tag,
            "event": "push",
            "repository": {"id": 4, "full_name": self.policy.repository},
            "head_repository": {"id": 4, "full_name": self.policy.repository},
            "pull_requests": [],
            "status": "completed",
            "conclusion": "success",
        }
        self.history = [self.run]
        # Raw provider transport deliberately admits malformed rejection fixtures.
        self.jobs: list[dict[str, Any]] = [
            {
                "id": index,
                "name": name,
                "run_id": 101,
                "run_attempt": 1,
                "head_sha": self.target.commit,
                "head_branch": self.target.tag,
                "status": "completed",
                "conclusion": "success",
                "labels": ["ubuntu-24.04"],
                "steps": [{"name": step, "status": "completed", "conclusion": "success"} for step in steps],
            }
            for index, (name, steps) in enumerate(self.policy.required_steps, 10)
        ]
        self.receipt = {
            "schema": "research-repo-tools/draft-receipt/v1",
            "repository": self.policy.repository,
            "tag": self.target.tag,
            "commit": self.target.commit,
            "title": self.target.tag,
            "state": "captured",
            "release_id": self.target.release_id,
            "notes_sha256": "b" * 64,
            "selection_sha256": "c" * 64,
        }
        self.artifact: dict[str, Any] = {
            "id": 201,
            "name": "draft-receipt-101-1",
            "expired": False,
            "workflow_run": {"id": 101, "head_sha": self.target.commit, "head_branch": self.target.tag, "repository_id": 4, "head_repository_id": 4},
        }
        self.artifacts = [self.artifact]
        self.annotated = False
        self.tag_commit = self.target.commit
        self.retain()

    def retain_published(self, **fields):
        """Retain the original event receipt using a release-only publisher and CDT's run title."""
        self.workflow_text = b"on: {release: {types: [published]}, workflow_dispatch: {}}\n"
        target = self.target
        title = f"Verify published release {target.tag} (release {target.release_id})"
        self.run.update(event="release", name=title, display_title=title, path=f"{self.policy.workflow}@refs/tags/{target.tag}")
        self.artifact["name"] = "published-release-101-1"
        receipt = {
            "run": "101",
            "attempt": "1",
            "release_id": target.release_id,
            "repository": target.repository,
            "commit": target.commit,
            "tag": target.tag,
            **fields,
        }
        self.retain({"published-release.json": json.dumps(receipt).encode()})
        return receipt

    def retain(self, files=None):
        """Rebuild the immutable artifact bytes and their advertised digest from the selected files."""
        files = files if files is not None else {"target.json": serialize_release_target(self.target), "draft-receipt.json": json.dumps(self.receipt).encode()}
        stream = io.BytesIO()
        zip_asset(stream, list(files.items()))
        self.zip = stream.getvalue()
        self.artifact.update(digest="sha256:" + hashlib.sha256(self.zip).hexdigest(), size_in_bytes=len(self.zip))

    def read(self, endpoint):
        """Serve a copy of one GitHub response and record its endpoint."""
        self.calls.append(endpoint)
        if endpoint == f"git/ref/tags/{self.target.tag}":
            value = {
                "ref": f"refs/tags/{self.target.tag}",
                "object": {"type": "tag" if self.annotated else "commit", "sha": "d" * 40 if self.annotated else self.tag_commit},
            }
        elif endpoint == f"git/tags/{'d' * 40}":
            value = {"sha": "d" * 40, "object": {"type": "commit", "sha": self.tag_commit}}
        elif endpoint == f"actions/workflows/{Path(self.policy.workflow).name}":
            value = self.workflow
        elif endpoint == f"contents/{self.policy.workflow}?ref={self.target.commit}":
            value = {
                "type": "file",
                "path": self.policy.workflow,
                "encoding": "base64",
                "size": len(self.workflow_text),
                "content": base64.b64encode(self.workflow_text).decode(),
                "sha": hashlib.sha1(b"blob " + str(len(self.workflow_text)).encode() + b"\0" + self.workflow_text).hexdigest(),
            }
        elif endpoint == "actions/runs/101":
            value = self.run
        elif endpoint == (
            f"actions/workflows/{Path(self.policy.workflow).name}/runs?event=workflow_dispatch&branch={self.target.tag}&head_sha={self.target.commit}"
            "&per_page=100&page=1"
        ):
            value = {"total_count": len(self.history), "workflow_runs": self.history}
        elif endpoint.startswith("actions/workflows/7/runs?"):
            assert endpoint.startswith("actions/workflows/7/runs?per_page=100&page=")
            page = int(endpoint.rsplit("=", 1)[1])
            value = {"total_count": len(self.history), "workflow_runs": self.history[(page - 1) * 100 : page * 100]}
        elif endpoint == "actions/runs/101/attempts/1/jobs?per_page=100&page=1":
            value = {"total_count": len(self.jobs), "jobs": self.jobs}
        elif endpoint == "actions/runs/101/artifacts?per_page=100&page=1":
            value = {"total_count": len(self.artifacts), "artifacts": self.artifacts}
        elif endpoint == "actions/artifacts/201":
            value = self.artifact
        else:
            raise AssertionError(f"unexpected provider read: {endpoint}")
        return copy.deepcopy(value)

    def execute(self, command, *, stdout, **kwargs):
        """Write the retained receipt ZIP to the requested download stream."""
        assert command == ["gh", "api", f"repos/{self.policy.repository}/actions/artifacts/201/zip"]
        self.downloads.append(command)
        stdout.write(self.zip)
        self.after_download()
        return subprocess.CompletedProcess(command, 0)
