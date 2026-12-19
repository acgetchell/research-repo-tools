"""Installed API/CLI release handoffs with synthetic GitHub data and inert bytes."""

import contextlib
import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from functools import partial
from pathlib import Path
from typing import Any, override
from urllib.parse import parse_qs, urlsplit

import pytest

from research_repo_tools import cli, config, release_assets, release_staging
from research_repo_tools.release_assets import (
    ReleasePublicationUnknownError,
    ReleaseTarget,
    download_release_asset,
    parse_release_target,
    preflight_release_target,
    publish_release_asset,
    revalidate_release_target,
    serialize_release_target,
)
from research_repo_tools.release_publishing import publish_reviewed_release
from research_repo_tools.release_staging import stage_release_assets
from tests.doubles import Recorder, attribute, expected_call, raises, returns, scripted, substitute, temporary_mapping
from tests.fixture_environment import git_environment
from tests.fixtures import directory_alias
from tests.fixtures.receipts import Provider

REPOSITORY = "example/project"
TAG = "v1.2.3"
SHA = "a" * 40
PAYLOAD = b"inert\r\n\xff\x00baseline\n"


@contextlib.contextmanager
def locked_claim(claim):
    unlink = Path.unlink

    def refuse_claim_removal(path, *, missing_ok=False):
        if path == claim:
            raise PermissionError("claim is locked")
        return unlink(path, missing_ok=missing_ok)

    with attribute(Path, "unlink", refuse_claim_removal):
        yield


class GitHubFixture:
    def __init__(self):
        self.release: dict[str, Any] = {
            "url": f"https://api.github.com/repos/{REPOSITORY}/releases/9",
            "id": 9,
            "tag_name": TAG,
            "name": TAG,
            "draft": True,
            "immutable": False,
            "prerelease": False,
            "assets": [],
        }
        self.commit = SHA
        self.ref = f"refs/tags/{TAG}"
        self.annotation = False
        self.annotation_object = None
        self.ref_object = None
        self.tag_objects = {}
        self.calls = []
        self.uploaded = []
        self.published = 0
        self.on_upload = lambda: None
        self.on_download = lambda: None
        self.on_read = lambda: None
        self.publication_response = None
        self.upload_error = None
        self.releases = None
        self.asset_pages = None
        self.downloaded = PAYLOAD

    def asset(self):
        return {"id": 8, "name": "baseline.tar.gz", "state": "uploaded", "size": len(PAYLOAD), "digest": "sha256:" + hashlib.sha256(PAYLOAD).hexdigest()}

    def run(self, program, args, **kwargs):
        assert program == "gh"
        self.calls.append(args)
        endpoint = f"repos/{REPOSITORY}/releases/9"
        if "POST" in args:
            assert args[3] == f"https://uploads.github.com/{endpoint}/assets?name=baseline.tar.gz"
            assert args[4:7] == ["--header", "Content-Type: application/octet-stream", "--input"]
            self.uploaded.append(Path(args[7]).read_bytes())
            if self.upload_error:
                raise self.upload_error
            self.release["assets"].append(self.asset())
            self.on_upload()
            value = self.asset()
        elif "PATCH" in args:
            assert args == ["api", "--method", "PATCH", endpoint, "--field", "draft=false"]
            self.published += 1
            self.release["draft"] = False
            value = self.release if self.publication_response is None else self.publication_response
            if isinstance(value, Exception):
                raise value
        elif args[0] == "release":
            value = {"databaseId": 9, "tagName": TAG}
        elif args[-1] == f"repos/{REPOSITORY}/releases?per_page=100":
            value = [[self.release]] if self.releases is None else self.releases
        elif args[-1] == endpoint:
            self.on_read()
            value = self.release
        elif args[-1] == f"{endpoint}/assets?per_page=100":
            value = [self.release["assets"]] if self.asset_pages is None else self.asset_pages
        elif args[-1] == f"repos/{REPOSITORY}/git/ref/tags/{TAG}":
            value = {
                "ref": self.ref,
                "object": self.ref_object
                if self.ref_object is not None
                else {"type": "tag" if self.annotation else "commit", "sha": "b" * 40 if self.annotation else self.commit},
            }
        elif args[-1] in self.tag_objects:
            value = self.tag_objects[args[-1]]
        elif args[-1] == f"repos/{REPOSITORY}/git/tags/" + "b" * 40:
            value = {"sha": "b" * 40, "object": {"type": "commit", "sha": self.commit}} if self.annotation_object is None else self.annotation_object
        else:
            raise AssertionError(f"unexpected API request: {args}")
        payload = value if isinstance(value, bytes) else json.dumps(value).encode("utf-8")
        return subprocess.CompletedProcess([program, *args], 0, payload, b"")

    def download(self, root, repository, identifier, limit):
        assert repository == REPOSITORY and identifier == 8
        self.on_download()
        return self.downloaded


class BatchGitHubFixture(GitHubFixture):
    def __init__(self):
        super().__init__()
        self.payloads = {}
        self.fail_after_upload = None

    @override
    def run(self, program, args, **kwargs):
        if "POST" not in args:
            return super().run(program, args, **kwargs)
        self.calls.append(args)
        parsed = urlsplit(args[3])
        assert parsed.netloc == "uploads.github.com" and parsed.path == f"/repos/{REPOSITORY}/releases/9/assets"
        name = parse_qs(parsed.query)["name"][0]
        payload = Path(args[7]).read_bytes()
        identifier = 100 + len(self.uploaded)
        self.uploaded.append(payload)
        self.payloads[identifier] = payload
        asset = {"id": identifier, "name": name, "state": "uploaded", "size": len(payload), "digest": "sha256:" + hashlib.sha256(payload).hexdigest()}
        self.release["assets"].append(asset)
        self.on_upload()
        if self.fail_after_upload == len(self.uploaded):
            raise OSError("connection lost after upload")
        return subprocess.CompletedProcess([program, *args], 0, json.dumps(asset).encode(), b"")

    @override
    def download(self, root, repository, identifier, limit):
        assert repository == REPOSITORY
        self.on_download()
        return self.payloads[identifier]


