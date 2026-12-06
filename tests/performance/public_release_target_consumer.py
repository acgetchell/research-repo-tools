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
import unittest
from functools import partial
from pathlib import Path
from typing import Any, override
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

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
from tests.fixture_environment import git_environment
from tests.fixtures.receipts import Provider

REPOSITORY = "example/project"
TAG = "v1.2.3"
SHA = "a" * 40
PAYLOAD = b"inert\r\n\xff\x00baseline\n"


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


class TestReleaseStaging(unittest.TestCase):
    @override
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="release staging café ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.assets = tuple(self.root / name for name in ("acceptance.json", "policy.json", "payload.tar.gz"))
        for index, asset in enumerate(self.assets):
            asset.write_bytes(PAYLOAD + bytes([index]))
        self.journal = self.root / "journal.json"
        self.destination = self.root / "transfer.json"
        self.target = ReleaseTarget(REPOSITORY, TAG, 9, SHA, TAG)
        self.server = BatchGitHubFixture()
        self.enterContext(patch("research_repo_tools.release_assets.run_command_bytes", side_effect=self.server.run))
        self.enterContext(patch("research_repo_tools.release_assets._download", side_effect=self.server.download))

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
        with patch.object(release_staging, "_download", side_effect=self.server.download):
            for _ in range(2):
                self.assertEqual(cli.main(args), 0)
                self.assertEqual([(destination / p.name).read_bytes() for p in self.assets], [p.read_bytes() for p in self.assets])
            self.server.release["assets"][0]["id"] += 500
            with contextlib.redirect_stderr(io.StringIO()) as error:
                self.assertEqual(cli.main(args), 1)
            self.assertIn("original staged asset identity changed", error.getvalue())
            self.assertEqual(cli.main([*args[:-1], "0" * 64]), 1)
        self.assertEqual(self.server.uploaded, [p.read_bytes() for p in self.assets])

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
            patch.object(release_staging, "_download", side_effect=AssertionError("repeated asset download")),
            patch("research_repo_tools.release_publishing.publish_reviewed_release") as publish,
        ):
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(publish.call_args.kwargs["target"], self.target)
            self.assertEqual(publish.call_args.kwargs["expected_assets"], expected)
            self.destination.write_bytes(transfer + b" ")
            with contextlib.redirect_stderr(io.StringIO()) as error:
                self.assertEqual(cli.main(args), 1)
            self.assertIn("trusted transfer", error.getvalue())
            self.assertEqual(publish.call_count, 1)

    def test_uncertain_dispatch_retains_the_request_and_reports_its_path(self):
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        failure = subprocess.TimeoutExpired("gh", 30)
        with patch("research_repo_tools.registry_dispatch.run_command_bytes", side_effect=failure) as send:
            with self.assertRaisesRegex(ValueError, "inspect the original workflow run") as raised:
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
            self.assertIn(str(self.journal), str(raised.exception))
            self.assertIs(raised.exception.__cause__, failure)
            self.assertEqual(json.loads(self.journal.read_bytes()), {"ref": TAG, "inputs": {"tag": TAG}})
            with self.assertRaisesRegex(ValueError, "dispatch outcome is uncertain"):
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
            self.assertEqual(send.call_count, 1)

    def test_accepted_dispatch_reports_run_when_the_local_receipt_cannot_be_saved(self):
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        response = subprocess.CompletedProcess(["gh"], 0, b'{"workflow_run_id":31}')
        # Preserve a conflicting receipt so the operator can reconcile both run IDs.
        receipt = self.journal.with_suffix(".run.json")
        receipt.write_bytes(b'{"run":30}')
        with patch("research_repo_tools.registry_dispatch.run_command_bytes", return_value=response) as send:
            with self.assertRaisesRegex(ValueError, "GitHub accepted workflow run 31") as raised:
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
            self.assertIn(str(self.journal), str(raised.exception))
            self.assertEqual(json.loads(self.journal.read_bytes()), {"ref": TAG, "inputs": {"tag": TAG}})
            self.assertEqual(receipt.read_bytes(), b'{"run":30}')
            with self.assertRaisesRegex(ValueError, "dispatch outcome is uncertain"):
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
            send.assert_called_once()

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
        self.assertFalse(receipt.exists())
        self.assertTrue(receipt.exists(follow_symlinks=False))
        (self.root / "transfer.json").write_bytes(b'{"selected":"original"}\n')
        with patch("research_repo_tools.registry_dispatch.run_command_bytes") as send, self.assertRaisesRegex(ValueError, "requires the original request"):
            benchmarks(config.parse({}, root=self.root), self.target, self.root, {"benchmark-workflow": "benchmark.yml"})
        send.assert_not_called()
        self.assertFalse((self.root / "benchmark-dispatch.json").exists())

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
            patch("research_repo_tools.registry_dispatch.run_command_bytes", return_value=response) as send,
            patch("research_repo_tools.registry_dispatch.api", return_value=run) as read,
        ):
            benchmarks(settings, self.target, self.root, options)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                benchmarks(settings, self.target, self.root, options)
            self.assertIn("/actions/runs/31", output.getvalue())
            read.assert_called_once_with("actions/runs/31", repository=self.target.repository)
            with self.assertRaisesRegex(ValueError, "differs from the selected run"):
                benchmarks(settings, self.target, self.root, options, recover_run=32)
            with patch.dict(run, run_attempt=2), self.assertRaisesRegex(ValueError, "differs from the original"):
                benchmarks(settings, self.target, self.root, options)
            with self.assertRaisesRegex(ValueError, "differs from the original"):
                benchmarks(settings, self.target, self.root, {"benchmark-workflow": "other.yml"})
            transfer.write_bytes(b'{"selected":"different"}\n')
            with self.assertRaisesRegex(ValueError, "uncertain"):
                benchmarks(settings, self.target, self.root, options)
            receipt = self.root / "benchmark-dispatch.run.json"
            transfer.write_bytes(b'{"selected":"original"}\n')
            receipt.write_bytes(json.dumps({"run": 31, "request_sha256": "0" * 64}).encode())
            with self.assertRaisesRegex(ValueError, "differs from the retained request"):
                benchmarks(settings, self.target, self.root, options)
            receipt.unlink()
            with self.assertRaisesRegex(ValueError, "uncertain"):
                benchmarks(settings, self.target, self.root, options)
            self.assertEqual(send.call_count, 1)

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
            patch("research_repo_tools.registry_dispatch.run_command_bytes", side_effect=subprocess.TimeoutExpired("gh", 30)) as send,
            patch("research_repo_tools.registry_dispatch.api", side_effect=lambda endpoint, *, repository: provider.read(endpoint)),
            patch("research_repo_tools.release_validation._download_zip", side_effect=lambda repository, identifier, limit: provider.zip),
        ):
            with self.assertRaisesRegex(ValueError, "requires the original request"):
                benchmarks(settings, self.target, self.root, options, recover_run=101)
            send.assert_not_called()
            with self.assertRaisesRegex(ValueError, "uncertain"):
                benchmarks(settings, self.target, self.root, options)
            request = (self.root / "benchmark-dispatch.json").read_bytes()
            inputs = json.loads(request)["inputs"]
            record = {"run": "101", "attempt": "1", "inputs": inputs}
            provider.retain({"benchmark-dispatch.json": json.dumps({**record, "inputs": {**inputs, "digest": "0" * 64}}).encode()})
            with self.assertRaisesRegex(ValueError, "inputs differ"):
                benchmarks(settings, self.target, self.root, options, recover_run=101)
            self.assertFalse(receipt.exists())
            provider.retain({"benchmark-dispatch.json": json.dumps(record).encode()})
            with patch.object(provider, "history", [provider.run, {**provider.run, "id": 102}]), self.assertRaisesRegex(ValueError, "ambiguous original"):
                benchmarks(settings, self.target, self.root, options, recover_run=101)
            self.assertFalse(receipt.exists())
            journal = self.root / "benchmark-dispatch.json"

            def change_request_during_download(*args):
                journal.write_bytes(request + b"\n")
                return provider.zip

            with (
                patch("research_repo_tools.release_validation._download_zip", side_effect=change_request_during_download),
                self.assertRaisesRegex(ValueError, "request or transfer changed"),
            ):
                benchmarks(settings, self.target, self.root, options, recover_run=101)
            self.assertFalse(receipt.exists())
            journal.write_bytes(request)
            benchmarks(settings, self.target, self.root, options, recover_run=101)
            self.assertEqual(json.loads(receipt.read_bytes()), {"run": 101, "request_sha256": hashlib.sha256(request).hexdigest()})
            benchmarks(settings, self.target, self.root, options)
            send.assert_called_once()

    def test_review_and_publish_require_the_original_successful_benchmark(self):
        from research_repo_tools.process import run_git_command
        from research_repo_tools.release_backup import evidence_directory
        from research_repo_tools.release_receipts import TagPushPolicy

        if os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1":
            self.skipTest("disposable Git mutations disabled")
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
        provider = Provider(TagPushPolicy(REPOSITORY, ".github/workflows/benchmark.yml", "Benchmarks", (("archive", ("Check transfer",)),)), self.target)
        provider.run["event"] = "workflow_dispatch"
        provider.artifact["name"] = "benchmark-dispatch-101-1"
        self.server.release["html_url"] = f"https://github.com/{REPOSITORY}/releases/tag/untagged-test"
        with tarfile.open(self.assets[-1], "w:gz") as archive:
            member = tarfile.TarInfo("evidence/run.json")
            member.size = len(PAYLOAD)
            archive.addfile(member, io.BytesIO(PAYLOAD))
        files = {path.name: path.read_bytes() for path in self.assets}
        self.enterContext(patch("research_repo_tools.release_workflow._collect", return_value=(self.target, files)))
        self.enterContext(patch("research_repo_tools.release_workflow.require_release_checkout"))
        self.enterContext(patch("research_repo_tools.release_assets.require_release_checkout"))
        self.enterContext(patch("research_repo_tools.release_publishing._check_release_source", return_value=commit))
        head = subprocess.CompletedProcess([], 0, commit)
        self.enterContext(patch("research_repo_tools.release_workflow.run_git_command", return_value=head))
        self.enterContext(patch("research_repo_tools.release_publishing.run_git_command", return_value=head))
        self.enterContext(patch("research_repo_tools.release_publishing._api", return_value={"enabled": True}))
        self.enterContext(patch("research_repo_tools.registry_dispatch.check_upload_capacity"))
        self.enterContext(patch("research_repo_tools.release_staging._download", side_effect=self.server.download))
        self.enterContext(patch("research_repo_tools.registry_dispatch.api", side_effect=lambda endpoint, *, repository: provider.read(endpoint)))
        self.enterContext(patch("research_repo_tools.release_validation._download_zip", side_effect=lambda *args: provider.zip))
        self.enterContext(patch("research_repo_tools.common_measurement.run_command_live", side_effect=AssertionError("unexpected benchmark acquisition")))
        dispatch = self.enterContext(patch("research_repo_tools.registry_dispatch.run_command_bytes", side_effect=AssertionError("unexpected redispatch")))

        def workflow(operation, *arguments, error=None):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as stderr:
                status = cli.main(["--root", str(checkout), "release", "workflow", operation, TAG, *arguments])
            self.assertEqual(status, int(error is not None), stderr.getvalue())
            if error is not None:
                self.assertIn(error, stderr.getvalue())
                self.assertTrue(self.server.release["draft"])
                self.assertEqual(self.server.published, 0)

        workflow("stage", "--approve")
        self.assertCountEqual(self.server.payloads.values(), files.values())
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
from unittest.mock import patch
from research_repo_tools import cli
with (
    patch("research_repo_tools.release_workflow.require_release_checkout"),
    patch("research_repo_tools.release_workflow.run_git_command", return_value=subprocess.CompletedProcess([], 0, sys.argv[2])),
    patch("research_repo_tools.registry_dispatch.run_command_bytes", side_effect=subprocess.TimeoutExpired("gh", 30)) as send,
):
    status = cli.main(["--root", sys.argv[1], "release", "workflow", "benchmarks", sys.argv[3]])
    send.assert_called_once()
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
        self.assertEqual(interrupted.returncode, 1, interrupted.stderr)
        self.assertIn("dispatch outcome is uncertain", interrupted.stderr)
        workflow("review", error="uncertain")
        request = json.loads((state / "benchmark-dispatch.json").read_bytes())
        record = {"run": "101", "attempt": "1", "inputs": request["inputs"]}
        provider.retain({"benchmark-dispatch.json": json.dumps(record).encode()})
        workflow("benchmarks", "--recover-run", "101")
        workflow("benchmarks")
        for status, conclusion in (("queued", None), ("in_progress", None), ("completed", "cancelled"), ("completed", "failure")):
            with self.subTest(status=status, conclusion=conclusion), patch.dict(provider.run, status=status, conclusion=conclusion):
                workflow("review", error="has not succeeded")
        with patch.object(provider, "jobs", [*provider.jobs, *provider.jobs]):
            workflow("review", error="ambiguous archive")
        with patch.dict(provider.jobs[0]["steps"][0], conclusion="skipped"):
            workflow("review", error="did not validate required step")
        with patch.dict(provider.run, workflow_id=34):
            workflow("review", error="configured workflow ID")
        with patch.dict(provider.run["head_repository"], full_name="example/other"):
            workflow("review", error="repository differs from the target")
        with patch.object(provider, "artifacts", []):
            workflow("review", error="no unique benchmark-dispatch")
        # The other transfer has exactly the same archive and checksums, on a different draft.
        other = json.loads(request["inputs"]["transfer"])
        other["target"]["release_id"] += 1
        serialized = json.dumps(other)
        other_record = {**record, "inputs": {**request["inputs"], "transfer": serialized, "digest": hashlib.sha256(serialized.encode()).hexdigest()}}
        provider.retain({"benchmark-dispatch.json": json.dumps(other_record).encode()})
        workflow("review", error="inputs differ")
        self.assertFalse((state / "reviewed.sha256").exists())
        self.assertFalse((state / "reviewed-benchmark.json").exists())
        policy.unlink()  # Recovery and review still use the policy in the released commit.
        workflow("benchmarks", "--recover-run", "101")
        provider.retain({"benchmark-dispatch.json": json.dumps(record).encode()})
        workflow("review")
        workflow("review")

        with patch.dict(provider.run, conclusion="failure"):
            workflow("review", error="has not succeeded")
            workflow("publish", "--approve", error="has not succeeded")
        self.assertEqual(self.server.published, 0)

        with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "benchmark publication requires the original reviewed transfer"):
            publish_reviewed_release(config.load(None, checkout), TAG)
        self.assertEqual(self.server.published, 0)

        def cancel_during_download(*args):
            provider.run["conclusion"] = "cancelled"
            return provider.zip

        with patch("research_repo_tools.release_validation._download_zip", side_effect=cancel_during_download):
            workflow("publish", "--approve", error="benchmark run is no longer successful")
        provider.run["conclusion"] = "success"

        # The verifier can change after publication has checked the final draft inventory.
        def invalidate_verifier(*args, **kwargs):
            release = revalidate_release_target(*args, **kwargs)
            provider.run["conclusion"] = "failure"
            return release

        with patch("research_repo_tools.release_publishing.revalidate_release_target", side_effect=invalidate_verifier):
            workflow("publish", "--approve", error="has not succeeded")
        provider.run["conclusion"] = "success"
        with patch.dict(provider.run, run_attempt=2):
            workflow("publish", "--approve", error="differs from the original")
        with patch.dict(provider.jobs[0], id=500):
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

        with patch("research_repo_tools.release_assets.run_command_bytes", side_effect=publish):
            workflow("publish", "--approve")
        self.assertEqual(self.server.published, 1)
        self.assertTrue(self.server.release["immutable"])
        dispatch.assert_not_called()
        self.assertCountEqual(self.server.uploaded, files.values())

    def test_dispatch_can_be_retried_after_restoring_a_missing_github_cli(self):
        from research_repo_tools.process import ExecutableNotFoundError
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        response = subprocess.CompletedProcess([], 0, b'{"workflow_run_id":31}', b"")
        with patch("research_repo_tools.registry_dispatch.run_command_bytes", side_effect=[ExecutableNotFoundError("missing gh"), response]):
            with self.assertRaisesRegex(ExecutableNotFoundError, "missing gh"):
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
            self.assertFalse(self.journal.exists())
            _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
        self.assertEqual(json.loads(self.journal.with_suffix(".run.json").read_bytes())["run"], 31)

    def test_unsent_dispatch_identifies_the_claim_when_cleanup_fails(self):
        from research_repo_tools.process import ExecutableNotFoundError
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        missing = ExecutableNotFoundError("missing gh")
        unlink = Path.unlink

        def refuse_claim_removal(path, *, missing_ok=False):
            if path == self.journal:
                raise PermissionError("claim is locked")
            return unlink(path, missing_ok=missing_ok)

        with (
            patch("research_repo_tools.registry_dispatch.run_command_bytes", side_effect=missing),
            patch.object(Path, "unlink", refuse_claim_removal),
            self.assertRaisesRegex(ValueError, "No workflow request was sent") as raised,
        ):
            _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
        self.assertIs(raised.exception.__cause__, missing)
        self.assertIn(str(self.journal), str(raised.exception))
        self.assertIn("claim is locked", str(raised.exception))
        self.assertEqual(json.loads(self.journal.read_bytes()), {"ref": TAG, "inputs": {"tag": TAG}})
        self.assertFalse(self.journal.with_suffix(".run.json").exists())

    def test_rejected_dispatch_preserves_the_response_status_and_request_for_reconciliation(self):
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        rejection = subprocess.CalledProcessError(1, ["gh", "api"], stderr=b"gh: Bad credentials (HTTP 401)")
        with patch("research_repo_tools.registry_dispatch.run_command_bytes", side_effect=rejection):
            with self.assertRaisesRegex(ValueError, "HTTP 401"):
                _dispatch(settings, self.target, "publish.yml", {"tag": TAG}, self.journal)
        self.assertEqual(json.loads(self.journal.read_bytes()), {"ref": TAG, "inputs": {"tag": TAG}})
        self.assertFalse(self.journal.with_suffix(".run.json").exists())

    def test_oversize_dispatch_stops_before_claiming_the_journal(self):
        from research_repo_tools.registry_dispatch import _dispatch

        settings = config.parse({}, root=self.root)
        inputs: dict[str, str] = {"transfer": "é" * (65_535 - len('{"transfer":""}'))}
        with patch(
            "research_repo_tools.registry_dispatch.run_command_bytes", return_value=subprocess.CompletedProcess([], 0, b'{"workflow_run_id":31}', b"")
        ) as send:
            with self.assertRaisesRegex(ValueError, "65,535-character"):
                _dispatch(settings, self.target, "publish.yml", {"transfer": inputs["transfer"] + "x"}, self.journal)
            self.assertFalse(self.journal.exists())
            send.assert_not_called()
            _dispatch(settings, self.target, "publish.yml", inputs, self.journal)
            posted = send.call_args.kwargs["input"]
            self.assertEqual(json.loads(posted), {"ref": TAG, "inputs": inputs})
            self.assertEqual(self.journal.read_bytes(), posted)

    def test_publish_reuses_only_the_ci_approval_selected_at_draft_review(self):
        from research_repo_tools.release_workflow import _reviewed_ci

        settings = config.parse({}, root=self.root)
        approval = self.root / "approval.json"
        original = b'{"selection": "original"}\n'
        approval.write_bytes(original)
        with patch.dict(os.environ):
            os.environ.pop("RRT_RELEASE_REUSE_EVIDENCE", None)
            parser = cli.parser()
        review = parser.parse_args(["release", "workflow", "review", TAG, "--reuse-evidence", str(approval)])
        publish = parser.parse_args(["release", "workflow", "publish", TAG, "--approve"])
        selected = _reviewed_ci(settings, self.root, review)
        self.assertEqual(selected, original)
        record = self.root / "reviewed-ci.json"
        record.write_bytes(original)
        approval.write_bytes(b'{"selection": "another"}\n')
        self.assertEqual(_reviewed_ci(settings, self.root, publish), original)
        publish.reuse_evidence = approval
        with self.assertRaisesRegex(ValueError, "differs from the selection"):
            _reviewed_ci(settings, self.root, publish)
        self.assertEqual(record.read_bytes(), original)

    def test_independent_dispatch_verifies_the_complete_published_inventory(self):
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
        self.assertEqual(cli.main([*args, digest]), 0)
        with contextlib.redirect_stderr(io.StringIO()) as error:
            self.assertEqual(cli.main([*args, "0" * 64]), 1)
            self.assertIn("trusted transfer", error.getvalue())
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
            with self.subTest(change=change):
                self.server.release = {**published, **change}
                with self.assertRaises(ValueError):
                    release_staging.verify_published_inventory(self.root, self.target, transfer, transfer_sha256=digest)
        self.server.release = published
        self.server.commit = "d" * 40
        with self.assertRaisesRegex(ValueError, "remote release tag commit"):
            release_staging.verify_published_inventory(self.root, self.target, transfer, transfer_sha256=digest)
        for call in self.server.calls:
            self.assertIn(call[:-1], (["api"], ["api", "--paginate", "--slurp"]))
            self.assertTrue(call[-1].startswith(f"repos/{REPOSITORY}/"))

    def test_batch_rejects_nonportable_names_before_opening_files_or_contacting_github(self):
        for name in ("report.", "CON.txt"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "normalized repository-relative path"):
                self.stage((self.root / name,))
        self.assertEqual(self.server.calls, [])
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.destination.exists())

    def test_batch_rejects_aliased_checkout_outputs_before_effects(self):
        checkout = self.root / "checkout"
        checkout.mkdir()
        sentinel = checkout / "retained.bin"
        sentinel.write_bytes(PAYLOAD)
        alias = self.root / "CHECKOUT"
        native = alias.exists()
        if native:
            self.assertTrue(alias.samefile(checkout))
        else:
            alias.mkdir()
        samefile = Path.samefile

        def identity(path, other):
            return (path == alias and Path(other) == checkout) or samefile(path, other)

        with contextlib.nullcontext() if native else patch.object(Path, "samefile", identity):
            for journal, destination in ((alias / "journal.json", self.destination), (self.journal, alias / "transfer.json")):
                with self.subTest(journal=journal, destination=destination), self.assertRaisesRegex(ValueError, "outside the observed source checkout"):
                    stage_release_assets(self.root, self.target, self.assets, journal=journal, destination=destination, approve=True, checkout=checkout)
                self.assertFalse(journal.exists() or destination.exists())
        self.assertEqual(sentinel.read_bytes(), PAYLOAD)
        self.assertEqual([asset.read_bytes() for asset in self.assets], [PAYLOAD + bytes([index]) for index in range(3)])
        self.assertEqual(self.server.calls, [])

    def test_batch_checks_dependencies_twice_for_one_or_several_assets_and_retries_exact_bytes(self):
        from research_repo_tools.dependency_provenance import check_release_dependencies

        for count in (1, 3):
            with self.subTest(count=count):
                self.journal.unlink(missing_ok=True)
                self.destination.unlink(missing_ok=True)
                self.server.release["assets"] = []
                self.server.uploaded = []
                with patch("research_repo_tools.dependency_provenance.check_release_dependencies", wraps=check_release_dependencies) as checks:
                    receipt = self.stage(self.assets[:count])
                self.assertEqual(checks.call_count, 2)
                self.assertEqual(self.server.uploaded, [p.read_bytes() for p in self.assets[:count]])
                self.assertEqual(self.journal.read_bytes(), receipt)
                self.assertEqual(self.destination.read_bytes(), receipt)
                self.assertEqual(json.loads(receipt)["state"], "complete")
                identifiers = {a["name"]: a["id"] for a in self.server.release["assets"]}
                self.assertEqual(self.stage(self.assets[:count]), receipt)
                self.assertEqual(len(self.server.uploaded), count)
                self.assertEqual({a["name"]: a["id"] for a in self.server.release["assets"]}, identifiers)
                self.assertEqual(self.server.published, 0)

    def test_interruption_after_each_upload_resumes_original_ids_without_duplicate_effects(self):
        for count in (1, 2, 3):
            with self.subTest(count=count):
                self.journal.unlink(missing_ok=True)
                self.destination.unlink(missing_ok=True)
                self.server.release["assets"] = []
                self.server.uploaded = []
                self.server.fail_after_upload = count
                with self.assertRaisesRegex(ValueError, "repeat release assets stage"):
                    self.stage()
                self.assertTrue(self.journal.is_file())
                self.assertFalse(self.destination.exists())
                original = {a["name"]: a["id"] for a in self.server.release["assets"]}
                self.server.fail_after_upload = None
                receipt = json.loads(self.stage())
                self.assertEqual(len(self.server.uploaded), 3)
                self.assertTrue(original.items() <= {name: a["id"] for name, a in receipt["assets"].items()}.items())
                self.assertEqual(len(receipt["assets"]), 3)
                self.assertEqual(self.server.published, 0)

    def test_batch_input_read_volume_is_linear_in_selected_bytes(self):
        read = release_staging._read
        for count in (1, 3):
            with self.subTest(count=count):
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

                with patch.object(release_staging, "_read", side_effect=counted):
                    receipt = self.stage(selected)
                expected = [path.read_bytes() for path in selected]
                self.assertEqual(self.server.uploaded, expected)
                self.assertLessEqual(sum(observed), 7 * sum(map(len, expected)))
                self.assertEqual(self.destination.read_bytes(), receipt)

    def test_changed_active_input_after_live_observation_blocks_upload(self):
        upload = release_staging._upload_asset

        def changed():
            self.assets[0].write_bytes(b"changed before POST")

        def armed(*args, **kwargs):
            self.server.on_read = changed
            return upload(*args, **kwargs)

        with patch.object(release_staging, "_upload_asset", side_effect=armed), self.assertRaisesRegex(ValueError, "asset input changed"):
            self.stage()
        self.assertEqual(self.server.uploaded, [])
        self.assertFalse(self.destination.exists())
        self.assertEqual(json.loads(self.journal.read_bytes())["assets"], {})

    def test_changed_next_input_stops_its_upload_and_original_bytes_allow_resume(self):
        original = self.assets[1].read_bytes()

        def changed():
            self.assets[1].write_bytes(b"changed next input")

        self.server.on_upload = changed
        with self.assertRaisesRegex(ValueError, "asset input changed"):
            self.stage()
        self.assertEqual(self.server.uploaded, [self.assets[0].read_bytes()])
        self.assertFalse(self.destination.exists())
        original_id = self.server.release["assets"][0]["id"]
        self.assets[1].write_bytes(original)
        self.server.on_upload = lambda: None
        self.stage()
        self.assertEqual(len(self.server.uploaded), 3)
        self.assertEqual(self.server.release["assets"][0]["id"], original_id)

    def test_journal_change_during_active_input_comparison_blocks_upload(self):
        read = release_staging._read

        def changed(path, limit):
            payload = read(path, limit)
            if path == self.assets[0] and self.journal.exists():
                self.journal.write_bytes(b"concurrent journal")
            return payload

        with patch.object(release_staging, "_read", side_effect=changed), self.assertRaisesRegex(ValueError, "journal changed concurrently"):
            self.stage()
        self.assertEqual(self.server.uploaded, [])
        self.assertEqual(self.journal.read_bytes(), b"concurrent journal")
        self.assertFalse(self.destination.exists())

    def test_full_input_comparisons_guard_initial_intent_and_final_retention(self):
        from research_repo_tools.dependency_provenance import check_release_dependencies

        original = self.assets[-1].read_bytes()
        for boundary in (1, 2):
            with self.subTest(boundary=boundary):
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

                with patch("research_repo_tools.dependency_provenance.check_release_dependencies", side_effect=check):
                    with self.assertRaisesRegex(ValueError, "asset input changed"):
                        self.stage()
                self.assertEqual(len(self.server.uploaded), 0 if boundary == 1 else 3)
                self.assertFalse(self.destination.exists())
                if boundary == 1:
                    self.assertFalse(self.journal.exists())
                else:
                    self.assertEqual(json.loads(self.journal.read_bytes())["state"], "staging")
                self.assets[-1].write_bytes(original)

    def test_replaced_asset_changed_input_and_conflicting_receipt_stop_without_effects(self):
        self.server.fail_after_upload = 2
        with self.assertRaises(ValueError):
            self.stage()
        original = self.journal.read_bytes()
        self.server.fail_after_upload = None
        self.server.release["assets"][0]["id"] = 900
        with self.assertRaisesRegex(ValueError, "asset ID was replaced"):
            self.stage()
        self.server.release["assets"][0]["id"] = 100
        before = self.assets[0].read_bytes()
        self.assets[0].write_bytes(before + b"changed")
        with self.assertRaisesRegex(ValueError, "original target or input bytes"):
            self.stage()
        self.assets[0].write_bytes(before)
        damaged = json.loads(original)
        damaged["target"]["release_id"] = 9.0
        from research_repo_tools.evidence import deterministic_json

        self.journal.write_bytes(deterministic_json(damaged))
        with self.assertRaisesRegex(ValueError, "original target or input bytes"):
            self.stage()
        self.journal.write_bytes(original)
        self.destination.write_bytes(b"conflicting transfer")
        with self.assertRaisesRegex(ValueError, "existing transfer"):
            self.stage()
        self.assertEqual(len(self.server.uploaded), 2)
        self.assertEqual(self.journal.read_bytes(), original)
        self.assertEqual(self.destination.read_bytes(), b"conflicting transfer")

    def test_local_dependency_drift_stops_uploads_and_original_bytes_allow_resume(self):
        manifest = self.root / "pyproject.toml"
        original = b'[project]\nname="fixture"\nversion="1.0.0"\n'
        manifest.write_bytes(original)

        def changed():
            manifest.write_bytes(original + b"# drift\n")

        self.server.on_upload = changed
        with self.assertRaisesRegex(ValueError, "interrupted"):
            self.stage()
        self.assertEqual(len(self.server.uploaded), 1)
        with self.assertRaisesRegex(ValueError, "local inputs or installed runtime changed"):
            self.stage()
        self.assertEqual(len(self.server.uploaded), 1)
        self.assertFalse(self.destination.exists())
        manifest.write_bytes(original)
        self.server.on_upload = lambda: None
        self.stage()
        self.assertEqual(len(self.server.uploaded), 3)

    def test_final_fresh_failure_preserves_progress_and_no_transfer(self):
        from research_repo_tools.dependency_provenance import check_release_dependencies

        calls = []

        def dependencies(*args, **kwargs):
            calls.append(None)
            if len(calls) == 2:
                raise ValueError("registry release yanked")
            return check_release_dependencies(*args, **kwargs)

        with patch("research_repo_tools.dependency_provenance.check_release_dependencies", side_effect=dependencies), self.assertRaises(ValueError):
            self.stage()
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.server.uploaded), 3)
        self.assertEqual(len(json.loads(self.journal.read_bytes())["assets"]), 3)
        self.assertFalse(self.destination.exists())
        self.stage()
        self.assertEqual(len(self.server.uploaded), 3)

    def test_batch_registry_requests_are_bounded_and_fresh_yank_blocks_transfer(self):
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
            self.assertEqual(url, "https://crates.io/api/v1/crates/upstream/1.2.3")
            return json.dumps({"version": {"crate": "upstream", "num": "1.2.3", "yanked": yank, "checksum": digest, "crate_size": len(payload)}}).encode()

        with (
            patch("research_repo_tools.dependency_sources.HttpSourceProvider.read", side_effect=read),
            patch("research_repo_tools.dependency_graphs._resolve_cargo", return_value=Path(sys.executable)),
            patch("research_repo_tools.process.run_command", return_value=subprocess.CompletedProcess([], 0, json.dumps(metadata), "")),
        ):
            for count in (1, 3):
                with self.subTest(count=count):
                    self.journal.unlink(missing_ok=True)
                    self.destination.unlink(missing_ok=True)
                    self.server.release["assets"] = []
                    self.server.uploaded = []
                    calls.clear()
                    self.stage(self.assets[:count])
                    self.assertEqual(len(calls), 4)  # Two metadata + two verified archives, independent of asset count.
            self.journal.unlink()
            self.destination.unlink()
            self.server.release["assets"] = []
            self.server.uploaded = []

            def uploaded():
                nonlocal yank
                yank = True

            self.server.on_upload = uploaded
            with self.assertRaises(ValueError) as failure:
                self.stage()
            self.assertIn("yanked", str(failure.exception.__cause__))
            self.assertEqual(len(self.server.uploaded), 3)
            self.assertFalse(self.destination.exists())
            self.assertEqual(len(json.loads(self.journal.read_bytes())["assets"]), 3)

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
            self.assertEqual(cli.main(args), 0)
        events = [json.loads(line) for line in progress.getvalue().splitlines()]
        self.assertEqual(sum(e["event"] == "verified" and e["phase"] == "asset" for e in events), 3)
        self.assertTrue(all(e["schema"] == "research-repo-tools/dependency-progress/v1" for e in events))
        self.assertTrue(self.destination.is_file())
        self.assertEqual(self.server.published, 0)


