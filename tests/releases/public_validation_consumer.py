"""Installed generic release-validation API, independent of registry/upload policy."""

import contextlib
import copy
import hashlib
import io
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from research_repo_tools import files
from research_repo_tools.release_validation import (
    ArtifactBackup,
    ValidationPolicy,
    api,
    artifact_identity,
    download_artifact,
    gh,
    select_main_run,
    validate_jobs,
    validate_run,
)

COMMIT = "a" * 40
POLICY = ValidationPolicy("example/package", ".github/workflows/package.yml", "Package", (("build", ("Build",)), ("native", ("Install wheel and sdist",))))
WORKFLOW = {"id": 13, "name": "Package", "path": POLICY.workflow, "state": "active"}


def run():
    return {
        "id": 123,
        "run_attempt": 2,
        "name": "Package",
        "path": POLICY.workflow,
        "workflow_id": 13,
        "head_sha": COMMIT,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "repository": {"id": 7, "full_name": POLICY.repository},
        "head_repository": {"id": 7, "full_name": POLICY.repository},
    }


class TestValidationConsumer(unittest.TestCase):
    def test_malformed_artifact_detail_has_a_provider_diagnostic(self):
        for detail in (None, [], "unavailable"):
            with self.subTest(detail=detail), self.assertRaisesRegex(ValueError, "artifact must be a JSON object"):
                artifact_identity(detail, run(), "native-validation")

    def test_wait_rejects_malformed_status_before_sleeping(self):
        for status in (None, "", "unknown", "success", [], {}):
            with self.subTest(status=status):
                candidate = {**run(), "status": status, "conclusion": None}

                def read(endpoint):
                    return WORKFLOW if endpoint == "actions/workflows/package.yml" else {"workflow_runs": [candidate]}

                with self.assertRaisesRegex(ValueError, "invalid validation run status"):
                    select_main_run(POLICY, COMMIT, read, sleep=lambda _: self.fail("malformed status must not wait"))

    def test_wait_accepts_supported_pending_states_and_budget_endpoints(self):
        for status in ("queued", "in_progress", "waiting", "requested", "pending"):
            with self.subTest(status=status):
                candidate = {**run(), "status": status, "conclusion": None}
                waits = []

                def read(endpoint):
                    return WORKFLOW if endpoint == "actions/workflows/package.yml" else {"workflow_runs": [candidate]}

                def sleep(seconds):
                    waits.append(seconds)
                    candidate.update(status="completed", conclusion="success")

                self.assertEqual(select_main_run(POLICY, COMMIT, read, attempts=721, interval=30, sleep=sleep), run())
                self.assertEqual(waits, [30])
                self.assertEqual(select_main_run(POLICY, COMMIT, read, attempts=1, interval=0, sleep=sleep), run())
                self.assertEqual(waits, [30])

    def test_wait_rejects_invalid_budgets_before_provider_reads(self):
        # Deliberately untyped boundary values exercise runtime rejection too.
        budgets = ((0, 30), (722, 30), (True, 30), (1.5, 30), (1, -1), (1, 31), (1, True), (1, 0.5))
        for attempts, interval in budgets:
            with self.subTest(attempts=attempts, interval=interval), self.assertRaisesRegex(ValueError, "wait requires"):
                select_main_run(
                    POLICY,
                    COMMIT,
                    lambda _: self.fail("invalid budget must not query the provider"),
                    attempts=cast(Any, attempts),
                    interval=cast(Any, interval),
                )

    def test_default_wait_accepts_a_long_running_exact_main_validation(self):
        elapsed = 0
        candidate = {**run(), "status": "in_progress", "conclusion": None}

        def read(endpoint):
            return WORKFLOW if endpoint == "actions/workflows/package.yml" else {"workflow_runs": [candidate]}

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds
            # A complete build/native/signing path can exceed an hour.
            if elapsed >= 95 * 60:
                candidate.update(status="completed", conclusion="success")

        selected = select_main_run(POLICY, COMMIT, read, sleep=sleep)
        self.assertEqual((selected["id"], selected["run_attempt"]), (123, 2))
        self.assertGreaterEqual(elapsed, 95 * 60)
        self.assertLessEqual(elapsed, 96 * 60)

    def test_pending_timeout_keeps_the_original_run_without_requesting_a_rerun(self):
        candidate = {**run(), "status": "in_progress", "conclusion": None}

        def read(endpoint):
            return WORKFLOW if endpoint == "actions/workflows/package.yml" else {"workflow_runs": [candidate]}

        with self.assertRaisesRegex(ValueError, "bounded wait") as caught:
            select_main_run(POLICY, COMMIT, read, attempts=1, interval=0)
        message = str(caught.exception)
        self.assertIn("https://github.com/example/package/actions/runs/123", message)
        self.assertIn("retry preparation", message)
        self.assertNotIn("Rerun ALL", message)
        self.assertEqual(candidate["run_attempt"], 2)

    def test_longer_consumer_budget_stops_as_soon_as_validation_fails(self):
        candidate = {**run(), "status": "in_progress", "conclusion": None}
        waits = []

        def read(endpoint):
            return WORKFLOW if endpoint == "actions/workflows/package.yml" else {"workflow_runs": [candidate]}

        def sleep(seconds):
            waits.append(seconds)
            candidate.update(status="completed", conclusion="failure")

        with self.assertRaisesRegex(ValueError, "missing or failed"):
            select_main_run(POLICY, COMMIT, read, attempts=721, interval=30, sleep=sleep)
        self.assertEqual(waits, [30])

    def test_repository_api_root_and_nested_endpoints(self):
        for repository in ("acgetchell/research-repo-tools", "example/package"):
            for endpoint, expected_path in (
                ("", f"repos/{repository}"),
                ("branches/main", f"repos/{repository}/branches/main"),
                ("actions/runs?per_page=100&page=2", f"repos/{repository}/actions/runs?per_page=100&page=2"),
            ):
                with self.subTest(repository=repository, endpoint=endpoint):
                    with patch("research_repo_tools.release_validation.subprocess.run") as execute:
                        execute.return_value = subprocess.CompletedProcess([], 0, stdout='{"id": 7}')
                        result = api(endpoint) if repository == "acgetchell/research-repo-tools" else api(endpoint, repository=repository)
                        self.assertEqual(result, {"id": 7})
                        execute.assert_called_once_with(
                            ["gh", "api", expected_path], cwd=None, check=True, capture_output=True, text=True, encoding="utf-8", timeout=120
                        )

    def test_gh_resolves_relative_path_entries_before_using_the_upload_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            snapshot = root / "build#1" / "snapshot"
            snapshot.mkdir(parents=True)
            binaries = root / "cli tools"
            binaries.mkdir()
            executable = binaries / ("gh.exe" if os.name == "nt" else "gh")
            executable.touch(mode=0o700)
            with (
                contextlib.chdir(root),
                patch.dict(os.environ, PATH=binaries.name, PATHEXT=".exe"),
                patch("research_repo_tools.release_validation.subprocess.run") as execute,
            ):
                gh("release", "upload", "v1.0.0", "dist/fixture.whl", cwd=snapshot)
                execute.assert_called_once_with(
                    [str(executable), "release", "upload", "v1.0.0", "dist/fixture.whl"],
                    cwd=snapshot,
                    check=True,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=120,
                )
                execute.reset_mock()
                executable.unlink()
                with self.assertRaises(FileNotFoundError):
                    gh("release", "upload", "v1.0.0", "dist/fixture.whl", cwd=snapshot)
                execute.assert_not_called()

    def test_selection_never_uses_dispatch_pr_or_another_commit(self):
        for field, value in (
            ("event", "workflow_dispatch"),
            ("event", "pull_request"),
            ("head_sha", "b" * 40),
            ("head_branch", "other"),
            ("path", ".github/workflows/unrelated.yml"),
        ):
            with self.subTest(field=field, value=value):
                candidate = {**run(), field: value}

                def read(endpoint):
                    return WORKFLOW if endpoint == "actions/workflows/package.yml" else {"workflow_runs": [candidate]}

                with self.assertRaises(ValueError):
                    select_main_run(POLICY, COMMIT, read, attempts=1, interval=0)

    def test_custom_run_name_is_distinct_from_the_static_workflow(self):
        selected = dict(run(), name="Validate release commit", display_title="Validate release commit")
        validate_run(POLICY, selected, COMMIT, WORKFLOW)
        with self.assertRaisesRegex(ValueError, "workflow identity"):
            validate_run(POLICY, selected, COMMIT, dict(WORKFLOW, name="Unexpected workflow"))
        with self.assertRaisesRegex(ValueError, "main-push"):
            validate_run(POLICY, dict(selected, workflow_id=77), COMMIT, WORKFLOW)

    def test_generic_policy_accepts_one_complete_main_attempt(self):
        selected = run()
        validate_run(POLICY, selected, COMMIT, WORKFLOW)
        jobs = [
            {
                "id": index,
                "run_id": 123,
                "run_attempt": 2,
                "head_sha": COMMIT,
                "head_branch": "main",
                "status": "completed",
                "conclusion": "success",
                "name": name,
                "steps": [{"name": step, "status": "completed", "conclusion": "success"} for step in steps],
            }
            for index, (name, steps) in enumerate(POLICY.required_steps, 10)
        ]
        self.assertEqual(validate_jobs(POLICY, selected, jobs), {"build": 10, "native": 11})
        partial = copy.deepcopy(jobs)
        partial[0]["run_attempt"] = 1
        with self.assertRaisesRegex(ValueError, "another run, attempt"):
            validate_jobs(POLICY, selected, partial)
        with self.assertRaisesRegex(ValueError, "Rerun ALL"):
            validate_jobs(POLICY, selected, jobs[1:])

    def test_exact_binary_zip_transport_and_immutable_identity(self):
        contents = {"wheel.whl": b"binary\0\xff\r\nmixed\n", "source.tar.gz": b"source\r\n"}
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for name, payload in contents.items():
                archive.writestr(name, payload)
        payload = stream.getvalue()
        artifact = {"id": 42, "digest": f"sha256:{hashlib.sha256(payload).hexdigest()}", "size_in_bytes": len(payload)}

        def execute(args, **kwargs):
            self.assertEqual(args, ["gh", "api", "repos/example/package/actions/artifacts/42/zip"])
            self.assertEqual(kwargs["timeout"], 120)
            kwargs["stdout"].write(payload)
            return subprocess.CompletedProcess(args, 0)

        with (
            tempfile.TemporaryDirectory(prefix="validation café-") as temporary,
            patch("research_repo_tools.release_validation.subprocess.run", side_effect=execute),
        ):
            destination = Path(temporary) / "dist"
            download_artifact(POLICY.repository, artifact, destination, tuple(contents))
            self.assertEqual({path.name: path.read_bytes() for path in destination.iterdir()}, contents)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                download_artifact(POLICY.repository, {**artifact, "digest": f"sha256:{'0' * 64}"}, Path(temporary) / "bad", tuple(contents))
            self.assertFalse((Path(temporary) / "bad").exists())
            before = {path.name: path.read_bytes() for path in destination.iterdir()}
            with self.assertRaises(FileExistsError):
                download_artifact(POLICY.repository, artifact, destination, tuple(contents))
            self.assertEqual({path.name: path.read_bytes() for path in destination.iterdir()}, before)

            failed = (Path(temporary) / "failed").resolve()
            replace = files.os.replace

            def fail_second(source, target):
                if Path(target) == failed / "source.tar.gz":
                    raise OSError("injected artifact publication failure")
                return replace(source, target)

            with patch.object(files.os, "replace", side_effect=fail_second):
                with self.assertRaisesRegex(OSError, "injected artifact publication"):
                    download_artifact(POLICY.repository, artifact, failed, tuple(contents))
            self.assertFalse(failed.exists())

    def test_zip_recording_and_extracted_output_form_one_transaction(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="artifact backup café "))).resolve()
        backup = ArtifactBackup(root / "recording", replay=False)
        backup.directory.mkdir()
        saved, destination = backup.directory / "42.zip", root / "dist"
        contents = {"wheel.whl": b"native\r\n\0\xff", "source.tar.gz": b"source"}
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for name, data in contents.items():
                archive.writestr(name, data)
        payload = stream.getvalue()
        artifact = {"id": 42, "digest": f"sha256:{hashlib.sha256(payload).hexdigest()}", "size_in_bytes": len(payload)}
        transport = self.enterContext(patch("research_repo_tools.release_validation._download_zip", return_value=payload))

        def record():
            download_artifact(POLICY.repository, artifact, destination, tuple(contents), backup=backup)

        saved.write_bytes(b"prior ZIP")
        with self.assertRaises(FileExistsError):
            record()
        self.assertEqual(saved.read_bytes(), b"prior ZIP")
        self.assertFalse(destination.exists())
        saved.unlink()
        destination.mkdir()
        original_file = destination / "keep"
        original_file.write_bytes(b"prior contents")
        with self.assertRaises(FileExistsError):
            record()
        self.assertEqual({p.name: p.read_bytes() for p in destination.iterdir()}, {"keep": b"prior contents"})
        self.assertEqual(list(backup.directory.iterdir()), [])
        original_file.unlink()
        destination.rmdir()

        operation = "rename" if os.name == "nt" else "link"
        publish_zip = getattr(os, operation)
        for competing in (True, False):

            def interrupted_publish(source, target):
                if competing:
                    saved.write_bytes(b"competing ZIP")
                publish_zip(source, target)
                raise InterruptedError("interrupted after publishing ZIP")

            with self.subTest(competing=competing), patch.object(files.os, operation, side_effect=interrupted_publish):
                with self.assertRaises(FileExistsError if competing else InterruptedError):
                    record()
                self.assertFalse(destination.exists())
                if competing:
                    self.assertEqual(saved.read_bytes(), b"competing ZIP")
                    saved.unlink()
                self.assertEqual(list(backup.directory.iterdir()), [])

        replace = files._replace_path
        unlink = Path.unlink

        def fail_member(source, target):
            if target == destination / "source.tar.gz":
                self.assertEqual(saved.read_bytes(), payload)
                raise OSError("second member failed")
            return replace(source, target)

        def fail_zip_rollback(path, *args, **kwargs):
            if path == saved:
                raise PermissionError("ZIP rollback failed")
            return unlink(path, *args, **kwargs)

        with patch.object(files, "_replace_path", side_effect=fail_member):
            with self.assertRaisesRegex(OSError, "second member failed"):
                record()
            self.assertFalse(destination.exists())
            self.assertEqual(list(backup.directory.iterdir()), [])
            with patch.object(Path, "unlink", fail_zip_rollback), self.assertRaises(ExceptionGroup) as failure:
                record()
            original, recovery = failure.exception.exceptions
            self.assertEqual(str(original), "second member failed")
            self.assertIsInstance(recovery, files.RecoveryError)
            self.assertEqual(cast(files.RecoveryError, recovery).target, saved)
            self.assertIsInstance(recovery.__cause__, PermissionError)
            self.assertFalse(destination.exists())
            self.assertEqual(saved.read_bytes(), payload)
        saved.unlink()

        record()
        self.assertEqual(saved.read_bytes(), payload)
        self.assertEqual({p.name: p.read_bytes() for p in destination.iterdir()}, contents)
        transport.side_effect = AssertionError("replay fetched a new ZIP")
        replay = root / "replay"
        download_artifact(POLICY.repository, artifact, replay, tuple(contents), backup=ArtifactBackup(backup.directory, replay=True))
        self.assertEqual({p.name: p.read_bytes() for p in replay.iterdir()}, contents)

    def test_nonportable_names_fail_before_transport(self):
        for names in (("../escape",), ("CON.txt",), ("name.",), ("Case", "case"), ("a/b",), ("x:y",)):
            with self.subTest(names=names), patch("research_repo_tools.release_validation.subprocess.run", side_effect=AssertionError("unexpected transport")):
                with self.assertRaisesRegex(ValueError, "portable plain filenames"):
                    download_artifact(POLICY.repository, {"id": 42}, Path("unused"), names)

    def test_immutable_download_retries_transient_http_errors_without_partial_bytes(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("wheel.whl", b"exact\r\n\xff\x00bytes")
        payload = stream.getvalue()
        artifact = {"id": 42, "digest": f"sha256:{hashlib.sha256(payload).hexdigest()}", "size_in_bytes": len(payload)}
        attempts = 0

        def execute(args, **kwargs):
            nonlocal attempts
            attempts += 1
            self.assertEqual(args, ["gh", "api", "repos/example/package/actions/artifacts/42/zip"])
            self.assertEqual(kwargs["stdout"].tell(), 0)
            self.assertEqual(kwargs["stdout"].read(), b"")
            if attempts < 3:
                kwargs["stdout"].write(b"incomplete" * len(payload))
                raise subprocess.CalledProcessError(1, args, stderr=b"gh: HTTP 503\n")
            kwargs["stdout"].write(payload)
            return subprocess.CompletedProcess(args, 0)

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("research_repo_tools.release_validation.subprocess.run", side_effect=execute),
            patch("research_repo_tools.release_validation.time.sleep") as sleep,
        ):
            destination = Path(directory) / "dist"
            download_artifact(POLICY.repository, artifact, destination, ("wheel.whl",))
            self.assertEqual((destination / "wheel.whl").read_bytes(), b"exact\r\n\xff\x00bytes")
            self.assertEqual(attempts, 3)
            self.assertEqual([call.args for call in sleep.call_args_list], [(1,), (2,)])

    def test_run_metadata_retries_tls_reads_and_preserves_permanent_failures(self):
        from research_repo_tools.release_validation import api

        endpoint = "actions/runs/42"
        timeout = subprocess.CalledProcessError(1, "gh", stderr="net/http: TLS handshake timeout")
        forbidden = subprocess.CalledProcessError(1, "gh", stderr="gh: HTTP 403")
        with patch("research_repo_tools.release_validation.subprocess.run") as run, patch("research_repo_tools.release_validation.time.sleep") as sleep:
            run.side_effect = [timeout, subprocess.CompletedProcess([], 0, '{"id":42}')]
            self.assertEqual(api(endpoint), {"id": 42})
            sleep.assert_called_once_with(1)
            run.side_effect = timeout
            with self.assertRaises(subprocess.CalledProcessError) as exhausted:
                api(endpoint)
            self.assertIn(endpoint, exhausted.exception.__notes__[-1])
            self.assertEqual(run.call_count, 5)
            run.side_effect = forbidden
            with self.assertRaises(subprocess.CalledProcessError):
                api(endpoint)
            self.assertEqual(run.call_count, 6)

    def test_download_retry_exhaustion_and_permanent_errors_never_publish(self):
        artifact = {"id": 42, "digest": f"sha256:{'0' * 64}", "size_in_bytes": 100}
        for diagnostic, attempts in ((b"gh: HTTP 503\n", 3), ("gh: HTTP 502\n", 3), (b"gh: HTTP 404\n", 1), (b"gh: HTTP 401\n", 1)):
            with (
                self.subTest(diagnostic=diagnostic),
                tempfile.TemporaryDirectory() as directory,
                patch("research_repo_tools.release_validation.subprocess.run", side_effect=subprocess.CalledProcessError(1, "gh", stderr=diagnostic)) as run,
                patch("research_repo_tools.release_validation.time.sleep") as sleep,
            ):
                destination = Path(directory) / "dist"
                with self.assertRaises(subprocess.CalledProcessError):
                    download_artifact(POLICY.repository, artifact, destination, ("wheel.whl",))
                self.assertEqual(run.call_count, attempts)
                self.assertEqual(sleep.call_count, attempts - 1)
                self.assertFalse(destination.exists())

    def test_original_zip_member_names_cannot_hide_nul_suffixes(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("wanted.jsonXhidden", b"{}")
        serialized = stream.getvalue()
        self.assertEqual(serialized.count(b"wanted.jsonXhidden"), 2)
        payload = serialized.replace(b"wanted.jsonXhidden", b"wanted.json\0hidden")
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            self.assertEqual([entry.orig_filename for entry in archive.infolist()], ["wanted.json\0hidden"])
            self.assertEqual(archive.namelist(), ["wanted.json"])
        artifact = {"id": 42, "digest": f"sha256:{hashlib.sha256(payload).hexdigest()}", "size_in_bytes": len(payload)}

        def execute(args, **kwargs):
            kwargs["stdout"].write(payload)
            return subprocess.CompletedProcess(args, 0)

        with tempfile.TemporaryDirectory() as directory, patch("research_repo_tools.release_validation.subprocess.run", side_effect=execute):
            destination = Path(directory) / "artifact"
            with self.assertRaisesRegex(ValueError, "exactly"):
                download_artifact(POLICY.repository, artifact, destination, ("wanted.json",))
            self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