class TestReleaseStaging:
    @pytest.fixture(autouse=True)
    def prepare_release_staging(self, resources):
        temporary = tempfile.TemporaryDirectory(prefix="release staging café ")
        resources.callback(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.assets = tuple(self.root / name for name in ("acceptance.json", "policy.json", "payload.tar.gz"))
        for index, asset in enumerate(self.assets):
            asset.write_bytes(PAYLOAD + bytes([index]))
        self.journal = self.root / "journal.json"
        self.destination = self.root / "transfer.json"
        self.target = ReleaseTarget(REPOSITORY, TAG, 9, SHA, TAG)
        self.server = BatchGitHubFixture()
        resources.enter_context(substitute("research_repo_tools.release_assets.run_command_bytes", self.server.run))
        resources.enter_context(substitute("research_repo_tools.release_assets._download", self.server.download))

    def stage(self, assets=None):
        return stage_release_assets(
            self.root, self.target, self.assets if assets is None else assets, journal=self.journal, destination=self.destination, approve=True
        )

    def test_receiver_checks_original_ids_bytes_and_target_on_every_retry(self):
        transfer = self.stage()
        target = self.root / "target.json"
        target.write_bytes(serialize_release_target(self.target))
        destination = self.root / "restored"
        args = [
            "--root",
            str(self.root),
            "release",
            "assets",
            "receive",
            "--target",
            str(target),
            "--output",
            str(destination),
            "--transfer",
            str(self.destination),
            "--transfer-sha256",
            hashlib.sha256(transfer).hexdigest(),
        ]
        with attribute(release_staging, "_download", self.server.download):
            for _ in range(2):
                assert cli.main(args) == 0
                assert [(destination / p.name).read_bytes() for p in self.assets] == [p.read_bytes() for p in self.assets]
            self.server.release["assets"][0]["id"] += 500
            with contextlib.redirect_stderr(io.StringIO()) as error:
                assert cli.main(args) == 1
            assert "original staged asset identity changed" in error.getvalue()
            assert cli.main([*args[:-1], "0" * 64]) == 1
        assert self.server.uploaded == [p.read_bytes() for p in self.assets]

    def test_receive_aborts_if_the_relative_destination_moves_during_download(self, monkeypatch):
        transfer = self.stage()
        other = self.root / "other"
        other.mkdir()
        monkeypatch.chdir(self.root)
        self.server.on_download = lambda: monkeypatch.chdir(other)
        with attribute(release_staging, "_download", self.server.download), pytest.raises(ValueError, match="staged asset destination changed"):
            release_staging.receive_release_assets(
                self.root, self.target, transfer, transfer_sha256=hashlib.sha256(transfer).hexdigest(), output=Path("restored")
            )
        assert not (self.root / "restored").exists()
        assert not (other / "restored").exists()

    def test_publish_reuses_the_exact_reviewed_transfer_without_downloading_again(self):
        transfer = self.stage()
        (self.root / "target.json").write_bytes(serialize_release_target(self.target))
        args = [
            "--root",
            str(self.root),
            "release",
            "publish",
            TAG,
            "--approve",
            "--target",
            "target.json",
            "--asset-transfer",
            "transfer.json",
            "--transfer-sha256",
            hashlib.sha256(transfer).hexdigest(),
        ]
        expected = {(asset["name"], asset["id"], asset["size"], asset["digest"].removeprefix("sha256:")) for asset in self.server.release["assets"]}
        with (
            attribute(release_staging, "_download", raises(AssertionError("repeated asset download"))),
            substitute("research_repo_tools.release_publishing.publish_reviewed_release", Recorder()) as publish,
        ):
            assert cli.main(args) == 0
            assert publish.calls[-1].kwargs["target"] == self.target
            assert publish.calls[-1].kwargs["expected_assets"] == expected
            self.destination.write_bytes(transfer + b" ")
            with contextlib.redirect_stderr(io.StringIO()) as error:
                assert cli.main(args) == 1
            assert "trusted transfer" in error.getvalue()
            assert len(publish.calls) == 1

    def test_uncertain_dispatch_retains_the_request_and_reports_its_path(self):
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        failure = subprocess.TimeoutExpired("gh", 30)
        with substitute("research_repo_tools.registry_dispatch.run_command_bytes", Recorder(raises(failure))) as send:
            with pytest.raises(ValueError, match="inspect the original workflow run") as raised:
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
            assert str(self.journal) in str(raised.value)
            assert raised.value.__cause__ is failure
            assert json.loads(self.journal.read_bytes()) == {"ref": TAG, "inputs": {"tag": TAG}}
            with pytest.raises(ValueError, match="dispatch outcome is uncertain"):
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
            assert len(send.calls) == 1

    def test_accepted_dispatch_reports_run_when_the_local_receipt_cannot_be_saved(self):
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        response = subprocess.CompletedProcess(["gh"], 0, b'{"workflow_run_id":31}')
        # Preserve a conflicting receipt so the operator can reconcile both run IDs.
        receipt = self.journal.with_suffix(".run.json")
        receipt.write_bytes(b'{"run":30}')
        with substitute("research_repo_tools.registry_dispatch.run_command_bytes", Recorder(returns(response))) as send:
            with pytest.raises(ValueError, match="GitHub accepted workflow run 31") as raised:
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
            assert str(self.journal) in str(raised.value)
            assert json.loads(self.journal.read_bytes()) == {"ref": TAG, "inputs": {"tag": TAG}}
            assert receipt.read_bytes() == b'{"run":30}'
            with pytest.raises(ValueError, match="dispatch outcome is uncertain"):
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
            assert len(send.calls) == 1

    def test_dangling_benchmark_receipt_prevents_another_dispatch(self):
        from research_repo_tools.registry_dispatch import benchmarks

        receipt = self.root / "benchmark-dispatch.run.json"
        target = self.root / "missing receipt"
        target.mkdir()
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", receipt.name, target.name], cwd=self.root, check=True, capture_output=True, timeout=30)
        else:
            receipt.symlink_to(target, target_is_directory=True)
        target.rmdir()
        assert not receipt.exists()
        assert receipt.exists(follow_symlinks=False)
        (self.root / "transfer.json").write_bytes(b'{"selected":"original"}\n')
        with (
            substitute("research_repo_tools.registry_dispatch.run_command_bytes", Recorder()) as send,
            pytest.raises(ValueError, match="requires the original request"),
        ):
            benchmarks(config.parse({}, root=self.root), self.target, self.root, {"benchmark-workflow": "benchmark.yml"})
        assert not send.calls
        assert not (self.root / "benchmark-dispatch.json").exists()

    def test_benchmark_retry_identifies_the_original_run_and_sends_one_request(self):
        from research_repo_tools.registry_dispatch import benchmarks

        settings = config.parse({}, root=self.root)
        options = {"benchmark-workflow": "benchmark.yml"}
        transfer = self.root / "transfer.json"
        transfer.write_bytes(b'{"selected":"original"}\n')
        run = {
            "id": 31,
            "run_attempt": 1,
            "event": "workflow_dispatch",
            "head_sha": self.target.commit,
            "head_branch": TAG,
            "path": ".github/workflows/benchmark.yml",
            "repository": {"full_name": self.target.repository},
        }
        response = subprocess.CompletedProcess([], 0, b'{"workflow_run_id":31}', b"")
        with (
            substitute("research_repo_tools.registry_dispatch.run_command_bytes", Recorder(returns(response))) as send,
            substitute("research_repo_tools.registry_dispatch.api", Recorder(returns(run))) as read,
        ):
            benchmarks(settings, self.target, self.root, options)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                benchmarks(settings, self.target, self.root, options)
            assert "/actions/runs/31" in output.getvalue()
            assert read.calls == [expected_call("actions/runs/31", repository=self.target.repository)]
            with pytest.raises(ValueError, match="differs from the selected run"):
                benchmarks(settings, self.target, self.root, options, recover_run=32)
            with temporary_mapping(run, {"run_attempt": 2}), pytest.raises(ValueError, match="differs from the original"):
                benchmarks(settings, self.target, self.root, options)
            with pytest.raises(ValueError, match="differs from the original"):
                benchmarks(settings, self.target, self.root, {"benchmark-workflow": "other.yml"})
            transfer.write_bytes(b'{"selected":"different"}\n')
            with pytest.raises(ValueError, match="uncertain"):
                benchmarks(settings, self.target, self.root, options)
            receipt = self.root / "benchmark-dispatch.run.json"
            transfer.write_bytes(b'{"selected":"original"}\n')
            receipt.write_bytes(json.dumps({"run": 31, "request_sha256": "0" * 64}).encode())
            with pytest.raises(ValueError, match="differs from the retained request"):
                benchmarks(settings, self.target, self.root, options)
            receipt.unlink()
            with pytest.raises(ValueError, match="uncertain"):
                benchmarks(settings, self.target, self.root, options)
            assert len(send.calls) == 1

    def test_lost_benchmark_response_recovers_the_original_inputs_without_redispatch(self):
        from research_repo_tools.registry_dispatch import benchmarks
        from research_repo_tools.release_receipts import TagPushPolicy

        settings = config.parse({}, root=self.root)
        options = {"benchmark-workflow": "benchmark.yml"}
        provider = Provider(TagPushPolicy(REPOSITORY, ".github/workflows/benchmark.yml", "Benchmark", (("run", ("Measure",)),)), self.target)
        provider.run["event"] = "workflow_dispatch"
        provider.artifact["name"] = "benchmark-dispatch-101-1"
        (self.root / "transfer.json").write_bytes(b'{"selected":"original"}\n')
        receipt = self.root / "benchmark-dispatch.run.json"
        with (
            substitute("research_repo_tools.registry_dispatch.run_command_bytes", Recorder(raises(subprocess.TimeoutExpired("gh", 30)))) as send,
            substitute("research_repo_tools.registry_dispatch.api", lambda endpoint, *, repository: provider.read(endpoint)),
            substitute("research_repo_tools.release_validation._download_zip", lambda repository, identifier, limit: provider.zip),
        ):
            with pytest.raises(ValueError, match="requires the original request"):
                benchmarks(settings, self.target, self.root, options, recover_run=101)
            assert not send.calls
            with pytest.raises(ValueError, match="uncertain"):
                benchmarks(settings, self.target, self.root, options)
            request = (self.root / "benchmark-dispatch.json").read_bytes()
            inputs = json.loads(request)["inputs"]
            record = {"run": "101", "attempt": "1", "inputs": inputs}
            provider.retain({"benchmark-dispatch.json": json.dumps({**record, "inputs": {**inputs, "digest": "0" * 64}}).encode()})
            with pytest.raises(ValueError, match="inputs differ"):
                benchmarks(settings, self.target, self.root, options, recover_run=101)
            assert not receipt.exists()
            provider.retain({"benchmark-dispatch.json": json.dumps(record).encode()})
            with attribute(provider, "history", [provider.run, {**provider.run, "id": 102}]), pytest.raises(ValueError, match="ambiguous original"):
                benchmarks(settings, self.target, self.root, options, recover_run=101)
            assert not receipt.exists()
            journal = self.root / "benchmark-dispatch.json"

            def change_request_during_download(*args):
                journal.write_bytes(request + b"\n")
                return provider.zip

            with (
                substitute("research_repo_tools.release_validation._download_zip", change_request_during_download),
                pytest.raises(ValueError, match="request or transfer changed"),
            ):
                benchmarks(settings, self.target, self.root, options, recover_run=101)
            assert not receipt.exists()
            journal.write_bytes(request)
            benchmarks(settings, self.target, self.root, options, recover_run=101)
            assert json.loads(receipt.read_bytes()) == {"run": 101, "request_sha256": hashlib.sha256(request).hexdigest()}
            benchmarks(settings, self.target, self.root, options)
            assert len(send.calls) == 1

    def test_resume_failed_fetch_rechecks_the_original_and_recovery_at_review_and_publish(self, resources):
        self._check_draft_read_recovery(resources, "fetch")

    def test_resume_failed_confirmation_rechecks_the_original_and_recovery_at_review_and_publish(self, resources):
        self._check_draft_read_recovery(resources, "confirm-draft")

    def _check_draft_read_recovery(self, resources, failed_job):
        from research_repo_tools.process import ExecutableNotFoundError
        from research_repo_tools.registry_dispatch import verify_benchmark
        from research_repo_tools.release_assets import revalidate_release_target
        from research_repo_tools.release_receipts import TagPushPolicy
        from research_repo_tools.release_staging import review_digest

        (self.root / "pyproject.toml").write_bytes(
            b'[project]\nname="sample"\nversion="1.2.3"\n[tool.research-repo-tools.publishing]\n'
            b'registry="pypi"\npackage="sample"\nrepository="example/project"\nrequired-checks=[{name="ci",app-id=7}]\n'
        )
        settings = config.load(None, self.root)
        (self.root / "draft").mkdir()
        (self.root / "draft/target.json").write_bytes(serialize_release_target(self.target))
        transfer = self.stage()
        digest = hashlib.sha256(transfer).hexdigest()
        resources.enter_context(substitute("research_repo_tools.release_assets.require_release_checkout", returns(None)))
        draft = revalidate_release_target(self.root, self.target)
        (self.root / "staged-content.sha256").write_bytes(review_digest(draft, digest).encode())
        options = {"benchmark-workflow": "benchmark.yml"}
        resources.enter_context(substitute("research_repo_tools.release_workflow._configuration", returns(options)))
        resources.enter_context(substitute("research_repo_tools.registry_dispatch._configuration", returns(options)))
        resources.enter_context(substitute("research_repo_tools.release_workflow._state", returns(self.root)))
        resources.enter_context(substitute("research_repo_tools.release_workflow.require_release_checkout", returns(None)))
        resources.enter_context(substitute("research_repo_tools.release_workflow.run_git_command", returns(subprocess.CompletedProcess([], 0, SHA))))
        steps = (
            ("runtime", ("Retain original benchmark dispatch inputs",)),
            ("fetch", ("Retrieve exact independently selected draft assets", "Confirm exhausted GitHub read retries", "Upload inert candidate input")),
            ("verify", ("Verify original acquisition and full frozen acceptance",)),
            ("confirm-draft", ("Confirm live draft inventory", "Confirm exhausted GitHub read retries")),
        )
        policy = TagPushPolicy(REPOSITORY, ".github/workflows/benchmark.yml", "Benchmarks", steps)
        original = Provider(policy, self.target)
        original.run.update(event="workflow_dispatch", conclusion="failure")
        original.artifact["name"] = "benchmark-dispatch-101-1"
        failed = next(job for job in original.jobs if job["name"] == failed_job)
        failed["conclusion"] = "failure"
        failed["steps"][0]["conclusion"] = "failure"
        if failed_job == "fetch":
            failed["steps"][2]["conclusion"] = "skipped"
            for downstream in original.jobs[2:]:
                downstream.update(conclusion="skipped", steps=[])
        else:
            original.jobs[1]["steps"][1]["conclusion"] = "skipped"
        recovered = Provider(policy, self.target)
        recovered.run.update(event="workflow_dispatch", run_attempt=2)
        for job in recovered.jobs:
            job.update(run_attempt=2, id=job["id"] + 100)
        recovered.jobs[1]["steps"][1]["conclusion"] = "skipped"
        recovered.jobs[3]["steps"][1]["conclusion"] = "skipped"
        recovered.artifact.update(id=202, name="benchmark-dispatch-101-2")
        current = original
        inputs = dict(tag=TAG, digest=digest, transfer=transfer.decode())
        for provider, attempt in ((original, 1), (recovered, 2)):
            provider.retain({"benchmark-dispatch.json": json.dumps(dict(run="101", attempt=str(attempt), inputs=inputs)).encode()})

        def read(endpoint, *, repository):
            assert repository == REPOSITORY
            if endpoint == "actions/runs/101":
                return current.run.copy()
            if endpoint == "actions/runs/101/attempts/1":
                return original.run.copy()
            if endpoint.startswith(f"actions/runs/101/attempts/{recovered.run['run_attempt']}/jobs?"):
                return {"jobs": recovered.jobs}
            if endpoint.startswith("actions/runs/101/artifacts?"):
                return {"artifacts": [original.artifact, recovered.artifact]}
            return original.read(endpoint)

        resources.enter_context(substitute("research_repo_tools.registry_dispatch.api", read))
        resources.enter_context(
            substitute("research_repo_tools.release_validation._download_zip", lambda repo, ident, limit: {201: original.zip, 202: recovered.zip}[ident])
        )

        def benchmarks(*args, error=None):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                status = cli.main(["--root", str(self.root), "release", "workflow", "benchmarks", TAG, *args])
            assert status == int(error is not None), err.getvalue()
            if error:
                assert error in err.getvalue()
                assert out.getvalue() == ""
            else:
                assert err.getvalue() == ""
            return err.getvalue()

        with substitute("research_repo_tools.registry_dispatch.run_command_bytes", returns(subprocess.CompletedProcess([], 0, b'{"workflow_run_id":101}'))):
            benchmarks()
        before = {name: (self.root / name).read_bytes() for name in ("transfer.json", "benchmark-dispatch.json", "benchmark-dispatch.run.json")}
        with substitute("research_repo_tools.registry_dispatch.run_command_bytes", Recorder()) as rerun:
            if failed_job == "fetch":
                benchmarks("--resume-fetch", "102", error="must select the original dispatch ID")
                with attribute(original, "jobs", [*original.jobs, failed]):
                    benchmarks("--resume-fetch", "101", error="ambiguous benchmark job history")
                cleanup_job = {**original.jobs[0], "id": 99, "name": "cleanup", "conclusion": "cancelled"}
                with attribute(original, "jobs", [*original.jobs, cleanup_job]):
                    benchmarks("--resume-fetch", "101", error="only failed job")
                with temporary_mapping(original.workflow, {"id": 19}):
                    benchmarks("--resume-fetch", "101", error="recovery workflow ID differs")
                with temporary_mapping(original.run, {"status": "in_progress", "conclusion": None}):
                    benchmarks("--resume-fetch", "101", error="requires a terminal failed run")
                with temporary_mapping(failed, {"steps": [*failed["steps"], dict(name="Other check", conclusion="cancelled", status="completed")]}):
                    benchmarks("--resume-fetch", "101", error="only failed step")
                staged_digest = self.root / "staged-content.sha256"
                previous = staged_digest.read_bytes()
                staged_digest.write_bytes(b"0" * 64)
                benchmarks("--resume-fetch", "101", error="draft differs from the original staged handoff")
                staged_digest.write_bytes(previous)
                observe_draft = release_assets._observe_release_target

                for change, diagnostic in (
                    (lambda: original.run.update(status="in_progress", conclusion=None), "benchmark attempt changed before recovery"),
                    (lambda: self.destination.write_bytes(b"replaced transfer"), "original benchmark handoff changed before recovery"),
                ):

                    def change_during_inventory(*args, **kwargs):
                        draft = observe_draft(*args, **kwargs)
                        change()
                        return draft

                    with temporary_mapping(original.run, {}), attribute(release_assets, "_observe_release_target", change_during_inventory):
                        benchmarks("--resume-fetch", "101", error=diagnostic)
                    self.destination.write_bytes(transfer)
            with temporary_mapping(failed["steps"][1], {"conclusion": "skipped"}):
                benchmarks("--resume-fetch", "101", error="Confirm exhausted GitHub read retries")
            with temporary_mapping(original.jobs[2], {"conclusion": "failure"}):
                benchmarks("--resume-fetch", "101", error="only failed job")
            with attribute(original, "history", [original.run, original.run]):
                benchmarks("--resume-fetch", "101", error="ambiguous original")
            if failed_job == "confirm-draft":
                with temporary_mapping(original.jobs[2]["steps"][0], {"conclusion": "failure"}):
                    benchmarks("--resume-fetch", "101", error="Verify original acquisition")
            assert not rerun.calls
            post = ["api", "--include", "--method", "POST", f"repos/{REPOSITORY}/actions/runs/101/rerun"]
            claim = self.root / "benchmark-recovery-2.json"
            claim.write_bytes(b"another recovery")
            benchmarks("--resume-fetch", "101", error="conflicting benchmark recovery claim")
            assert not rerun.calls
            assert claim.read_bytes() == b"another recovery"
            claim.unlink()
            if failed_job == "fetch":
                rerun.action = raises(
                    subprocess.CalledProcessError(
                        1,
                        ["gh", "api"],
                        output=b'HTTP/2.0 503 Service Unavailable\r\n\r\n{"message":"HTTP 403"}',
                        stderr=b"HTTP 503 for https://example.test/api?ticket=private",
                    )
                )
                diagnostic = benchmarks("--resume-fetch", "101", error="outcome is uncertain")
                assert "HTTP 503" in diagnostic
                assert "inspect run 101" in diagnostic
                assert "ticket=private" not in diagnostic
            else:
                rerun.action = raises(ExecutableNotFoundError("fixture gh is unavailable"))
                benchmarks("--resume-fetch", "101", error="fixture gh is unavailable")
                assert not claim.exists()
                assert rerun.calls == [expected_call("gh", post, cwd=self.root)]
                rerun.calls.clear()
                rerun.action = raises(
                    subprocess.CalledProcessError(1, ["gh", "api"], output=b"HTTP/2.0 403 Forbidden\r\n\r\n", stderr=b"Resource not accessible")
                )
                with locked_claim(claim):
                    diagnostic = benchmarks("--resume-fetch", "101", error="GitHub rejected the benchmark rerun (HTTP 403)")
                assert f"could not release the claim at {claim}" in diagnostic
                assert "claim is locked" in diagnostic
                assert json.loads(claim.read_bytes())["failed_job"] == failed_job
                claim.rename(self.root / "rejected-recovery.json")
                assert rerun.calls == [expected_call("gh", post, cwd=self.root)]
                rerun.calls.clear()
                diagnostic = benchmarks("--resume-fetch", "101", error="GitHub rejected the benchmark rerun (HTTP 403)")
                assert "--resume-fetch 101" in diagnostic
                assert not claim.exists()
                assert before == {name: (self.root / name).read_bytes() for name in before}
                assert rerun.calls == [expected_call("gh", post, cwd=self.root)]
                rerun.calls.clear()
                rerun.action = returns(None)
                benchmarks("--resume-fetch", "101")
            assert rerun.calls == [expected_call("gh", post, cwd=self.root)]
            assert json.loads(claim.read_bytes())["failed_job"] == failed_job
            diagnostic = benchmarks("--resume-fetch", "101", error="outcome is uncertain")
            assert "inspect run 101 for attempt 2" in diagnostic
            assert str(claim) in diagnostic
            with pytest.raises(ValueError, match="has not reached its authorized attempt"):
                verify_benchmark(settings, self.target, transfer, record_review=True)
            assert not (self.root / "reviewed-benchmark.json").exists()
            current = recovered
            with temporary_mapping(original.run, {"conclusion": "success"}):
                benchmarks("--resume-fetch", "101", error="expected a terminal draft read failure")
            benchmarks("--resume-fetch", "101")
            benchmarks()
            assert len(rerun.calls) == 1
        assert before == {name: (self.root / name).read_bytes() for name in before}
        verify_benchmark(settings, self.target, transfer, record_review=True)
        selected = json.loads((self.root / "reviewed-benchmark.json").read_bytes())
        assert (selected["run"], selected["attempt"], selected["job"], selected["receipt"]["id"]) == (101, 2, recovered.jobs[3]["id"], 202)
        assert selected["jobs"] == {job["name"]: job["id"] for job in recovered.jobs}
        assert len(selected["recovery"]) == 1
        verify_benchmark(settings, self.target, transfer, record_review=False)
        with temporary_mapping(original.jobs[1], {"id": 23}), pytest.raises(ValueError, match="retained authorization"):
            verify_benchmark(settings, self.target, transfer, record_review=False)
        with temporary_mapping(recovered.jobs[2]["steps"][0], {"conclusion": "failure"}), pytest.raises(ValueError, match="required step"):
            verify_benchmark(settings, self.target, transfer, record_review=False)

        if failed_job == "confirm-draft":
            # Exercise approval storage with the full supported history after provider authentication.
            history = [hashlib.sha256(f"recovery {attempt}".encode()).hexdigest() for attempt in range(1, 51)]
            recovered.run["run_attempt"] = 51
            for job in recovered.jobs:
                job["run_attempt"] = 51
            recovered.artifact["name"] = "benchmark-dispatch-101-51"
            recovered.retain({"benchmark-dispatch.json": json.dumps(dict(run="101", attempt="51", inputs=inputs)).encode()})
            approval = self.root / "reviewed-benchmark.json"
            approval.unlink()
            with substitute("research_repo_tools.registry_dispatch._benchmark_recovery", Recorder(returns((recovered.run, history)))) as authenticate:
                verify_benchmark(settings, self.target, transfer, record_review=True)
                retained = approval.read_bytes()
                assert len(retained) > 4096
                assert json.loads(retained)["recovery"] == history
                verify_benchmark(settings, self.target, transfer, record_review=False)
                approval.write_bytes(retained + b"x")
                with pytest.raises(ValueError, match="exceeds its byte limit"):
                    verify_benchmark(settings, self.target, transfer, record_review=False)
                approval.write_bytes(retained)
                authenticate.action = scripted([(recovered.run, history), (recovered.run, history[:-1])])
                with pytest.raises(ValueError, match="recovery changed during verification"):
                    verify_benchmark(settings, self.target, transfer, record_review=True)
                assert approval.read_bytes() == retained

    def test_review_and_publish_require_the_original_successful_benchmark(self, resources, subtests):
        from research_repo_tools.process import run_git_command
        from research_repo_tools.release_backup import evidence_directory
        from research_repo_tools.release_receipts import TagPushPolicy

        if os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1":
            pytest.skip("disposable Git mutations disabled")
        checkout = self.root / "checkout"
        (checkout / "tooling").mkdir(parents=True)
        (checkout / "pyproject.toml").write_bytes(
            b'[project]\nname="sample"\nversion="1.2.3"\n[tool.research-repo-tools.publishing]\n'
            b'registry="pypi"\npackage="sample"\nrepository="example/project"\nrequired-checks=[{name="ci",app-id=7}]\n'
        )
        policy = checkout / "tooling/release-workflow.toml"
        policy.write_bytes(
            b'schema=1\nbenchmark-asset="payload.tar.gz"\nbenchmark-workflow="benchmark.yml"\nbenchmark-job="archive"\nbenchmark-step="Check transfer"\n'
        )
        git = partial(run_git_command, cwd=checkout, env=git_environment())
        git(["init", "-q"])
        git(["add", "--", "tooling/release-workflow.toml", "pyproject.toml"])
        git(["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--no-gpg-sign", "-m", "Release policy"])
        commit = git(["rev-parse", "HEAD"]).stdout.strip()
        self.target = ReleaseTarget(REPOSITORY, TAG, 9, commit, TAG)
        self.server.commit = commit
        state = evidence_directory(checkout, REPOSITORY, TAG, commit).parent
        gates = (
            ("archive", ("Check transfer",)),
            ("verify", ("Verify original acquisition and full frozen acceptance",)),
            ("confirm-draft", ("Confirm live draft inventory",)),
        )
        provider = Provider(TagPushPolicy(REPOSITORY, ".github/workflows/benchmark.yml", "Benchmarks", gates), self.target)
        provider.run["event"] = "workflow_dispatch"
        provider.artifact["name"] = "benchmark-dispatch-101-1"
        self.server.release["html_url"] = f"https://github.com/{REPOSITORY}/releases/tag/untagged-test"
        with tarfile.open(self.assets[-1], "w:gz") as archive:
            member = tarfile.TarInfo("evidence/run.json")
            member.size = len(PAYLOAD)
            archive.addfile(member, io.BytesIO(PAYLOAD))
        files = {path.name: path.read_bytes() for path in self.assets}
        resources.enter_context(substitute("research_repo_tools.release_workflow._collect", returns((self.target, files))))
        resources.enter_context(substitute("research_repo_tools.release_workflow.require_release_checkout", returns(None)))
        resources.enter_context(substitute("research_repo_tools.release_assets.require_release_checkout", returns(None)))
        resources.enter_context(substitute("research_repo_tools.release_publishing._check_release_source", returns(commit)))
        head = subprocess.CompletedProcess([], 0, commit)
        resources.enter_context(substitute("research_repo_tools.release_workflow.run_git_command", returns(head)))
        resources.enter_context(substitute("research_repo_tools.release_publishing.run_git_command", returns(head)))
        resources.enter_context(substitute("research_repo_tools.release_publishing._api", returns({"enabled": True})))
        resources.enter_context(substitute("research_repo_tools.registry_dispatch.check_upload_capacity", returns(None)))
        resources.enter_context(substitute("research_repo_tools.release_staging._download", self.server.download))
        resources.enter_context(substitute("research_repo_tools.registry_dispatch.api", lambda endpoint, *, repository: provider.read(endpoint)))
        resources.enter_context(substitute("research_repo_tools.release_validation._download_zip", lambda *args: provider.zip))
        resources.enter_context(
            substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("unexpected benchmark acquisition")))
        )
        dispatch = resources.enter_context(
            substitute("research_repo_tools.registry_dispatch.run_command_bytes", Recorder(raises(AssertionError("unexpected redispatch"))))
        )

        def workflow(operation, *arguments, error=None):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as stderr:
                status = cli.main(["--root", str(checkout), "release", "workflow", operation, TAG, *arguments])
            assert status == int(error is not None), stderr.getvalue()
            if error is not None:
                assert error in stderr.getvalue()
                assert self.server.release["draft"]
                assert self.server.published == 0

        workflow("stage", "--approve")
        assert Counter(self.server.payloads.values()) == Counter(files.values())
        workflow("review", error="missing benchmark dispatch request")
        # End the dispatching process with a lost response. The recovery process
        # receives only the checkout and its on-disk handoff.
        interrupted = subprocess.run(
            [
                sys.executable,
                "-I",
                "-X",
                "utf8",
                "-c",
                """
import subprocess, sys
import pytest
from research_repo_tools import cli, release_workflow, registry_dispatch
attempts = []
def send(*args, **kwargs):
    attempts.append(args)
    raise subprocess.TimeoutExpired("gh", 30)
with pytest.MonkeyPatch.context() as scope:
    scope.setattr(release_workflow, "require_release_checkout", lambda *a, **kw: None)
    scope.setattr(release_workflow, "run_git_command", lambda *a, **kw: subprocess.CompletedProcess([], 0, sys.argv[2]))
    scope.setattr(registry_dispatch, "run_command_bytes", send)
    status = cli.main(["--root", sys.argv[1], "release", "workflow", "benchmarks", sys.argv[3]])
    assert len(attempts) == 1
    sys.exit(status)
""",
                str(checkout),
                commit,
                TAG,
            ],
            cwd=checkout,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )
        assert interrupted.returncode == 1, interrupted.stderr
        assert "dispatch outcome is uncertain" in interrupted.stderr
        workflow("review", error="uncertain")
        request = json.loads((state / "benchmark-dispatch.json").read_bytes())
        record = {"run": "101", "attempt": "1", "inputs": request["inputs"]}
        provider.retain({"benchmark-dispatch.json": json.dumps(record).encode()})
        workflow("benchmarks", "--recover-run", "101")
        workflow("benchmarks")
        for status, conclusion in (("queued", None), ("in_progress", None), ("completed", "cancelled"), ("completed", "failure")):
            with subtests.test(status=status, conclusion=conclusion), temporary_mapping(provider.run, {"status": status, "conclusion": conclusion}):
                workflow("review", error="has not succeeded")
        with attribute(provider, "jobs", [*provider.jobs, *provider.jobs]):
            workflow("review", error="ambiguous verify")
        with attribute(provider, "jobs", provider.jobs[:-1]):
            workflow("review", error="missing or ambiguous confirm-draft")
        with temporary_mapping(provider.jobs[-1]["steps"][0], {"conclusion": "skipped"}):
            workflow("review", error="Confirm live draft inventory")
        with temporary_mapping(provider.jobs[0]["steps"][0], {"conclusion": "skipped"}):
            workflow("review", error="did not validate required step")
        with temporary_mapping(provider.run, {"workflow_id": 34}):
            workflow("review", error="configured workflow ID")
        with temporary_mapping(provider.run["head_repository"], {"full_name": "example/other"}):
            workflow("review", error="repository differs from the target")
        with attribute(provider, "artifacts", []):
            workflow("review", error="no unique benchmark-dispatch")
        # The other transfer has exactly the same archive and checksums, on a different draft.
        other = json.loads(request["inputs"]["transfer"])
        other["target"]["release_id"] += 1
        serialized = json.dumps(other)
        other_record = {**record, "inputs": {**request["inputs"], "transfer": serialized, "digest": hashlib.sha256(serialized.encode()).hexdigest()}}
        provider.retain({"benchmark-dispatch.json": json.dumps(other_record).encode()})
        workflow("review", error="inputs differ")
        assert not (state / "reviewed.sha256").exists()
        assert not (state / "reviewed-benchmark.json").exists()
        policy.unlink()  # Recovery and review still use the policy in the released commit.
        workflow("benchmarks", "--recover-run", "101")
        provider.retain({"benchmark-dispatch.json": json.dumps(record).encode()})
        workflow("review")
        workflow("review")

        with temporary_mapping(provider.run, {"conclusion": "failure"}):
            workflow("review", error="has not succeeded")
            workflow("publish", "--approve", error="has not succeeded")
        assert self.server.published == 0

        with contextlib.redirect_stdout(io.StringIO()), pytest.raises(ValueError, match="benchmark publication requires the original reviewed transfer"):
            publish_reviewed_release(config.load(None, checkout), TAG)
        assert self.server.published == 0

        def cancel_during_download(*args):
            provider.run["conclusion"] = "cancelled"
            return provider.zip

        with substitute("research_repo_tools.release_validation._download_zip", cancel_during_download):
            workflow("publish", "--approve", error="benchmark run is no longer successful")
        provider.run["conclusion"] = "success"

        # The verifier can change after publication has checked the final draft inventory.
        def invalidate_verifier(*args, **kwargs):
            release = revalidate_release_target(*args, **kwargs)
            provider.run["conclusion"] = "failure"
            return release

        with substitute("research_repo_tools.release_publishing.revalidate_release_target", invalidate_verifier):
            workflow("publish", "--approve", error="has not succeeded")
        provider.run["conclusion"] = "success"
        with temporary_mapping(provider.run, {"run_attempt": 2}):
            workflow("publish", "--approve", error="differs from the original")
        for job in provider.jobs:
            with temporary_mapping(job, {"id": 500}):
                workflow("publish", "--approve", error="differs from the original draft review")
        original_zip, original_artifact = provider.zip, provider.artifact.copy()
        provider.retain({"benchmark-dispatch.json": json.dumps(other_record).encode()})
        workflow("publish", "--approve", error="inputs differ")
        provider.zip = original_zip
        provider.artifact.update(original_artifact)

        reviewed = state / "reviewed-benchmark.json"
        reviewed.unlink()  # A handoff approved before benchmark verification became mandatory.
        workflow("publish", "--approve", error="original draft review")
        workflow("review")

        def publish(program, arguments, **kwargs):
            if "PATCH" in arguments:
                self.server.release["immutable"] = True
            return self.server.run(program, arguments, **kwargs)

        with substitute("research_repo_tools.release_assets.run_command_bytes", publish):
            workflow("publish", "--approve")
        assert self.server.published == 1
        assert self.server.release["immutable"]
        assert not dispatch.calls
        assert Counter(self.server.uploaded) == Counter(files.values())

    def test_dispatch_can_be_retried_after_restoring_a_missing_github_cli(self):
        from research_repo_tools.process import ExecutableNotFoundError
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        response = subprocess.CompletedProcess([], 0, b'{"workflow_run_id":31}', b"")
        with substitute("research_repo_tools.registry_dispatch.run_command_bytes", scripted([ExecutableNotFoundError("missing gh"), response])):
            with pytest.raises(ExecutableNotFoundError, match="missing gh"):
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
            assert not self.journal.exists()
            _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
        assert json.loads(self.journal.with_suffix(".run.json").read_bytes())["run"] == 31

    def test_unsent_dispatch_identifies_the_claim_when_cleanup_fails(self):
        from research_repo_tools.process import ExecutableNotFoundError
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        missing = ExecutableNotFoundError("missing gh")
        with (
            substitute("research_repo_tools.registry_dispatch.run_command_bytes", raises(missing)),
            locked_claim(self.journal),
            pytest.raises(ValueError, match="No workflow request was sent") as raised,
        ):
            _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
        assert raised.value.__cause__ is missing
        assert str(self.journal) in str(raised.value)
        assert "claim is locked" in str(raised.value)
        assert json.loads(self.journal.read_bytes()) == {"ref": TAG, "inputs": {"tag": TAG}}
        assert not self.journal.with_suffix(".run.json").exists()

    def test_rejected_dispatch_preserves_the_response_status_and_request_for_reconciliation(self):
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        rejection = subprocess.CalledProcessError(1, ["gh", "api"], stderr=b"gh: Bad credentials (HTTP 401)")
        with substitute("research_repo_tools.registry_dispatch.run_command_bytes", raises(rejection)):
            with pytest.raises(ValueError, match="HTTP 401"):
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
        assert json.loads(self.journal.read_bytes()) == {"ref": TAG, "inputs": {"tag": TAG}}
        assert not self.journal.with_suffix(".run.json").exists()

    def test_oversize_dispatch_stops_before_claiming_the_journal(self):
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        inputs: dict[str, str] = {"transfer": "é" * (65_535 - len('{"transfer":""}'))}
        with substitute(
            "research_repo_tools.registry_dispatch.run_command_bytes", Recorder(returns(subprocess.CompletedProcess([], 0, b'{"workflow_run_id":31}', b"")))
        ) as send:
            with pytest.raises(ValueError, match="65,535-character"):
                _dispatch(settings, self.target, "publish.yml", {"transfer": inputs["transfer"] + "x"}, self.journal)
            assert not self.journal.exists()
            assert not send.calls
            _dispatch(settings, self.target, "publish.yml", inputs, self.journal)
            posted = send.calls[-1].kwargs["input"]
            assert json.loads(posted) == {"ref": TAG, "inputs": inputs}
            assert self.journal.read_bytes() == posted

    def test_publish_reuses_only_the_ci_approval_selected_at_draft_review(self):
        from research_repo_tools.release_workflow import _reviewed_ci

        settings = config.parse({}, root=self.root)
        approval = self.root / "approval.json"
        original = b'{"selection": "original"}\n'
        approval.write_bytes(original)
        with temporary_mapping(os.environ, {}):
            os.environ.pop("RRT_RELEASE_REUSE_EVIDENCE", None)
            parser = cli.parser()
        review = parser.parse_args(["release", "workflow", "review", TAG, "--reuse-evidence", str(approval)])
        publish = parser.parse_args(["release", "workflow", "publish", TAG, "--approve"])
        selected = _reviewed_ci(settings, self.root, review)
        assert selected == original
        record = self.root / "reviewed-ci.json"
        record.write_bytes(original)
        approval.write_bytes(b'{"selection": "another"}\n')
        assert _reviewed_ci(settings, self.root, publish) == original
        publish.reuse_evidence = approval
        with pytest.raises(ValueError, match="differs from the selection"):
            _reviewed_ci(settings, self.root, publish)
        assert record.read_bytes() == original

    def test_independent_dispatch_verifies_the_complete_published_inventory(self, subtests):
        transfer = self.stage()
        digest = hashlib.sha256(transfer).hexdigest()
        (self.root / "target.json").write_bytes(serialize_release_target(self.target))
        args = [
            "--root",
            str(self.root),
            "release",
            "assets",
            "verify-published",
            "--target",
            "target.json",
            "--transfer",
            "transfer.json",
            "--transfer-sha256",
        ]
        self.server.release.update(draft=False, immutable=True)
        self.server.release["assets"].reverse()
        self.server.calls.clear()
        assert cli.main([*args, digest]) == 0
        with contextlib.redirect_stderr(io.StringIO()) as error:
            assert cli.main([*args, "0" * 64]) == 1
            assert "trusted transfer" in error.getvalue()
        published = copy.deepcopy(self.server.release)
        asset, *others = published["assets"]
        cases = [
            {"draft": True, "immutable": False},
            {"immutable": False},
            {"prerelease": True},
            {"id": 51},
            {"assets": others},
            {"assets": [asset, *others, dict(asset, id=99, name="extra.json")]},
            *({"assets": [dict(asset, **change), *others]} for change in ({"id": 99}, {"size": 99}, {"digest": "sha256:" + "0" * 64}, {"state": "starter"})),
        ]
        for change in cases:
            with subtests.test(change=change):
                self.server.release = {**published, **change}
                with pytest.raises(ValueError):
                    release_staging.verify_published_inventory(self.root, self.target, transfer, transfer_sha256=digest)
        self.server.release = published
        self.server.commit = "d" * 40
        with pytest.raises(ValueError, match="remote release tag commit"):
            release_staging.verify_published_inventory(self.root, self.target, transfer, transfer_sha256=digest)
        for call in self.server.calls:
            assert call[:-1] in (["api"], ["api", "--paginate", "--slurp"])
            assert call[-1].startswith(f"repos/{REPOSITORY}/")

    def test_batch_rejects_nonportable_names_before_opening_files_or_contacting_github(self, subtests):
        for name in ("report.", "CON.txt"):
            with subtests.test(name=name), pytest.raises(ValueError, match="normalized repository-relative path"):
                self.stage((self.root / name,))
        assert self.server.calls == []
        assert not self.journal.exists()
        assert not self.destination.exists()

    def test_batch_rejects_aliased_checkout_outputs_before_effects(self, subtests):
        checkout = self.root / "checkout"
        checkout.mkdir()
        sentinel = checkout / "retained.bin"
        sentinel.write_bytes(PAYLOAD)
        alias = self.root / "CHECKOUT"
        with directory_alias(checkout, alias):
            for journal, destination in ((alias / "journal.json", self.destination), (self.journal, alias / "transfer.json")):
                with subtests.test(journal=journal, destination=destination), pytest.raises(ValueError, match="outside the observed source checkout"):
                    stage_release_assets(self.root, self.target, self.assets, journal=journal, destination=destination, approve=True, checkout=checkout)
                assert not (journal.exists() or destination.exists())
        assert sentinel.read_bytes() == PAYLOAD
        assert [asset.read_bytes() for asset in self.assets] == [PAYLOAD + bytes([index]) for index in range(3)]
        assert self.server.calls == []

    def test_batch_checks_dependencies_twice_for_one_or_several_assets_and_retries_exact_bytes(self, subtests):
        from research_repo_tools.dependency_provenance import check_release_dependencies

        for count in (1, 3):
            with subtests.test(count=count):
                self.journal.unlink(missing_ok=True)
                self.destination.unlink(missing_ok=True)
                self.server.release["assets"] = []
                self.server.uploaded = []
                with substitute("research_repo_tools.dependency_provenance.check_release_dependencies", Recorder(check_release_dependencies)) as checks:
                    receipt = self.stage(self.assets[:count])
                assert len(checks.calls) == 2
                assert self.server.uploaded == [p.read_bytes() for p in self.assets[:count]]
                assert self.journal.read_bytes() == receipt
                assert self.destination.read_bytes() == receipt
                assert json.loads(receipt)["state"] == "complete"
                identifiers = {a["name"]: a["id"] for a in self.server.release["assets"]}
                assert self.stage(self.assets[:count]) == receipt
                assert len(self.server.uploaded) == count
                assert {a["name"]: a["id"] for a in self.server.release["assets"]} == identifiers
                assert self.server.published == 0

    def test_interruption_after_each_upload_resumes_original_ids_without_duplicate_effects(self, subtests):
        for count in (1, 2, 3):
            with subtests.test(count=count):
                self.journal.unlink(missing_ok=True)
                self.destination.unlink(missing_ok=True)
                self.server.release["assets"] = []
                self.server.uploaded = []
                self.server.fail_after_upload = count
                with pytest.raises(ValueError, match="repeat release assets stage"):
                    self.stage()
                assert self.journal.is_file()
                assert not self.destination.exists()
                original = {a["name"]: a["id"] for a in self.server.release["assets"]}
                self.server.fail_after_upload = None
                receipt = json.loads(self.stage())
                assert len(self.server.uploaded) == 3
                assert original.items() <= {name: a["id"] for name, a in receipt["assets"].items()}.items()
                assert len(receipt["assets"]) == 3
                assert self.server.published == 0

    def test_batch_input_read_volume_is_linear_in_selected_bytes(self, subtests):
        read = release_staging._read
        for count in (1, 3):
            with subtests.test(count=count):
                self.journal.unlink(missing_ok=True)
                self.destination.unlink(missing_ok=True)
                self.server.release["assets"] = []
                self.server.uploaded = []
                selected = self.assets[:count]
                observed = []

                def counted(path, limit):
                    payload = read(path, limit)
                    if path in selected:
                        observed.append(len(payload))
                    return payload

                with attribute(release_staging, "_read", counted):
                    receipt = self.stage(selected)
                expected = [path.read_bytes() for path in selected]
                assert self.server.uploaded == expected
                assert sum(observed) <= 7 * sum(map(len, expected))
                assert self.destination.read_bytes() == receipt

    def test_changed_active_input_after_live_observation_blocks_upload(self):
        upload = release_staging._upload_asset

        def changed():
            self.assets[0].write_bytes(b"changed before POST")

        def armed(*args, **kwargs):
            self.server.on_read = changed
            return upload(*args, **kwargs)

        with attribute(release_staging, "_upload_asset", armed), pytest.raises(ValueError, match="asset input changed"):
            self.stage()
        assert self.server.uploaded == []
        assert not self.destination.exists()
        assert json.loads(self.journal.read_bytes())["assets"] == {}

    def test_changed_next_input_stops_its_upload_and_original_bytes_allow_resume(self):
        original = self.assets[1].read_bytes()

        def changed():
            self.assets[1].write_bytes(b"changed next input")

        self.server.on_upload = changed
        with pytest.raises(ValueError, match="asset input changed"):
            self.stage()
        assert self.server.uploaded == [self.assets[0].read_bytes()]
        assert not self.destination.exists()
        original_id = self.server.release["assets"][0]["id"]
        self.assets[1].write_bytes(original)
        self.server.on_upload = lambda: None
        self.stage()
        assert len(self.server.uploaded) == 3
        assert self.server.release["assets"][0]["id"] == original_id

    def test_journal_change_during_active_input_comparison_blocks_upload(self):
        read = release_staging._read

        def changed(path, limit):
            payload = read(path, limit)
            if path == self.assets[0] and self.journal.exists():
                self.journal.write_bytes(b"concurrent journal")
            return payload

        with attribute(release_staging, "_read", changed), pytest.raises(ValueError, match="journal changed concurrently"):
            self.stage()
        assert self.server.uploaded == []
        assert self.journal.read_bytes() == b"concurrent journal"
        assert not self.destination.exists()

    def test_full_input_comparisons_guard_initial_intent_and_final_retention(self, subtests):
        from research_repo_tools.dependency_provenance import check_release_dependencies

        original = self.assets[-1].read_bytes()
        for boundary in (1, 2):
            with subtests.test(boundary=boundary):
                self.journal.unlink(missing_ok=True)
                self.destination.unlink(missing_ok=True)
                self.server.release["assets"] = []
                self.server.uploaded = []
                calls = []

                def check(*args, **kwargs):
                    result = check_release_dependencies(*args, **kwargs)
                    calls.append(None)
                    if len(calls) == boundary:
                        self.assets[-1].write_bytes(b"changed during dependency pass")
                    return result

                with substitute("research_repo_tools.dependency_provenance.check_release_dependencies", check):
                    with pytest.raises(ValueError, match="asset input changed"):
                        self.stage()
                assert len(self.server.uploaded) == (0 if boundary == 1 else 3)
                assert not self.destination.exists()
                if boundary == 1:
                    assert not self.journal.exists()
                else:
                    assert json.loads(self.journal.read_bytes())["state"] == "staging"
                self.assets[-1].write_bytes(original)

    def test_replaced_asset_changed_input_and_conflicting_receipt_stop_without_effects(self):
        self.server.fail_after_upload = 2
        with pytest.raises(ValueError):
            self.stage()
        original = self.journal.read_bytes()
        self.server.fail_after_upload = None
        self.server.release["assets"][0]["id"] = 900
        with pytest.raises(ValueError, match="asset ID was replaced"):
            self.stage()
        self.server.release["assets"][0]["id"] = 100
        before = self.assets[0].read_bytes()
        self.assets[0].write_bytes(before + b"changed")
        with pytest.raises(ValueError, match="original target or input bytes"):
            self.stage()
        self.assets[0].write_bytes(before)
        damaged = json.loads(original)
        damaged["target"]["release_id"] = 9.0
        from research_repo_tools.evidence import deterministic_json

        self.journal.write_bytes(deterministic_json(damaged))
        with pytest.raises(ValueError, match="original target or input bytes"):
            self.stage()
        self.journal.write_bytes(original)
        self.destination.write_bytes(b"conflicting transfer")
        with pytest.raises(ValueError, match="existing transfer"):
            self.stage()
        assert len(self.server.uploaded) == 2
        assert self.journal.read_bytes() == original
        assert self.destination.read_bytes() == b"conflicting transfer"

    def test_local_dependency_drift_stops_uploads_and_original_bytes_allow_resume(self):
        manifest = self.root / "pyproject.toml"
        original = b'[project]\nname="fixture"\nversion="1.0.0"\n'
        manifest.write_bytes(original)

        def changed():
            manifest.write_bytes(original + b"# drift\n")

        self.server.on_upload = changed
        with pytest.raises(ValueError, match="interrupted"):
            self.stage()
        assert len(self.server.uploaded) == 1
        with pytest.raises(ValueError, match="local inputs or installed runtime changed"):
            self.stage()
        assert len(self.server.uploaded) == 1
        assert not self.destination.exists()
        manifest.write_bytes(original)
        self.server.on_upload = lambda: None
        self.stage()
        assert len(self.server.uploaded) == 3

    def test_final_fresh_failure_preserves_progress_and_no_transfer(self):
        from research_repo_tools.dependency_provenance import check_release_dependencies

        calls = []

        def dependencies(*args, **kwargs):
            calls.append(None)
            if len(calls) == 2:
                raise ValueError("registry release yanked")
            return check_release_dependencies(*args, **kwargs)

        with substitute("research_repo_tools.dependency_provenance.check_release_dependencies", dependencies), pytest.raises(ValueError):
            self.stage()
        assert len(calls) == 2
        assert len(self.server.uploaded) == 3
        assert len(json.loads(self.journal.read_bytes())["assets"]) == 3
        assert not self.destination.exists()
        self.stage()
        assert len(self.server.uploaded) == 3

    def test_batch_registry_requests_are_bounded_and_fresh_yank_blocks_transfer(self, subtests):
        cache = self.root / "crate cache"
        content = {"Cargo.toml": b'[package]\nname="upstream"\nversion="1.2.3"\n', "src/lib.rs": b"// published\r\n"}
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, payload in content.items():
                member = tarfile.TarInfo("upstream-1.2.3/" + name)
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
                path = cache / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload)
        payload = buffer.getvalue()
        digest = hashlib.sha256(payload).hexdigest()
        origin = "registry+https://github.com/rust-lang/crates.io-index"
        (self.root / "dependency-sources.toml").write_bytes(b'schema=1\n[projects.main]\necosystem="cargo"\n')
        (self.root / "Cargo.toml").write_bytes(b'[package]\nname="fixture"\nversion="1.2.3"\n[dependencies]\nupstream="=1.2.3"\n')
        (self.root / "Cargo.lock").write_bytes(
            (
                f'version=4\n[[package]]\nname="fixture"\nversion="1.2.3"\n[[package]]\nname="upstream"\nversion="1.2.3"\nsource="{origin}"\nchecksum="{digest}"\n'
            ).encode()
        )
        metadata = {
            "workspace_root": str(self.root),
            "packages": [
                {"id": "owner", "name": "fixture", "version": "1.2.3", "source": None, "manifest_path": str(self.root / "Cargo.toml")},
                {"id": "dep", "name": "upstream", "version": "1.2.3", "source": origin, "manifest_path": str(cache / "Cargo.toml")},
            ],
            "resolve": {"nodes": [{"id": "owner", "dependencies": ["dep"]}, {"id": "dep", "dependencies": []}]},
        }
        calls = []
        yank = False

        def read(url):
            calls.append(url)
            if url == "https://static.crates.io/crates/upstream/upstream-1.2.3.crate":
                return payload
            assert url == "https://crates.io/api/v1/crates/upstream/1.2.3"
            return json.dumps({"version": {"crate": "upstream", "num": "1.2.3", "yanked": yank, "checksum": digest, "crate_size": len(payload)}}).encode()

        with (
            substitute("research_repo_tools.dependency_sources.HttpSourceProvider.read", staticmethod(read)),
            substitute("research_repo_tools.dependency_graphs._resolve_cargo", returns(Path(sys.executable))),
            substitute("research_repo_tools.process.run_command", returns(subprocess.CompletedProcess([], 0, json.dumps(metadata), ""))),
        ):
            for count in (1, 3):
                with subtests.test(count=count):
                    self.journal.unlink(missing_ok=True)
                    self.destination.unlink(missing_ok=True)
                    self.server.release["assets"] = []
                    self.server.uploaded = []
                    calls.clear()
                    self.stage(self.assets[:count])
                    assert len(calls) == 4  # Two metadata + two verified archives, independent of asset count.
            self.journal.unlink()
            self.destination.unlink()
            self.server.release["assets"] = []
            self.server.uploaded = []

            def uploaded():
                nonlocal yank
                yank = True

            self.server.on_upload = uploaded
            with pytest.raises(ValueError) as failure:
                self.stage()
            assert "yanked" in str(failure.value.__cause__)
            assert len(self.server.uploaded) == 3
            assert not self.destination.exists()
            assert len(json.loads(self.journal.read_bytes())["assets"]) == 3

    def test_cli_stage_resolves_relative_inputs_and_emits_json_progress(self):
        (self.root / "assets.toml").write_bytes(b'schema=1\nrepository="example/project"\nexpected-title="tag"\n')
        (self.root / "target.json").write_bytes(serialize_release_target(self.target))
        args = [
            "--root",
            str(self.root),
            "release",
            "assets",
            "stage",
            "assets.toml",
            "--approve",
            "--commit",
            SHA,
            "--tag",
            TAG,
            "--target",
            "target.json",
            "--journal",
            "journal.json",
            "--output",
            "transfer.json",
            "--progress",
            "json",
        ]
        for asset in self.assets:
            args.extend(("--asset", asset.name))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as progress:
            assert cli.main(args) == 0
        events = [json.loads(line) for line in progress.getvalue().splitlines()]
        assert sum(e["event"] == "verified" and e["phase"] == "asset" for e in events) == 3
        assert all(e["schema"] == "research-repo-tools/dependency-progress/v1" for e in events)
        assert self.destination.is_file()
        assert self.server.published == 0