class TestReleaseTargetConsumer(unittest.TestCase):
    def test_cli_rejects_a_checker_inside_a_checkout_alias(self):
        root = self.root.resolve()
        checkout = root / "observed"
        checkout.mkdir()
        checker = checkout / "checker.py"
        checker.write_bytes(b"# inert checker identity\n")
        alias = root / "OBSERVED"
        native = alias.exists()
        if native:
            self.assertTrue(alias.samefile(checkout))
        else:
            alias.mkdir()
        samefile = Path.samefile

        def identity(path, other):
            return (path == alias and Path(other) == checkout) or samefile(path, other)

        (root / "assets.toml").write_bytes(b'schema=1\nrepository="example/project"\nexpected-title="tag"\n')
        target = root / "captured.json"
        target.write_bytes(serialize_release_target(ReleaseTarget(REPOSITORY, TAG, 9, SHA, TAG)))
        output, journal = root / "output.json", root / "journal.json"
        assertions = ["assets.toml", "--checkout", str(checkout), "--commit", SHA, "--tag", TAG, "--output", str(output)]
        with (
            contextlib.nullcontext() if native else patch.object(Path, "samefile", identity),
            patch("research_repo_tools.release_interfaces.__file__", str(alias / checker.name)),
            patch("research_repo_tools.dependency_provenance.check_release_dependencies"),
            patch("research_repo_tools.release_interfaces.resolve_revision", side_effect=AssertionError("checkout must not be inspected")),
        ):
            for operation, extra in (
                ("preflight", []),
                ("stage", ["--target", str(target), "--asset", str(self.asset), "--journal", str(journal), "--approve"]),
            ):
                errors = io.StringIO()
                with self.subTest(operation=operation), contextlib.redirect_stderr(errors):
                    self.assertEqual(cli.main(["--root", str(root), "release", "assets", operation, *assertions, *extra]), 1)
                self.assertIn("trusted installed runtime outside", errors.getvalue())
                self.assertFalse(output.exists() or journal.exists())
        self.assertEqual(checker.read_bytes(), b"# inert checker identity\n")
        self.assertEqual(self.asset.read_bytes(), PAYLOAD)
        self.assertEqual(self.server.calls, [])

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
            patch("research_repo_tools.release_interfaces.resolve_revision", return_value=SHA),
            patch("research_repo_tools.release_interfaces.require_release_checkout") as observed,
            patch("research_repo_tools.release_assets.require_release_checkout"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main([*common, "preflight", *assertions, "--output", destination.name, "--github-output", output.name]), 0)
            self.assertGreater(observed.call_count, 0)
            target = parse_release_target(destination.read_bytes())
            self.assertEqual((target.repository, target.tag, target.commit, target.release_id), (REPOSITORY, TAG, SHA, 9))
            self.assertIn(f"commit={SHA}\n".encode(), output.read_bytes())
            upload = [*common, "upload", *assertions, "--target", destination.name, "--asset", self.asset.name, "--approve"]
            self.assertEqual(cli.main(upload), 0)
            self.assertEqual(cli.main(upload), 0)  # Identical-byte retry is deliberate.
            self.server.commit = "c" * 40
            before = len(self.server.calls)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(upload), 1)
            self.assertFalse(any("POST" in call or "PATCH" in call for call in self.server.calls[before:]))
        self.assertEqual(list(caller.iterdir()), [])

    @override
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="release target café ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.asset = self.root / "baseline.tar.gz"
        self.asset.write_bytes(PAYLOAD)
        self.server = GitHubFixture()
        self.download_transport = release_assets._download
        self.enterContext(patch("research_repo_tools.release_assets.run_command_bytes", side_effect=self.server.run))
        self.enterContext(patch("research_repo_tools.release_assets._download", side_effect=self.server.download))

    def target(self):
        return preflight_release_target(self.root, REPOSITORY, TAG, SHA, expected_title=TAG)

    def upload(self, target=None, *, publish=True):
        publish_release_asset(self.root, REPOSITORY, TAG, self.asset, target=target or self.target(), publish=publish)

    def test_observed_checkout_drift_prevents_upload_or_publication(self):
        target = self.target()
        for phase in ("before-upload", "after-download"):
            with self.subTest(phase=phase):
                self.server.release["assets"] = []
                self.server.uploaded = []
                state = {"commit": "b" * 40 if phase == "before-upload" else SHA}

                def observe(command, args, **kwargs):
                    if Path(command).name.lower() not in {"git", "git.exe"}:
                        return self.server.run(command, args, **kwargs)
                    self.assertEqual(kwargs["cwd"], self.root / "source")
                    output = b"H tracked\0" if "ls-files" in args or "submodule" in args else b"" if "status" in args else state["commit"].encode()
                    return subprocess.CompletedProcess(args, 0, output, b"")

                def changed():
                    state["commit"] = "b" * 40

                self.server.on_download = changed
                with (
                    patch("research_repo_tools.release_assets.run_command_bytes", observe),
                ):
                    with self.assertRaisesRegex(ValueError, "observed release checkout"):
                        publish_release_asset(self.root, REPOSITORY, TAG, self.asset, target=target, checkout=self.root / "source", publish=True)
                self.assertEqual(self.server.published, 0)
                self.assertEqual(len(self.server.uploaded), 0 if phase == "before-upload" else 1)

    def test_preflight_lightweight_and_annotated_tags_roundtrip(self):
        for annotated in (False, True):
            with self.subTest(annotated=annotated):
                self.server.annotation = annotated
                target = self.target()
                self.assertEqual(target, ReleaseTarget(REPOSITORY, TAG, 9, SHA, TAG))
                payload = serialize_release_target(target)
                self.assertTrue(payload.endswith(b"\n"))
                self.assertNotIn(b"\r", payload)
                self.assertEqual(parse_release_target(payload), target)
                self.assertEqual(revalidate_release_target(self.root, target).identifier, 9)
        self.assertFalse(self.server.uploaded)
        self.assertEqual(self.server.published, 0)

    def test_target_rejects_invalid_identity_and_ambiguous_json(self):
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
            with self.subTest(field=field, value=value):
                with self.assertRaises(ValueError):
                    parse_release_target(json.dumps({**valid, field: value}).encode())
        for field in valid:
            with self.subTest(missing=field), self.assertRaises(ValueError):
                parse_release_target(json.dumps({key: value for key, value in valid.items() if key != field}).encode())
        for payload in [b'{"release_id":9,"release_id":10}', b"{}\xff", b'{"x":NaN}', b"[]"]:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                parse_release_target(payload)
        for identifier in [True, 0, -1]:
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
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
        self.assertEqual(serialize_release_target(target), payload)
        self.assertEqual(parse_release_target(payload), target)

    def test_target_rejects_unicode_line_separators_before_api_access(self):
        for separator in ("\u0085", "\u2028", "\u2029"):
            title = "first" + separator + "second"
            with self.subTest(separator=separator):
                with self.assertRaisesRegex(ValueError, "single line"):
                    ReleaseTarget(REPOSITORY, TAG, 9, SHA, title)
                value = {
                    "schema": "research-repo-tools/release-target/v1",
                    "repository": REPOSITORY,
                    "tag": TAG,
                    "release_id": 9,
                    "commit": SHA,
                    "expected_title": title,
                }
                with self.assertRaisesRegex(ValueError, "single line"):
                    parse_release_target(json.dumps(value).encode("utf-8"))
                with self.assertRaisesRegex(ValueError, "single line"):
                    preflight_release_target(self.root, REPOSITORY, TAG, SHA, expected_title=title)
        self.assertFalse(self.server.calls)

    def test_download_preserves_real_child_bytes_and_rejects_translation(self):
        self.server.release["draft"] = False
        self.server.release["assets"] = [self.server.asset()]
        destination = self.root / "download café.tar.gz"
        popen = subprocess.Popen
        for emitted in (PAYLOAD, PAYLOAD.replace(b"\r\n", b"\n")):
            with self.subTest(emitted=emitted):
                destination.write_bytes(b"prior artifact")
                program = f"import sys; sys.stdout.buffer.write({emitted!r})"
                with (
                    patch("research_repo_tools.release_assets._download", self.download_transport),
                    patch("research_repo_tools.release_assets.resolve_executable", return_value=Path(sys.executable)),
                    patch(
                        "research_repo_tools.release_assets.subprocess.Popen",
                        side_effect=lambda command, **kwargs: popen([sys.executable, "-c", program], **kwargs),
                    ),
                ):
                    if emitted == PAYLOAD:
                        download_release_asset(self.root, REPOSITORY, TAG, "baseline.tar.gz", destination)
                        self.assertEqual(destination.read_bytes(), PAYLOAD)
                    else:
                        with self.assertRaisesRegex(ValueError, "size differs"):
                            download_release_asset(self.root, REPOSITORY, TAG, "baseline.tar.gz", destination)
                        self.assertEqual(destination.read_bytes(), b"prior artifact")
        self.assertFalse(self.server.uploaded)
        self.assertEqual(self.server.published, 0)

    def test_repository_url_identity_accepts_case_only_spelling_differences(self):
        self.server.release["url"] = self.server.release["url"].replace(REPOSITORY, REPOSITORY.upper())
        self.upload(self.target())
        self.assertEqual(self.server.published, 1)

    def test_preflight_rejects_missing_duplicate_and_wrong_tag_refs(self):
        for releases in [[], [[]], [[self.server.release], [self.server.release]], {}, [[False]]]:
            with self.subTest(releases=releases):
                self.server.releases = releases
                with self.assertRaises(ValueError):
                    self.target()
        self.server.releases = None
        self.server.ref = f"refs/heads/{TAG}"
        with self.assertRaisesRegex(ValueError, "tag is missing or differs"):
            self.target()
        self.server.ref = f"refs/tags/{TAG}"
        self.server.commit = "b" * 40
        with self.assertRaisesRegex(ValueError, "commit differs"):
            self.target()

    def test_replaced_id_and_lifecycle_or_title_drift_prevent_upload(self):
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
            with self.subTest(field=field):
                self.server.release = {**original, field: value}
                with self.assertRaises(ValueError):
                    self.upload(target)
                self.assertFalse(self.server.uploaded)
                self.assertEqual(self.server.published, 0)

    def test_malformed_and_cyclic_tag_objects_reject_preflight(self):
        for obj in [{}, {"type": "tree", "sha": SHA}, {"type": "commit", "sha": "bad"}, False]:
            with self.subTest(obj=obj):
                self.server.ref_object = obj
                with self.assertRaises(ValueError):
                    self.target()
        self.server.ref_object = None
        self.server.annotation = True
        for obj in [
            {"sha": "c" * 40, "object": {"type": "commit", "sha": SHA}},
            {"sha": "b" * 40, "object": {"type": "tag", "sha": "b" * 40}},
            {"sha": "b" * 40, "object": None},
        ]:
            with self.subTest(obj=obj):
                self.server.annotation_object = obj
                with self.assertRaises(ValueError):
                    self.target()
        self.assertEqual(self.server.published, 0)

    def test_annotated_tag_depth_limit_has_an_acyclic_boundary(self):
        for depth in (4, 5):
            with self.subTest(depth=depth):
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
                    self.assertEqual(self.target(), ReleaseTarget(REPOSITORY, TAG, 9, SHA, TAG))
                else:
                    with self.assertRaisesRegex(ValueError, "bounded commit identity"):
                        self.target()
                annotation_requests = [args for args in self.server.calls if args[-1].startswith(f"repos/{REPOSITORY}/git/tags/")]
                self.assertEqual(len(annotation_requests), depth)
                self.assertFalse(self.server.uploaded)
                self.assertEqual(self.server.published, 0)

    def test_invalid_post_upload_metadata_retains_attachment_without_publication(self):
        target = self.target()
        for field, value in [("digest", None), ("digest", "sha256:" + "0" * 64), ("size", 1), ("state", "starter")]:
            with self.subTest(field=field):
                self.server.release["assets"] = []
                self.server.on_upload = lambda: self.server.release["assets"][0].update({field: value})
                with self.assertRaises(ValueError):
                    self.upload(target)
                self.assertEqual(len(self.server.release["assets"]), 1)
                self.assertTrue(self.server.release["draft"])
                self.assertEqual(self.server.published, 0)

    def test_moved_tag_before_during_upload_and_download_never_publishes(self):
        target = self.target()
        for phase in ("before", "upload", "download"):
            with self.subTest(phase=phase):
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
                with self.assertRaisesRegex(ValueError, "commit differs"):
                    self.upload(target)
                self.assertEqual(len(self.server.uploaded) - count, int(phase != "before"))
                self.assertEqual(self.server.published, 0)

    def test_lifecycle_title_and_asset_drift_after_attachment_never_publish(self):
        target = self.target()
        original = copy.deepcopy(self.server.release)
        for field, value in [("id", 10), ("name", "renamed"), ("draft", False), ("immutable", True), ("prerelease", True)]:
            with self.subTest(field=field):
                self.server.release = copy.deepcopy(original)
                self.server.on_download = lambda: self.server.release.update({field: value})
                with self.assertRaises(ValueError):
                    self.upload(target)
                self.assertEqual(self.server.published, 0)
        self.server.release = copy.deepcopy(original)
        self.server.on_download = lambda: self.server.release["assets"][0].update(id=11)
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.upload(target)
        self.assertEqual(self.server.published, 0)

    def test_upload_retry_checks_metadata_and_exact_bytes_and_publishes_last(self):
        target = self.target()
        self.upload(target, publish=False)
        self.assertEqual(self.server.uploaded, [PAYLOAD])
        self.assertEqual(self.server.published, 0)
        self.upload(target)
        self.assertEqual(self.server.uploaded, [PAYLOAD])
        self.assertEqual(self.server.published, 1)
        self.assertEqual(self.asset.read_bytes(), PAYLOAD)
        # An ordinary retry after publication requires inspection, never a new PATCH.
        with self.assertRaises(ValueError):
            self.upload(target)
        self.assertEqual(self.server.published, 1)

    def test_old_signature_captures_one_invocation_target(self):
        publish_release_asset(self.root, REPOSITORY, TAG[1:], self.asset)
        self.assertEqual(self.server.uploaded, [PAYLOAD])
        self.assertEqual(self.server.published, 0)

    def test_missing_conflicting_incomplete_duplicate_and_malformed_assets(self):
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
            with self.subTest(field=field, value=value):
                self.server.release["assets"] = [{**self.server.asset(), field: value}]
                with self.assertRaises(ValueError):
                    self.upload(target)
                self.assertFalse(self.server.uploaded)
                self.assertEqual(self.server.published, 0)
        self.server.release["assets"] = []
        for pages in [[self.server.asset()], [[self.server.asset()], [self.server.asset()]], [[]], [False]]:
            with self.subTest(pages=pages):
                self.server.asset_pages = pages
                if pages == [[]]:
                    self.server.on_upload = lambda: None
                with self.assertRaises(ValueError):
                    self.upload(target)
                self.assertEqual(self.server.published, 0)
        self.server.asset_pages = None
        self.server.release["assets"] = [self.server.asset()]
        self.server.downloaded = b"different"
        with self.assertRaisesRegex(ValueError, "downloaded release asset differs"):
            self.upload(target)
        self.assertEqual(self.server.published, 0)

    def test_upload_failure_preserves_draft_and_does_not_publish(self):
        target = self.target()
        self.server.upload_error = subprocess.CalledProcessError(1, ["gh", "api"])
        with self.assertRaises(subprocess.CalledProcessError):
            self.upload(target)
        self.assertTrue(self.server.release["draft"])
        self.assertEqual(self.server.published, 0)

    def test_publication_invalid_or_unavailable_response_reports_unknown_once(self):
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
            with self.subTest(response=response):
                self.server.release["draft"] = True
                self.server.release["assets"] = [self.server.asset()]
                self.server.publication_response = response
                count = self.server.published
                with self.assertRaisesRegex(ReleasePublicationUnknownError, "outcome unknown.*inspect"):
                    self.upload(target)
                self.assertEqual(self.server.published, count + 1)
                self.assertFalse(self.server.uploaded)
                self.assertFalse(any("DELETE" in call for call in self.server.calls))

    def test_successful_publication_may_make_release_immutable(self):
        target = self.target()
        self.server.publication_response = {**self.server.release, "draft": False, "immutable": True, "assets": [self.server.asset()]}
        self.upload(target)
        self.assertEqual(self.server.published, 1)

    def test_reviewed_publication_shares_target_and_response_validation(self):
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
            patch("research_repo_tools.release_publishing._check_release_source", return_value=SHA),
            patch("research_repo_tools.release_publishing.lookup_release", return_value=draft),
            patch("research_repo_tools.release_publishing.run_git_command", return_value=subprocess.CompletedProcess([], 0, SHA, "")),
            patch("research_repo_tools.release_workflow._released_workflow_policy", return_value=None),
        ):
            publish_reviewed_release(settings, TAG)
            self.assertEqual(self.server.published, 1)
            for response in [{}, {**self.server.release, "assets": []}]:
                with self.subTest(response=response):
                    self.server.release["draft"] = True
                    self.server.publication_response = response
                    with self.assertRaises(ReleasePublicationUnknownError):
                        publish_reviewed_release(settings, TAG)
            self.server.release["draft"] = True
            self.server.commit = "c" * 40
            count = self.server.published
            with self.assertRaisesRegex(ValueError, "commit differs"):
                publish_reviewed_release(settings, TAG)
            self.assertEqual(self.server.published, count)

    def test_cli_preflight_failure_preserves_output_and_unknown_publication_is_an_error(self):
        target_path = self.root / "target.json"
        target_path.write_bytes(serialize_release_target(self.target()))
        original = target_path.read_bytes()
        self.server.commit = "c" * 40
        args = ["--root", str(self.root), "performance", "release-draft", REPOSITORY, TAG, "--commit", SHA, "--output", str(target_path)]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(args), 1)
        self.assertEqual(target_path.read_bytes(), original)
        self.server.commit = SHA
        self.server.publication_response = {}
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(
                cli.main(
                    ["--root", str(self.root), "performance", "release-upload", REPOSITORY, TAG, str(self.asset), "--target", str(target_path), "--publish"]
                ),
                1,
            )
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("publication outcome unknown", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertEqual(self.server.published, 1)

    def test_cli_target_file_stdout_validation_and_explicit_publication(self):
        settings = config.parse({}, root=self.root)
        target_path = self.root / "target.json"
        args = ["performance", "release-draft", REPOSITORY, TAG, "--commit", SHA, "--expected-title", TAG]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.run(cli.parser().parse_args(args), settings), 0)
        self.assertEqual(parse_release_target(output.getvalue().encode()), self.target())
        self.assertEqual(cli.run(cli.parser().parse_args([*args, "--output", str(target_path)]), settings), 0)
        upload = ["performance", "release-upload", REPOSITORY, TAG, str(self.asset), "--target", str(target_path)]
        self.assertEqual(cli.run(cli.parser().parse_args(upload), settings), 0)
        self.assertEqual(self.server.published, 0)
        self.assertEqual(cli.run(cli.parser().parse_args([*upload, "--publish"]), settings), 0)
        self.assertEqual(self.server.published, 1)
        target_path.write_bytes(b'{"release_id":9,"release_id":10}')
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(cli.main(["--root", str(self.root), *upload, "--publish"]), 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("duplicate JSON field", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertEqual(self.server.published, 1)

    def test_cli_explicit_empty_values_never_downgrade_release_binding(self):
        for value in ("", " "):
            for action, extra, diagnostic in [
                ("release-draft", ["--commit", value], "full lowercase GitHub commit SHA"),
                ("release-draft", ["--commit", SHA, "--output", value], "--output must be a nonempty path"),
                ("release-upload", [str(self.asset), "--target", value, "--publish"], "--target must be a nonempty path"),
            ]:
                with self.subTest(value=value, action=action, extra=extra):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        status = cli.main(["--root", str(self.root), "performance", action, REPOSITORY, TAG, *extra])
                    self.assertEqual(status, 1)
                    self.assertEqual(stdout.getvalue(), "")
                    self.assertIn(diagnostic, stderr.getvalue())
                    self.assertNotIn("Traceback", stderr.getvalue())
                    self.assertFalse(self.server.calls)
                    self.assertFalse(self.server.uploaded)
                    self.assertEqual(self.server.published, 0)
                    self.assertEqual(self.asset.read_bytes(), PAYLOAD)

    def test_mismatched_handoff_and_invalid_assertions_fail_before_api(self):
        target = ReleaseTarget("other/repo", TAG, 9, SHA)
        with self.assertRaisesRegex(ValueError, "repository/tag differ"):
            self.upload(target)
        for tag, commit in [("1.2.3", SHA), (TAG, "bad")]:
            with self.subTest(tag=tag, commit=commit), self.assertRaises(ValueError):
                preflight_release_target(self.root, REPOSITORY, tag, commit)
        self.assertFalse(self.server.calls)


if __name__ == "__main__":
    unittest.main()
