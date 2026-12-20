"""Installed generic release-validation API, independent of registry/upload policy."""

import contextlib
import copy
import hashlib
import io
import os
import subprocess
import tempfile
import zipfile
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest

from research_repo_tools import files
from research_repo_tools.release_validation import (
    ArtifactBackup,
    RunAttemptPolicy,
    ValidationPolicy,
    api,
    artifact_identity,
    download_artifact,
    gh,
    select_main_run,
    validate_jobs,
    validate_run,
    verify_run_attempt,
)
from tests.doubles import Recorder, attribute, expected_call, raises, returns, scripted, substitute, temporary_mapping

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


def workflow_reader(candidate):
    def read(endpoint):
        return WORKFLOW if endpoint == "actions/workflows/package.yml" else {"workflow_runs": [candidate]}

    return read


class TestValidationConsumer:
    @pytest.mark.parametrize("compression", [zipfile.ZIP_LZMA, zipfile.ZIP_ZSTANDARD])
    def test_corrupt_compressed_member_has_an_artifact_diagnostic(self, tmp_path, compression):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
            archive.writestr("wanted.json", b'{"value": 1}')
        with zipfile.ZipFile(buffer) as archive:
            member = archive.getinfo("wanted.json")
            assert member.orig_filename == "wanted.json" and not member.extra
            assert archive.read(member) == b'{"value": 1}'
        # The fixed local header is 30 bytes. ZIP LZMA includes a four-byte
        # version and properties-size prefix before its decoder properties.
        start = member.header_offset + 30 + len(member.filename)
        damaged = bytearray(buffer.getvalue())
        damaged[start + (4 if compression == zipfile.ZIP_LZMA else 0)] = 0xFF
        payload = bytes(damaged)
        artifact = {"id": 42, "size_in_bytes": len(payload), "digest": f"sha256:{hashlib.sha256(payload).hexdigest()}"}
        destination = tmp_path / "candidate"
        with substitute("research_repo_tools.release_validation._download_zip", returns(payload)), pytest.raises(ValueError, match="artifact ZIP"):
            download_artifact(POLICY.repository, artifact, destination, ("wanted.json",))
        assert not destination.exists()

    def test_malformed_artifact_has_a_release_diagnostic_before_publication(self, tmp_path):
        payload = b"not a zip"
        artifact = {"id": 42, "size_in_bytes": len(payload), "digest": f"sha256:{hashlib.sha256(payload).hexdigest()}"}
        destination = tmp_path / "candidate"
        with substitute("research_repo_tools.release_validation._download_zip", returns(payload)), pytest.raises(ValueError, match="artifact ZIP"):
            download_artifact(POLICY.repository, artifact, destination, ("wanted.json",))
        assert not destination.exists()

    def test_run_attempt_requires_a_validation_policy_at_construction(self):
        with pytest.raises(TypeError, match="validation must be a ValidationPolicy"):
            RunAttemptPolicy(cast(Any, None), 7, 13, 15368)
        with pytest.raises(ValueError, match="explicit Actions event name"):
            RunAttemptPolicy(POLICY, 7, 13, 15368, event="pull request")

    @pytest.mark.parametrize(
        "updates,diagnostic",
        [
            ({"status": "queued", "conclusion": None}, "no completed unambiguous workflow run"),
            ({"status": "unknown"}, "invalid validation run status"),
            ({"conclusion": "failure"}, "no successful workflow run"),
            (
                {"repository": {"id": 77, "full_name": POLICY.repository}, "head_repository": {"id": 77, "full_name": POLICY.repository}},
                "configured repository ID",
            ),
        ],
    )
    def test_discovery_requires_a_successful_run_from_the_pinned_repository(self, updates, diagnostic):
        candidate = {**run(), **updates}
        with pytest.raises(ValueError, match=diagnostic):
            verify_run_attempt(RunAttemptPolicy(POLICY, 7, 13, 15368), COMMIT, workflow_reader(candidate))

    def test_verifying_an_active_producer_requires_an_exact_running_attempt(self):
        policy = RunAttemptPolicy(POLICY, 7, 13, 15368)
        with pytest.raises(ValueError, match="in-progress producer requires an explicit run and attempt"):
            verify_run_attempt(policy, COMMIT, lambda endpoint: pytest.fail(endpoint), completed=False)
        producer = {**run(), "status": "queued", "conclusion": None}
        responses = {"actions/workflows/package.yml": WORKFLOW, "actions/runs/123": producer}
        with pytest.raises(ValueError, match="producer must be running or successfully completed"):
            verify_run_attempt(policy, COMMIT, responses.__getitem__, completed=False, run_attempt=(123, 2))
        producer.update(status="completed", conclusion="success")
        with pytest.raises(ValueError, match="configured repository or workflow ID"):
            verify_run_attempt(RunAttemptPolicy(POLICY, 77, 13, 15368), COMMIT, responses.__getitem__, run_attempt=(123, 2))
        with pytest.raises(ValueError, match="differs from the configured workflow ID"):
            verify_run_attempt(RunAttemptPolicy(POLICY, 7, 99, 15368), COMMIT, responses.__getitem__)

    @pytest.mark.parametrize(("deadline", "interval"), [(float("nan"), 1), (10, 0), (10, float("inf"))])
    def test_invalid_polling_budget_fails_before_reading_github(self, deadline, interval):
        policy = RunAttemptPolicy(POLICY, 7, 13, 15368)
        with pytest.raises(ValueError, match="finite monotonic deadline and positive polling interval"):
            verify_run_attempt(policy, COMMIT, lambda endpoint: pytest.fail(endpoint), deadline=deadline, interval=interval)

    def test_select_and_reobserve_independent_provider_attempts(self, subtests):
        from dataclasses import replace

        # One native workflow and five independent required workflows share the deadline.
        clock = [1.0]
        records = []
        for index in range(6):
            validation = replace(
                POLICY, workflow=f".github/workflows/gate-{index}.yml", required_steps=(("gate", ("Check",)),), runner_labels=(("gate", ("linux",)),)
            )
            policy = RunAttemptPolicy(validation, 7, 13 + index, 15368)
            workflow = {**WORKFLOW, "id": policy.workflow_id, "path": validation.workflow}
            current = {**run(), "path": validation.workflow, "id": 100 + index, "workflow_id": policy.workflow_id, "check_suite_id": 300 + index}
            job = dict(
                id=40,
                name="gate",
                run_id=current["id"],
                run_attempt=2,
                head_branch="main",
                head_sha=COMMIT,
                status="completed",
                conclusion="success",
                steps=[dict(name="Check", status="completed", conclusion="success")],
                labels=["linux"],
                check_run_url="https://api.github.com/repos/example/package/check-runs/42",
            )
            check = dict(
                id=42,
                name="gate",
                app={"id": policy.app_id},
                check_suite={"id": current["check_suite_id"]},
                head_sha=COMMIT,
                status="completed",
                conclusion="success",
            )
            listing = [current]
            jobs: list[dict[str, Any]] = [job]
            responses = {
                f"actions/workflows/gate-{index}.yml": workflow,
                f"actions/workflows/{policy.workflow_id}/runs?event=push&branch=main&head_sha={COMMIT}&per_page=100&page=1": {"workflow_runs": listing},
                f"actions/runs/{current['id']}": current,
                f"actions/runs/{current['id']}/attempts/2/jobs?per_page=100&page=1": {"jobs": jobs},
                "check-runs/42": check,
            }

            def read(endpoint, responses=responses):
                if "/runs?" in endpoint and clock[0] == 1.0:
                    return {"workflow_runs": []}
                return copy.deepcopy(responses[endpoint])

            def sleep(seconds):
                clock[0] += seconds

            with substitute("time.monotonic", lambda: clock[0]), substitute("time.sleep", sleep):
                selected = verify_run_attempt(policy, COMMIT, read, deadline=20, interval=2)
            assert selected == {"workflow": 13 + index, "run": 100 + index, "attempt": 2, "check_suite": 300 + index, "jobs": {"gate": 40}, "provider": 15368}
            records.append((policy, read, selected))
        for original_policy, original_read, selection in records:
            assert verify_run_attempt(original_policy, COMMIT, original_read, expected=selection) == selection

        other = {**current, "id": 999}
        for latest, diagnostic in (
            ([current, other], "ambiguous successful workflow runs"),
            ([other], "automatic workflow selection changed"),
            ([current, {**other, "status": "queued", "conclusion": None}], "automatic workflow selection changed"),
        ):
            listing[:] = [current]

            def change_during_check(endpoint):
                if endpoint == "check-runs/42":
                    listing[:] = latest
                return read(endpoint)

            with subtests.test(latest=latest):
                with pytest.raises(ValueError, match=diagnostic):
                    verify_run_attempt(policy, COMMIT, change_during_check)
                assert verify_run_attempt(policy, COMMIT, read, expected=selected) == selected
                assert verify_run_attempt(policy, COMMIT, read, run_attempt=(current["id"], 2)) == selected
        jobs.append({"name": "unrelated"})
        assert verify_run_attempt(policy, COMMIT, read, expected=selected) == selected
        jobs[-1]["name"] = []
        with pytest.raises(ValueError, match="nonempty job name"):
            verify_run_attempt(policy, COMMIT, read, expected=selected)
        jobs.pop()
        with temporary_mapping(current, {"event": "workflow_dispatch", "conclusion": "failure"}):
            with pytest.raises(ValueError, match="Rerun ALL jobs of the original Package run") as failure:
                verify_run_attempt(replace(policy, event="workflow_dispatch"), COMMIT, read, run_attempt=(current["id"], 2))
            assert "main-push" not in str(failure.value)
        for record, change in (
            (current, {"head_sha": "b" * 40}),
            (current, {"workflow_id": 99}),
            (current, {"run_attempt": 3}),
            (current["repository"], {"id": 70}),
            (current, {"event": "release"}),
            (job, {"steps": []}),
            (job, {"labels": ["self-hosted", "linux"]}),
            (job, {"check_run_url": "https://api.github.com/repos/example/other/check-runs/42"}),
            (check, {"app": {"id": 99}}),
            (check, {"check_suite": {"id": 99}}),
        ):
            assert isinstance(record, dict)
            with subtests.test(change=change), temporary_mapping(record, change), pytest.raises(ValueError):
                verify_run_attempt(policy, COMMIT, read, expected=selected)

        def expire_during_check(endpoint):
            if endpoint == "check-runs/42":
                clock[0] = 20
            return read(endpoint)

        with substitute("time.monotonic", lambda: clock[0]), pytest.raises(ValueError, match="deadline expired"):
            verify_run_attempt(policy, COMMIT, expire_during_check, expected=selected, deadline=20)

        with pytest.raises(ValueError, match="differ from the retained selection"):
            verify_run_attempt(policy, COMMIT, read, expected={**selected, "jobs": {"gate": 99}})
        with pytest.raises(ValueError, match="select an exact run attempt or recheck a retained selection"):
            verify_run_attempt(policy, COMMIT, read, expected=selected, run_attempt=(current["id"], 2))

        for field, diagnostic in (("check_suite_id", "check suite changed"), ("run_attempt", "current run or attempt")):

            def advance_during_check(endpoint):
                if endpoint == "check-runs/42":
                    current[field] = 999
                return read(endpoint)

            with subtests.test(field=field), temporary_mapping(current, {}), pytest.raises(ValueError, match=diagnostic):
                verify_run_attempt(policy, COMMIT, advance_during_check, expected=selected)

    @pytest.mark.parametrize("direct", [False, True], ids=["verification", "api"])
    def test_github_transport_shares_the_verification_deadline_across_retries(self, monkeypatch, direct):
        clock = 10.0
        timeouts = []
        sleeps = []

        def unavailable(command, *, timeout, **kwargs):
            nonlocal clock
            timeouts.append(timeout)
            clock += 0.5
            raise subprocess.CalledProcessError(1, command, stderr="HTTP 503")

        def sleep(seconds):
            nonlocal clock
            sleeps.append(seconds)
            clock += seconds

        monkeypatch.setattr("time.monotonic", lambda: clock)
        monkeypatch.setattr("time.sleep", sleep)
        reader = partial(api, repository=POLICY.repository)
        policy = RunAttemptPolicy(POLICY, 7, 13, 15368)
        with substitute("subprocess.run", unavailable), pytest.raises(ValueError, match="deadline expired"):
            if direct:
                reader("actions/workflows/package.yml", deadline=12.5)
            else:
                verify_run_attempt(policy, COMMIT, reader, deadline=12.5)
        assert timeouts == [2.5, 1.0]
        assert sleeps == [1, 0.5]
        with substitute("subprocess.run", Recorder(returns(subprocess.CompletedProcess([], 0, stdout="{}")))) as transport:
            assert reader("actions/workflows/package.yml") == {}
            assert transport.calls[-1].kwargs["timeout"] == 120

    def test_nested_verification_keeps_the_outer_deadline_and_original_transport_error(self):
        policy = RunAttemptPolicy(POLICY, 7, 13, 15368)
        refusal = subprocess.CalledProcessError(1, ["gh", "api"], stderr="HTTP 403")

        def nested(_endpoint):
            return verify_run_attempt(policy, COMMIT, partial(api, repository=POLICY.repository), deadline=100)

        with (
            substitute("time.monotonic", returns(10)),
            substitute("subprocess.run", Recorder(raises(refusal))) as transport,
            pytest.raises(subprocess.CalledProcessError) as caught,
        ):
            verify_run_attempt(policy, COMMIT, nested, deadline=12)
        assert caught.value is refusal
        assert len(transport.calls) == 1
        assert transport.calls[-1].kwargs["timeout"] == 2

    def test_malformed_artifact_detail_has_a_provider_diagnostic(self, subtests):
        for detail in (None, [], "unavailable"):
            with subtests.test(detail=detail), pytest.raises(ValueError, match="artifact must be a JSON object"):
                artifact_identity(detail, run(), "native-validation")

    def test_wait_rejects_malformed_status_before_sleeping(self, subtests):
        for status in (None, "", "unknown", "success", [], {}):
            with subtests.test(status=status):
                candidate = {**run(), "status": status, "conclusion": None}

                with pytest.raises(ValueError, match="invalid validation run status"):
                    select_main_run(POLICY, COMMIT, workflow_reader(candidate), sleep=lambda _: pytest.fail("malformed status must not wait"))

    def test_wait_accepts_supported_pending_states_and_budget_endpoints(self, subtests):
        for status in ("queued", "in_progress", "waiting", "requested", "pending"):
            with subtests.test(status=status):
                candidate = {**run(), "status": status, "conclusion": None}
                waits = []

                def sleep(seconds):
                    waits.append(seconds)
                    candidate.update(status="completed", conclusion="success")

                assert select_main_run(POLICY, COMMIT, workflow_reader(candidate), attempts=721, interval=30, sleep=sleep) == run()
                assert waits == [30]
                assert select_main_run(POLICY, COMMIT, workflow_reader(candidate), attempts=1, interval=0, sleep=sleep) == run()
                assert waits == [30]

    def test_wait_rejects_invalid_budgets_before_provider_reads(self, subtests):
        # Deliberately untyped boundary values exercise runtime rejection too.
        budgets = ((0, 30), (722, 30), (True, 30), (1.5, 30), (1, -1), (1, 31), (1, True), (1, 0.5))
        for attempts, interval in budgets:
            with subtests.test(attempts=attempts, interval=interval), pytest.raises(ValueError, match="wait requires"):
                select_main_run(
                    POLICY,
                    COMMIT,
                    lambda _: pytest.fail("invalid budget must not query the provider"),
                    attempts=cast(Any, attempts),
                    interval=cast(Any, interval),
                )

    def test_default_wait_accepts_a_long_running_exact_main_validation(self):
        elapsed = 0
        candidate = {**run(), "status": "in_progress", "conclusion": None}

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds
            # A complete build/native/signing path can exceed an hour.
            if elapsed >= 95 * 60:
                candidate.update(status="completed", conclusion="success")

        selected = select_main_run(POLICY, COMMIT, workflow_reader(candidate), sleep=sleep)
        assert (selected["id"], selected["run_attempt"]) == (123, 2)
        assert elapsed >= 95 * 60
        assert elapsed <= 96 * 60

    def test_pending_timeout_keeps_the_original_run_without_requesting_a_rerun(self):
        candidate = {**run(), "status": "in_progress", "conclusion": None}

        with pytest.raises(ValueError, match="bounded wait") as caught:
            select_main_run(POLICY, COMMIT, workflow_reader(candidate), attempts=1, interval=0)
        message = str(caught.value)
        assert "https://github.com/example/package/actions/runs/123" in message
        assert "retry preparation" in message
        assert "Rerun ALL" not in message
        assert candidate["run_attempt"] == 2

    def test_longer_consumer_budget_stops_as_soon_as_validation_fails(self):
        candidate = {**run(), "status": "in_progress", "conclusion": None}
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            candidate.update(status="completed", conclusion="failure")

        with pytest.raises(ValueError, match="missing or failed"):
            select_main_run(POLICY, COMMIT, workflow_reader(candidate), attempts=721, interval=30, sleep=sleep)
        assert waits == [30]

    def test_repository_api_root_and_nested_endpoints(self, subtests):
        for repository in ("acgetchell/research-repo-tools", "example/package"):
            for endpoint, expected_path in (
                ("", f"repos/{repository}"),
                ("branches/main", f"repos/{repository}/branches/main"),
                ("actions/runs?per_page=100&page=2", f"repos/{repository}/actions/runs?per_page=100&page=2"),
            ):
                with subtests.test(repository=repository, endpoint=endpoint):
                    response = subprocess.CompletedProcess([], 0, stdout='{"id": 7}')
                    with substitute("research_repo_tools.release_validation.subprocess.run", Recorder(returns(response))) as execute:
                        result = api(endpoint) if repository == "acgetchell/research-repo-tools" else api(endpoint, repository=repository)
                        assert result == {"id": 7}
                        assert execute.calls == [
                            expected_call(["gh", "api", expected_path], cwd=None, check=True, capture_output=True, text=True, encoding="utf-8", timeout=120)
                        ]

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
                temporary_mapping(os.environ, {"PATH": binaries.name, "PATHEXT": ".exe"}),
                substitute(
                    "research_repo_tools.release_validation.subprocess.run", Recorder(returns(subprocess.CompletedProcess([], 0, stdout="uploaded")))
                ) as execute,
            ):
                assert gh("release", "upload", "v1.0.0", "dist/fixture.whl", cwd=snapshot) == "uploaded"
                assert execute.calls == [
                    expected_call(
                        [str(executable), "release", "upload", "v1.0.0", "dist/fixture.whl"],
                        cwd=snapshot,
                        check=True,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        timeout=120,
                    )
                ]
                execute.calls.clear()
                executable.unlink()
                with pytest.raises(FileNotFoundError):
                    gh("release", "upload", "v1.0.0", "dist/fixture.whl", cwd=snapshot)
                assert not execute.calls

    def test_selection_never_uses_dispatch_pr_or_another_commit(self, subtests):
        for field, value in (
            ("event", "workflow_dispatch"),
            ("event", "pull_request"),
            ("head_sha", "b" * 40),
            ("head_branch", "other"),
            ("path", ".github/workflows/unrelated.yml"),
        ):
            with subtests.test(field=field, value=value):
                candidate = {**run(), field: value}

                with pytest.raises(ValueError):
                    select_main_run(POLICY, COMMIT, workflow_reader(candidate), attempts=1, interval=0)

    def test_custom_run_name_is_distinct_from_the_static_workflow(self):
        selected = dict(run(), name="Validate release commit", display_title="Validate release commit")
        validate_run(POLICY, selected, COMMIT, WORKFLOW)
        with pytest.raises(ValueError, match="workflow identity"):
            validate_run(POLICY, selected, COMMIT, dict(WORKFLOW, name="Unexpected workflow"))
        with pytest.raises(ValueError, match="main-push"):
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
        assert validate_jobs(POLICY, selected, jobs) == {"build": 10, "native": 11}
        partial = copy.deepcopy(jobs)
        partial[0]["run_attempt"] = 1
        with pytest.raises(ValueError, match="another run, attempt"):
            validate_jobs(POLICY, selected, partial)
        with pytest.raises(ValueError, match="Rerun ALL"):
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
            assert args == ["gh", "api", "repos/example/package/actions/artifacts/42/zip"]
            assert kwargs["timeout"] == 120
            kwargs["stdout"].write(payload)
            return subprocess.CompletedProcess(args, 0)

        with (
            tempfile.TemporaryDirectory(prefix="validation café-") as temporary,
            substitute("research_repo_tools.release_validation.subprocess.run", execute),
        ):
            destination = Path(temporary) / "dist"
            download_artifact(POLICY.repository, artifact, destination, tuple(contents))
            assert {path.name: path.read_bytes() for path in destination.iterdir()} == contents
            with pytest.raises(ValueError, match="SHA-256"):
                download_artifact(POLICY.repository, {**artifact, "digest": f"sha256:{'0' * 64}"}, Path(temporary) / "bad", tuple(contents))
            assert not (Path(temporary) / "bad").exists()
            before = {path.name: path.read_bytes() for path in destination.iterdir()}
            with pytest.raises(FileExistsError):
                download_artifact(POLICY.repository, artifact, destination, tuple(contents))
            assert {path.name: path.read_bytes() for path in destination.iterdir()} == before

            failed = (Path(temporary) / "failed").resolve()
            replace = files.os.replace

            def fail_second(source, target):
                if Path(target) == failed / "source.tar.gz":
                    raise OSError("injected artifact publication failure")
                return replace(source, target)

            with attribute(files.os, "replace", fail_second):
                with pytest.raises(OSError, match="injected artifact publication"):
                    download_artifact(POLICY.repository, artifact, failed, tuple(contents))
            assert not failed.exists()

    def test_zip_recording_and_extracted_output_form_one_transaction(self, resources, subtests):
        root = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="artifact backup café "))).resolve()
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
        transport = resources.enter_context(substitute("research_repo_tools.release_validation._download_zip", Recorder(returns(payload))))

        def record():
            download_artifact(POLICY.repository, artifact, destination, tuple(contents), backup=backup)

        saved.write_bytes(b"prior ZIP")
        with pytest.raises(FileExistsError):
            record()
        assert saved.read_bytes() == b"prior ZIP"
        assert not destination.exists()
        saved.unlink()
        destination.mkdir()
        original_file = destination / "keep"
        original_file.write_bytes(b"prior contents")
        with pytest.raises(FileExistsError):
            record()
        assert {p.name: p.read_bytes() for p in destination.iterdir()} == {"keep": b"prior contents"}
        assert list(backup.directory.iterdir()) == []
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

            with subtests.test(competing=competing), attribute(files.os, operation, interrupted_publish):
                with pytest.raises(FileExistsError if competing else InterruptedError):
                    record()
                assert not destination.exists()
                if competing:
                    assert saved.read_bytes() == b"competing ZIP"
                    saved.unlink()
                assert list(backup.directory.iterdir()) == []

        replace = files._replace_path
        unlink = Path.unlink

        def fail_member(source, target):
            if target == destination / "source.tar.gz":
                assert saved.read_bytes() == payload
                raise OSError("second member failed")
            return replace(source, target)

        def fail_zip_rollback(path, *args, **kwargs):
            if path == saved:
                raise PermissionError("ZIP rollback failed")
            return unlink(path, *args, **kwargs)

        with attribute(files, "_replace_path", fail_member):
            with pytest.raises(OSError, match="second member failed"):
                record()
            assert not destination.exists()
            assert list(backup.directory.iterdir()) == []
            with attribute(Path, "unlink", fail_zip_rollback), pytest.raises(ExceptionGroup) as failure:
                record()
            original, recovery = failure.value.exceptions
            assert str(original) == "second member failed"
            assert isinstance(recovery, files.RecoveryError)
            assert recovery.target == saved
            assert isinstance(recovery.__cause__, PermissionError)
            assert not destination.exists()
            assert saved.read_bytes() == payload
        saved.unlink()

        record()
        assert saved.read_bytes() == payload
        assert {p.name: p.read_bytes() for p in destination.iterdir()} == contents
        transport.action = raises(AssertionError("replay fetched a new ZIP"))
        replay = root / "replay"
        download_artifact(POLICY.repository, artifact, replay, tuple(contents), backup=ArtifactBackup(backup.directory, replay=True))
        assert {p.name: p.read_bytes() for p in replay.iterdir()} == contents

    def test_nonportable_names_fail_before_transport(self, subtests):
        for names in (("../escape",), ("CON.txt",), ("name.",), ("Case", "case"), ("a/b",), ("x:y",)):
            with (
                subtests.test(names=names),
                substitute("research_repo_tools.release_validation.subprocess.run", raises(AssertionError("unexpected transport"))),
            ):
                with pytest.raises(ValueError, match="portable plain filenames"):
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
            assert args == ["gh", "api", "repos/example/package/actions/artifacts/42/zip"]
            assert kwargs["stdout"].tell() == 0
            assert kwargs["stdout"].read() == b""
            if attempts < 3:
                kwargs["stdout"].write(b"incomplete" * len(payload))
                raise subprocess.CalledProcessError(1, args, stderr=b"gh: HTTP 503\n")
            kwargs["stdout"].write(payload)
            return subprocess.CompletedProcess(args, 0)

        with (
            tempfile.TemporaryDirectory() as directory,
            substitute("research_repo_tools.release_validation.subprocess.run", execute),
            substitute("research_repo_tools.release_validation.time.sleep", Recorder()) as sleep,
        ):
            destination = Path(directory) / "dist"
            download_artifact(POLICY.repository, artifact, destination, ("wheel.whl",))
            assert (destination / "wheel.whl").read_bytes() == b"exact\r\n\xff\x00bytes"
            assert attempts == 3
            assert [call.args for call in sleep.calls] == [(1,), (2,)]

    def test_run_metadata_retries_tls_reads_and_preserves_permanent_failures(self):
        from research_repo_tools.release_validation import api

        endpoint = "actions/runs/42"
        timeout = subprocess.CalledProcessError(1, "gh", stderr="net/http: TLS handshake timeout")
        forbidden = subprocess.CalledProcessError(1, "gh", stderr="gh: HTTP 403")
        with (
            substitute("research_repo_tools.release_validation.subprocess.run", Recorder()) as run,
            substitute("research_repo_tools.release_validation.time.sleep", Recorder()) as sleep,
        ):
            run.action = scripted([timeout, subprocess.CompletedProcess([], 0, '{"id":42}')])
            assert api(endpoint) == {"id": 42}
            assert sleep.calls == [expected_call(1)]
            run.action = raises(timeout)
            with pytest.raises(subprocess.CalledProcessError) as exhausted:
                api(endpoint)
            assert endpoint in exhausted.value.__notes__[-1]
            assert len(run.calls) == 5
            run.action = raises(forbidden)
            with pytest.raises(subprocess.CalledProcessError):
                api(endpoint)
            assert len(run.calls) == 6

    def test_download_retry_exhaustion_and_permanent_errors_never_publish(self, subtests):
        artifact = {"id": 42, "digest": f"sha256:{'0' * 64}", "size_in_bytes": 100}
        for diagnostic, attempts in ((b"gh: HTTP 503\n", 3), ("gh: HTTP 502\n", 3), (b"gh: HTTP 404\n", 1), (b"gh: HTTP 401\n", 1)):
            with (
                subtests.test(diagnostic=diagnostic),
                tempfile.TemporaryDirectory() as directory,
                substitute(
                    "research_repo_tools.release_validation.subprocess.run", Recorder(raises(subprocess.CalledProcessError(1, "gh", stderr=diagnostic)))
                ) as run,
                substitute("research_repo_tools.release_validation.time.sleep", Recorder()) as sleep,
            ):
                destination = Path(directory) / "dist"
                with pytest.raises(subprocess.CalledProcessError):
                    download_artifact(POLICY.repository, artifact, destination, ("wheel.whl",))
                assert len(run.calls) == attempts
                assert len(sleep.calls) == attempts - 1
                assert not destination.exists()

    def test_original_zip_member_names_cannot_hide_nul_suffixes(self):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("wanted.jsonXhidden", b"{}")
        serialized = stream.getvalue()
        assert serialized.count(b"wanted.jsonXhidden") == 2
        payload = serialized.replace(b"wanted.jsonXhidden", b"wanted.json\0hidden")
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            assert [entry.orig_filename for entry in archive.infolist()] == ["wanted.json\0hidden"]
            assert archive.namelist() == ["wanted.json"]
        artifact = {"id": 42, "digest": f"sha256:{hashlib.sha256(payload).hexdigest()}", "size_in_bytes": len(payload)}

        def execute(args, **kwargs):
            kwargs["stdout"].write(payload)
            return subprocess.CompletedProcess(args, 0)

        with tempfile.TemporaryDirectory() as directory, substitute("research_repo_tools.release_validation.subprocess.run", execute):
            destination = Path(directory) / "artifact"
            with pytest.raises(ValueError, match="exactly"):
                download_artifact(POLICY.repository, artifact, destination, ("wanted.json",))
            assert not destination.exists()