class TestReleaseTargetConsumer:
    def test_cli_rejects_a_checker_inside_a_checkout_alias(self, subtests):
        root = self.root.resolve()
        checkout = root / "observed"
        checkout.mkdir()
        checker = checkout / "checker.py"
        checker.write_bytes(b"# inert checker identity\n")
        alias = root / "OBSERVED"
        (root / "assets.toml").write_bytes(b'schema=1\nrepository="example/project"\nexpected-title="tag"\n')
        target = root / "captured.json"
        target.write_bytes(serialize_release_target(ReleaseTarget(REPOSITORY, TAG, 9, SHA, TAG)))
        output, journal = root / "output.json", root / "journal.json"
        assertions = ["assets.toml", "--checkout", str(checkout), "--commit", SHA, "--tag", TAG, "--output", str(output)]
        with (
            directory_alias(checkout, alias),
            substitute("research_repo_tools.release_interfaces.__file__", str(alias / checker.name)),
            substitute("research_repo_tools.dependency_provenance.check_release_dependencies", returns(None)),
            substitute("research_repo_tools.release_interfaces.resolve_revision", raises(AssertionError("checkout must not be inspected"))),
        ):
            for operation, extra in (
                ("preflight", []),
                ("stage", ["--target", str(target), "--asset", str(self.asset), "--journal", str(journal), "--approve"]),
            ):
                errors = io.StringIO()
                with subtests.test(operation=operation), contextlib.redirect_stderr(errors):
                    assert cli.main(["--root", str(root), "release", "assets", operation, *assertions, *extra]) == 1
                assert "trusted installed runtime outside" in errors.getvalue()
                assert not (output.exists() or journal.exists())
        assert checker.read_bytes() == b"# inert checker identity\n"
        assert self.asset.read_bytes() == PAYLOAD
        assert self.server.calls == []

    def test_configured_asset_cli_observes_checkout_and_requires_captured_target(self):
        root = self.root.resolve()
        configuration = root / "assets.toml"
        configuration.write_bytes(b'schema=1\nrepository="example/project"\nexpected-title="tag"\n')
        destination = root / "target.json"
        output = root / "actions-output"
        output.write_bytes(b"")
        common = ["--root", str(root), "release", "assets"]
        assertions = ["assets.toml", "--checkout", ".", "--commit", SHA, "--tag", TAG]
        caller = root / "caller"
        caller.mkdir()
        with (
            contextlib.chdir(caller),
            substitute("research_repo_tools.release_interfaces.resolve_revision", returns(SHA)),
            substitute("research_repo_tools.release_interfaces.require_release_checkout", Recorder()) as observed,
            substitute("research_repo_tools.release_assets.require_release_checkout", returns(None)),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            assert cli.main([*common, "preflight", *assertions, "--output", destination.name, "--github-output", output.name]) == 0
            assert len(observed.calls) > 0
            target = parse_release_target(destination.read_bytes())
            assert (target.repository, target.tag, target.commit, target.release_id) == (REPOSITORY, TAG, SHA, 9)
            assert f"commit={SHA}\n".encode() in output.read_bytes()
            upload = [*common, "upload", *assertions, "--target", destination.name, "--asset", self.asset.name, "--approve"]
            assert cli.main(upload) == 0
            assert cli.main(upload) == 0  # Identical-byte retry is deliberate.
            self.server.commit = "c" * 40
            before = len(self.server.calls)
            with contextlib.redirect_stderr(io.StringIO()):
                assert cli.main(upload) == 1
            assert not any("POST" in call or "PATCH" in call for call in self.server.calls[before:])
        assert list(caller.iterdir()) == []

    @pytest.fixture(autouse=True)
    def prepare_release_target_consumer(self, resources):
        temporary = tempfile.TemporaryDirectory(prefix="release target café ")
        resources.callback(temporary.cleanup)
        self.root = Path(temporary.name)
        self.asset = self.root / "baseline.tar.gz"
        self.asset.write_bytes(PAYLOAD)
        self.server = GitHubFixture()
        self.download_transport = release_assets._download
        resources.enter_context(substitute("research_repo_tools.release_assets.run_command_bytes", self.server.run))
        resources.enter_context(substitute("research_repo_tools.release_assets._download", self.server.download))

    def target(self):
        return preflight_release_target(self.root, REPOSITORY, TAG, SHA, expected_title=TAG)

    def upload(self, target=None, *, publish=True):
        publish_release_asset(self.root, REPOSITORY, TAG, self.asset, target=target or self.target(), publish=publish)

    def test_observed_checkout_drift_prevents_upload_or_publication(self, subtests):
        target = self.target()
        for phase in ("before-upload", "after-download"):
            with subtests.test(phase=phase):
                self.server.release["assets"] = []
                self.server.uploaded = []
                state = {"commit": "b" * 40 if phase == "before-upload" else SHA}

                def observe(command, args, **kwargs):
                    if Path(command).name.lower() not in {"git", "git.exe"}:
                        return self.server.run(command, args, **kwargs)
                    assert kwargs["cwd"] == self.root / "source"
                    output = b"H tracked\0" if "ls-files" in args or "submodule" in args else b"" if "status" in args else state["commit"].encode()
                    return subprocess.CompletedProcess(args, 0, output, b"")

                def changed():
                    state["commit"] = "b" * 40

                self.server.on_download = changed
                with (
                    substitute("research_repo_tools.release_assets.run_command_bytes", observe),
                ):
                    with pytest.raises(ValueError, match="observed release checkout"):
                        publish_release_asset(self.root, REPOSITORY, TAG, self.asset, target=target, checkout=self.root / "source", publish=True)
                assert self.server.published == 0
                assert len(self.server.uploaded) == (0 if phase == "before-upload" else 1)

    def test_preflight_lightweight_and_annotated_tags_roundtrip(self, subtests):
        for annotated in (False, True):
            with subtests.test(annotated=annotated):
                self.server.annotation = annotated
                target = self.target()
                assert target == ReleaseTarget(REPOSITORY, TAG, 9, SHA, TAG)
                payload = serialize_release_target(target)
                assert payload.endswith(b"\n")
                assert b"\r" not in payload
                assert parse_release_target(payload) == target
                assert revalidate_release_target(self.root, target).identifier == 9
        assert not self.server.uploaded
        assert self.server.published == 0

    def test_target_rejects_invalid_identity_and_ambiguous_json(self, subtests):
        valid = json.loads(serialize_release_target(self.target()))
        for field, value in [
            ("schema", "v2"),
            ("repository", "../repo"),
            ("tag", "1.2.3"),
            ("tag", "v1.2.3-rc.1"),
            ("release_id", True),
            ("release_id", 0),
            ("commit", "a" * 39),
            ("commit", "A" * 40),
            ("expected_title", ""),
            ("expected_title", "line\nline"),
            ("expected_title", 1),
            ("extra", True),
        ]:
            with subtests.test(field=field, value=value):
                with pytest.raises(ValueError):
                    parse_release_target(json.dumps({**valid, field: value}).encode())
        for field in valid:
            with subtests.test(missing=field), pytest.raises(ValueError):
                parse_release_target(json.dumps({key: value for key, value in valid.items() if key != field}).encode())
        for payload in [b'{"release_id":9,"release_id":10}', b"{}\xff", b'{"x":NaN}', b"[]"]:
            with subtests.test(payload=payload), pytest.raises(ValueError):
                parse_release_target(payload)
        for identifier in [True, 0, -1]:
            with subtests.test(identifier=identifier), pytest.raises(ValueError):
                ReleaseTarget(REPOSITORY, TAG, identifier, SHA)

    def test_target_wire_format_has_an_independent_v1_oracle(self):
        payload = (
            "{\n"
            '  "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",\n'
            '  "expected_title": "café baseline",\n'
            '  "release_id": 9,\n'
            '  "repository": "example/project",\n'
            '  "schema": "research-repo-tools/release-target/v1",\n'
            '  "tag": "v1.2.3"\n'
            "}\n"
        ).encode("utf-8")
        target = ReleaseTarget(REPOSITORY, TAG, 9, SHA, "café baseline")
        assert serialize_release_target(target) == payload
        assert parse_release_target(payload) == target

    def test_target_rejects_unicode_line_separators_before_api_access(self, subtests):
        for separator in ("\u0085", "\u2028", "\u2029"):
            title = "first" + separator + "second"
            with subtests.test(separator=separator):
                with pytest.raises(ValueError, match="single line"):
                    ReleaseTarget(REPOSITORY, TAG, 9, SHA, title)
                value = {
                    "schema": "research-repo-tools/release-target/v1",
                    "repository": REPOSITORY,
                    "tag": TAG,
                    "release_id": 9,
                    "commit": SHA,
                    "expected_title": title,
                }
                with pytest.raises(ValueError, match="single line"):
                    parse_release_target(json.dumps(value).encode("utf-8"))
                with pytest.raises(ValueError, match="single line"):
                    preflight_release_target(self.root, REPOSITORY, TAG, SHA, expected_title=title)
        assert not self.server.calls

    def test_download_preserves_real_child_bytes_and_rejects_translation(self, subtests):
        self.server.release["draft"] = False
        self.server.release["assets"] = [self.server.asset()]
        destination = self.root / "download café.tar.gz"
        popen = subprocess.Popen
        for emitted in (PAYLOAD, PAYLOAD.replace(b"\r\n", b"\n")):
            with subtests.test(emitted=emitted):
                destination.write_bytes(b"prior artifact")
                program = f"import sys; sys.stdout.buffer.write({emitted!r})"
                with (
                    substitute("research_repo_tools.release_assets._download", self.download_transport),
                    substitute("research_repo_tools.release_assets.resolve_executable", returns(Path(sys.executable))),
                    substitute(
                        "research_repo_tools.release_assets.subprocess.Popen", lambda command, **kwargs: popen([sys.executable, "-c", program], **kwargs)
                    ),
                ):
                    if emitted == PAYLOAD:
                        download_release_asset(self.root, REPOSITORY, TAG, "baseline.tar.gz", destination)
                        assert destination.read_bytes() == PAYLOAD
                    else:
                        with pytest.raises(ValueError, match="size differs"):
                            download_release_asset(self.root, REPOSITORY, TAG, "baseline.tar.gz", destination)
                        assert destination.read_bytes() == b"prior artifact"
        assert not self.server.uploaded
        assert self.server.published == 0

    def test_repository_url_identity_accepts_case_only_spelling_differences(self):
        self.server.release["url"] = self.server.release["url"].replace(REPOSITORY, REPOSITORY.upper())
        self.upload(self.target())
        assert self.server.published == 1

    def test_preflight_rejects_missing_duplicate_and_wrong_tag_refs(self, subtests):
        for releases in [[], [[]], [[self.server.release], [self.server.release]], {}, [[False]]]:
            with subtests.test(releases=releases):
                self.server.releases = releases
                with pytest.raises(ValueError):
                    self.target()
        self.server.releases = None
        self.server.ref = f"refs/heads/{TAG}"
        with pytest.raises(ValueError, match="tag is missing or differs"):
            self.target()
        self.server.ref = f"refs/tags/{TAG}"
        self.server.commit = "b" * 40
        with pytest.raises(ValueError, match="commit differs"):
            self.target()

    def test_replaced_id_and_lifecycle_or_title_drift_prevent_upload(self, subtests):
        target = self.target()
        original = copy.deepcopy(self.server.release)
        for field, value in [
            ("id", 10),
            ("id", True),
            ("tag_name", "v1.2.4"),
            ("url", "https://api.github.com/repos/other/repo/releases/9"),
            ("draft", False),
            ("immutable", True),
            ("prerelease", True),
            ("draft", 1),
            ("name", "changed"),
            ("name", None),
        ]:
            with subtests.test(field=field):
                self.server.release = {**original, field: value}
                with pytest.raises(ValueError):
                    self.upload(target)
                assert not self.server.uploaded
                assert self.server.published == 0

    def test_malformed_and_cyclic_tag_objects_reject_preflight(self, subtests):
        for obj in [{}, {"type": "tree", "sha": SHA}, {"type": "commit", "sha": "bad"}, False]:
            with subtests.test(obj=obj):
                self.server.ref_object = obj
                with pytest.raises(ValueError):
                    self.target()
        self.server.ref_object = None
        self.server.annotation = True
        for obj in [
            {"sha": "c" * 40, "object": {"type": "commit", "sha": SHA}},
            {"sha": "b" * 40, "object": {"type": "tag", "sha": "b" * 40}},
            {"sha": "b" * 40, "object": None},
        ]:
            with subtests.test(obj=obj):
                self.server.annotation_object = obj
                with pytest.raises(ValueError):
                    self.target()
        assert self.server.published == 0

    def test_annotated_tag_depth_limit_has_an_acyclic_boundary(self, subtests):
        for depth in (4, 5):
            with subtests.test(depth=depth):
                identifiers = [f"{index:040x}" for index in range(1, depth + 1)]
                self.server.ref_object = {"type": "tag", "sha": identifiers[0]}
                self.server.tag_objects = {
                    f"repos/{REPOSITORY}/git/tags/{identifier}": {
                        "sha": identifier,
                        "object": {"type": "tag" if index + 1 < depth else "commit", "sha": identifiers[index + 1] if index + 1 < depth else SHA},
                    }
                    for index, identifier in enumerate(identifiers)
                }
                self.server.calls.clear()
                if depth == 4:
                    assert self.target() == ReleaseTarget(REPOSITORY, TAG, 9, SHA, TAG)
                else:
                    with pytest.raises(ValueError, match="bounded commit identity"):
                        self.target()
                annotation_requests = [args for args in self.server.calls if args[-1].startswith(f"repos/{REPOSITORY}/git/tags/")]
                assert len(annotation_requests) == depth
                assert not self.server.uploaded
                assert self.server.published == 0

    def test_invalid_post_upload_metadata_retains_attachment_without_publication(self, subtests):
        target = self.target()
        for field, value in [("digest", None), ("digest", "sha256:" + "0" * 64), ("size", 1), ("state", "starter")]:
            with subtests.test(field=field):
                self.server.release["assets"] = []
                self.server.on_upload = lambda: self.server.release["assets"][0].update({field: value})
                with pytest.raises(ValueError):
                    self.upload(target)
                assert len(self.server.release["assets"]) == 1
                assert self.server.release["draft"]
                assert self.server.published == 0

    def test_moved_tag_before_during_upload_and_download_never_publishes(self, subtests):
        target = self.target()
        for phase in ("before", "upload", "download"):
            with subtests.test(phase=phase):
                self.server.commit = SHA
                self.server.release["assets"] = []
                self.server.on_upload = lambda: None
                self.server.on_download = lambda: None

                def change():
                    self.server.commit = "c" * 40

                if phase == "before":
                    change()
                elif phase == "upload":
                    self.server.on_upload = change
                else:
                    self.server.on_download = change
                count = len(self.server.uploaded)
                with pytest.raises(ValueError, match="commit differs"):
                    self.upload(target)
                assert len(self.server.uploaded) - count == int(phase != "before")
                assert self.server.published == 0

    def test_lifecycle_title_and_asset_drift_after_attachment_never_publish(self, subtests):
        target = self.target()
        original = copy.deepcopy(self.server.release)
        for field, value in [("id", 10), ("name", "renamed"), ("draft", False), ("immutable", True), ("prerelease", True)]:
            with subtests.test(field=field):
                self.server.release = copy.deepcopy(original)
                self.server.on_download = lambda: self.server.release.update({field: value})
                with pytest.raises(ValueError):
                    self.upload(target)
                assert self.server.published == 0
        self.server.release = copy.deepcopy(original)
        self.server.on_download = lambda: self.server.release["assets"][0].update(id=11)
        with pytest.raises(ValueError, match="identity changed"):
            self.upload(target)
        assert self.server.published == 0

    def test_upload_retry_checks_metadata_and_exact_bytes_and_publishes_last(self):
        target = self.target()
        self.upload(target, publish=False)
        assert self.server.uploaded == [PAYLOAD]
        assert self.server.published == 0
        self.upload(target)
        assert self.server.uploaded == [PAYLOAD]
        assert self.server.published == 1
        assert self.asset.read_bytes() == PAYLOAD
        # An ordinary retry after publication requires inspection, never a new PATCH.
        with pytest.raises(ValueError):
            self.upload(target)
        assert self.server.published == 1

    def test_old_signature_captures_one_invocation_target(self):
        publish_release_asset(self.root, REPOSITORY, TAG[1:], self.asset)
        assert self.server.uploaded == [PAYLOAD]
        assert self.server.published == 0

    def test_missing_conflicting_incomplete_duplicate_and_malformed_assets(self, subtests):
        target = self.target()
        for field, value in [
            ("digest", None),
            ("digest", "sha256:" + "0" * 64),
            ("digest", "sha1:bad"),
            ("size", 1),
            ("size", True),
            ("id", True),
            ("state", "starter"),
            ("state", None),
        ]:
            with subtests.test(field=field, value=value):
                self.server.release["assets"] = [{**self.server.asset(), field: value}]
                with pytest.raises(ValueError):
                    self.upload(target)
                assert not self.server.uploaded
                assert self.server.published == 0
        self.server.release["assets"] = []
        for pages in [[self.server.asset()], [[self.server.asset()], [self.server.asset()]], [[]], [False]]:
            with subtests.test(pages=pages):
                self.server.asset_pages = pages
                if pages == [[]]:
                    self.server.on_upload = lambda: None
                with pytest.raises(ValueError):
                    self.upload(target)
                assert self.server.published == 0
        self.server.asset_pages = None
        self.server.release["assets"] = [self.server.asset()]
        self.server.downloaded = b"different"
        with pytest.raises(ValueError, match="downloaded release asset differs"):
            self.upload(target)
        assert self.server.published == 0

    def test_upload_failure_preserves_draft_and_does_not_publish(self):
        target = self.target()
        self.server.upload_error = subprocess.CalledProcessError(1, ["gh", "api"])
        with pytest.raises(subprocess.CalledProcessError):
            self.upload(target)
        assert self.server.release["draft"]
        assert self.server.published == 0

    def test_publication_invalid_or_unavailable_response_reports_unknown_once(self, subtests):
        target = self.target()
        published = {**self.server.release, "draft": False, "assets": [self.server.asset()]}
        for response in [
            b"not JSON",
            b'{"id":9,"id":10}',
            {},
            *[
                {**published, field: value}
                for field, value in [("id", 10), ("tag_name", "v1.2.4"), ("draft", True), ("prerelease", True), ("name", "renamed"), ("assets", [])]
            ],
            subprocess.TimeoutExpired("gh", 10),
            subprocess.CalledProcessError(1, ["gh", "api"]),
            OSError("unavailable"),
        ]:
            with subtests.test(response=response):
                self.server.release["draft"] = True
                self.server.release["assets"] = [self.server.asset()]
                self.server.publication_response = response
                count = self.server.published
                with pytest.raises(ReleasePublicationUnknownError, match="outcome unknown.*inspect"):
                    self.upload(target)
                assert self.server.published == count + 1
                assert not self.server.uploaded
                assert not any("DELETE" in call for call in self.server.calls)

    def test_successful_publication_may_make_release_immutable(self):
        target = self.target()
        self.server.publication_response = {**self.server.release, "draft": False, "immutable": True, "assets": [self.server.asset()]}
        self.upload(target)
        assert self.server.published == 1

    def test_reviewed_publication_shares_target_and_response_validation(self, subtests):
        self.server.release["assets"] = [self.server.asset()]
        draft = revalidate_release_target(self.root, self.target())
        settings = config.parse(
            {
                "publishing": {
                    "registry": "pypi",
                    "package": "sample",
                    "repository": REPOSITORY,
                    "required-checks": [{"name": "native", "app-id": 15368}],
                    "required-assets": ["baseline.tar.gz"],
                }
            },
            root=self.root,
        )
        with (
            substitute("research_repo_tools.release_publishing._check_release_source", returns(SHA)),
            substitute("research_repo_tools.release_publishing.lookup_release", returns(draft)),
            substitute("research_repo_tools.release_publishing.run_git_command", returns(subprocess.CompletedProcess([], 0, SHA, ""))),
            substitute("research_repo_tools.release_workflow._released_workflow_policy", returns(None)),
        ):
            publish_reviewed_release(settings, TAG)
            assert self.server.published == 1
            for response in [{}, {**self.server.release, "assets": []}]:
                with subtests.test(response=response):
                    self.server.release["draft"] = True
                    self.server.publication_response = response
                    with pytest.raises(ReleasePublicationUnknownError):
                        publish_reviewed_release(settings, TAG)
            self.server.release["draft"] = True
            self.server.commit = "c" * 40
            count = self.server.published
            with pytest.raises(ValueError, match="commit differs"):
                publish_reviewed_release(settings, TAG)
            assert self.server.published == count

    def test_cli_preflight_failure_preserves_output_and_unknown_publication_is_an_error(self):
        target_path = self.root / "target.json"
        target_path.write_bytes(serialize_release_target(self.target()))
        original = target_path.read_bytes()
        self.server.commit = "c" * 40
        args = ["--root", str(self.root), "performance", "release-draft", REPOSITORY, TAG, "--commit", SHA, "--output", str(target_path)]
        with contextlib.redirect_stderr(io.StringIO()):
            assert cli.main(args) == 1
        assert target_path.read_bytes() == original
        self.server.commit = SHA
        self.server.publication_response = {}
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            assert (
                cli.main(
                    ["--root", str(self.root), "performance", "release-upload", REPOSITORY, TAG, str(self.asset), "--target", str(target_path), "--publish"]
                )
                == 1
            )
        assert stdout.getvalue() == ""
        assert "publication outcome unknown" in stderr.getvalue()
        assert "Traceback" not in stderr.getvalue()
        assert self.server.published == 1

    def test_cli_target_file_stdout_validation_and_explicit_publication(self):
        settings = config.parse({}, root=self.root)
        target_path = self.root / "target.json"
        args = ["performance", "release-draft", REPOSITORY, TAG, "--commit", SHA, "--expected-title", TAG]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert cli.run(cli.parser().parse_args(args), settings) == 0
        assert parse_release_target(output.getvalue().encode()) == self.target()
        assert cli.run(cli.parser().parse_args([*args, "--output", str(target_path)]), settings) == 0
        upload = ["performance", "release-upload", REPOSITORY, TAG, str(self.asset), "--target", str(target_path)]
        assert cli.run(cli.parser().parse_args(upload), settings) == 0
        assert self.server.published == 0
        assert cli.run(cli.parser().parse_args([*upload, "--publish"]), settings) == 0
        assert self.server.published == 1
        target_path.write_bytes(b'{"release_id":9,"release_id":10}')
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            assert cli.main(["--root", str(self.root), *upload, "--publish"]) == 1
        assert stdout.getvalue() == ""
        assert "duplicate JSON field" in stderr.getvalue()
        assert "Traceback" not in stderr.getvalue()
        assert self.server.published == 1

    def test_cli_explicit_empty_values_never_downgrade_release_binding(self, subtests):
        for value in ("", " "):
            for action, extra, diagnostic in [
                ("release-draft", ["--commit", value], "full lowercase GitHub commit SHA"),
                ("release-draft", ["--commit", SHA, "--output", value], "--output must be a nonempty path"),
                ("release-upload", [str(self.asset), "--target", value, "--publish"], "--target must be a nonempty path"),
            ]:
                with subtests.test(value=value, action=action, extra=extra):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        status = cli.main(["--root", str(self.root), "performance", action, REPOSITORY, TAG, *extra])
                    assert status == 1
                    assert stdout.getvalue() == ""
                    assert diagnostic in stderr.getvalue()
                    assert "Traceback" not in stderr.getvalue()
                    assert not self.server.calls
                    assert not self.server.uploaded
                    assert self.server.published == 0
                    assert self.asset.read_bytes() == PAYLOAD

    def test_mismatched_handoff_and_invalid_assertions_fail_before_api(self, subtests):
        target = ReleaseTarget("other/repo", TAG, 9, SHA)
        with pytest.raises(ValueError, match="repository/tag differ"):
            self.upload(target)
        for tag, commit in [("1.2.3", SHA), (TAG, "bad")]:
            with subtests.test(tag=tag, commit=commit), pytest.raises(ValueError):
                preflight_release_target(self.root, REPOSITORY, tag, commit)
        assert not self.server.calls
