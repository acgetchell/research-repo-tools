"""Installed publication/configuration/CLI contracts with inert synthetic evidence."""

import argparse
import contextlib
import hashlib
import http.client
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
from dataclasses import replace
from email.message import Message
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from research_repo_tools import _registry_requests, changelog, cli, config, registry, release_metadata, toolchain, toolchain_config, update_release
from research_repo_tools.just_inspect import dry_run, inspect_justfile
from research_repo_tools.process import get_safe_executable
from research_repo_tools.release_assets import GitHubRelease, ReleaseAsset, ReleasePublicationUnknownError, ReleaseTarget, serialize_release_target
from research_repo_tools.release_publishing import (
    RequiredCheck,
    ReviewedRelease,
    check_metadata,
    check_reviewed_release,
    publish_reviewed_release,
    require_checks,
    validate_event,
    verify_publication,
)
from tests.doubles import Recorder, attribute, expected_call, raises, returns, scripted, substitute, temporary_mapping
from tests.fixture_environment import git_environment, rust_channel
from tests.fixtures import commit_fixture_tree, configure_fixture_git, fixture_git_text, http_response, snapshot


def tag_checkout(root: Path, *, cargo: bool = False, publishing: bool = False) -> str:
    """Prepare a clean candidate and a distinct earlier commit for tag readback."""
    root.mkdir()
    fixture_git_text(root, "init", "--quiet", "--template=")
    fixture_git_text(root, "config", "core.hooksPath", ".no-hooks")
    configure_fixture_git(root)
    fixture_git_text(root, "commit", "--allow-empty", "-m", "previous")
    manifest = '[project]\nname="sample"\nversion="1.2.3"\nrequires-python=">=3.15"\n[tool.research-repo-tools.release]\ndate-policy="declared"\n'
    if publishing:
        uv = subprocess.run([get_safe_executable("uv"), "--version"], check=True, capture_output=True, timeout=30).stdout.decode().split()[1]
        registry = "crates-io" if cargo else "pypi"
        manifest += (
            f'[tool.uv]\nrequired-version="=={uv}"\n[tool.research-repo-tools.publishing]\nregistry="{registry}"\n'
            'package="sample"\nrepository="example/project"\nrequired-checks=[{name="native",app-id=15368}]\n'
        )
        (root / ".python-version").write_bytes(b"3.15\n")
        (root / "tooling").mkdir()
        (root / "tooling/release-workflow.toml").write_bytes(b'schema=1\nbenchmark-asset="results.tar.gz"\nbenchmark-workflow="results.yml"\n')
        (root / "justfile").write_bytes(changelog.template("justfile").encode())
    if cargo:
        (root / "Cargo.toml").write_bytes(b'[package]\nname="sample"\nversion="1.2.3"\n')
        (root / "Cargo.lock").write_bytes(b'version=4\n[[package]]\nname="sample"\nversion="1.2.3"\n')
        (root / "rust-toolchain.toml").write_bytes(f'[toolchain]\nchannel="{rust_channel()}"\n'.encode())
    (root / "pyproject.toml").write_bytes(manifest.encode())
    (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Reviewed notes.\n")
    commit_fixture_tree(root, "candidate")
    return fixture_git_text(root, "rev-parse", "HEAD")


class TestPublishingConsumer:
    def test_benchmark_jobs_reserve_setup_and_recovery_time(self):
        jobs = yaml.safe_load(changelog.template("release-benchmarks.yml", owner="example", repository="project"))["jobs"]
        # Release, paginated inventory, tag ref and up to five tag objects.
        confirmation = 8 * (3 * 600 + 1 + 2)
        assert jobs["confirm-draft"]["timeout-minutes"] * 60 >= confirmation + 29 * 60
        assert jobs["fetch"]["timeout-minutes"] >= 300 + 30

    @pytest.mark.parametrize("operation, minutes", [("receive-benchmark", 300), ("confirm-benchmark", 241)])
    def test_benchmark_draft_reads_share_one_deadline(self, operation, minutes, monkeypatch):
        from research_repo_tools import release_assets, release_validation, staged_benchmark

        now = 100.0
        clock = SimpleNamespace(monotonic=lambda: now)
        monkeypatch.setattr(staged_benchmark, "time", clock)
        monkeypatch.setattr(release_validation, "time", clock)
        output = self.root / "output"
        monkeypatch.setenv("GITHUB_OUTPUT", str(output))
        metadata = Recorder(returns(subprocess.CompletedProcess([], 0, b"{}")))
        download = Recorder(returns(b"x"))
        monkeypatch.setattr(release_assets, "run_command_bytes", metadata)
        monkeypatch.setattr(release_assets, "_download_once", download)

        def check(settings, args):
            nonlocal now
            now += minutes * 60 - 10
            if args.operation == "receive-benchmark":
                release_assets._download(self.root, "example/project", 14, 1)
                assert download.calls[0].args[4] == 10
                now += 6
            release_assets._github_read(self.root, ["api", "releases/9"])
            assert metadata.calls[0].kwargs["timeout"] == (4 if download.calls else 10)
            now += 10
            release_assets._github_read(self.root, ["api", "releases/9/assets"])

        monkeypatch.setattr(staged_benchmark, "_verify_benchmark_dispatch", check)
        with pytest.raises(ValueError, match="deadline expired"):
            staged_benchmark.hosted_benchmark(self.settings("pypi"), argparse.Namespace(operation=operation))
        assert len(metadata.calls) == 1
        assert not output.exists()
        assert release_validation._GH_READ_DEADLINE.get() is None

    @pytest.mark.parametrize("operation", ["confirm-benchmark", "receive-benchmark"])
    @pytest.mark.parametrize("status, attempts", [(503, 3), (403, 1)])
    def test_benchmark_draft_final_annotated_read(self, operation, status, attempts, monkeypatch):
        from research_repo_tools import release_assets, release_validation, staged_benchmark

        target = ReleaseTarget("example/project", "v1.2.3", 9, "a" * 40, "v1.2.3")
        asset = {"id": 14, "name": "sample.tar.gz", "size": 1, "state": "uploaded", "digest": "sha256:" + hashlib.sha256(b"x").hexdigest()}
        record = {"size": 1, "sha256": asset["digest"][7:]}
        transfer = json.dumps(
            {
                "schema": "research-repo-tools/release-asset-batch/v1",
                "state": "complete",
                "target": json.loads(serialize_release_target(target)),
                "dependencies_sha256": "0" * 64,
                "assets": {asset["name"]: {"id": 14, **record}},
                "inputs": {asset["name"]: record},
            }
        )
        inputs = {"tag": target.tag, "transfer": transfer, "digest": hashlib.sha256(transfer.encode()).hexdigest()}
        root = self.root.resolve()
        event, output = root / "event.json", root / "output"
        event.write_bytes(json.dumps({"inputs": inputs}).encode())
        output.write_bytes(b"")
        for name, value in {
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REPOSITORY": target.repository,
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_EVENT_PATH": str(event),
            "GITHUB_SHA": target.commit,
            "GITHUB_REF": "refs/tags/v1.2.3",
            "GITHUB_OUTPUT": str(output),
        }.items():
            monkeypatch.setenv(name, value)
        release = dict(
            id=9,
            url="https://api.github.com/repos/example/project/releases/9",
            tag_name=target.tag,
            name=target.tag,
            draft=True,
            immutable=False,
            prerelease=False,
            assets=[],
        )
        annotations = [c * 40 for c in "bcdef"]
        requests, sleeps, downloads = [], [], []
        fetch = operation == "receive-benchmark"
        # On the longest confirmation path, every earlier read succeeds only
        # on its final attempt. Charge each attempt its entire allowance.
        slow_confirmation = not fetch and status == 503
        args = ["--root", str(self.root), "release", "workflow", operation, "--repository", target.repository]
        if fetch:
            args.extend(["--directory", str(root / "incoming")])

        def read(program, arguments, *, cwd, timeout):
            assert program == "gh" and cwd.samefile(self.root)
            endpoint = arguments[-1].removeprefix("repos/example/project/")
            requests.append(endpoint)
            assert timeout == 600
            if slow_confirmation and endpoint != "git/tags/" + annotations[-1] and requests.count(endpoint) < 3:
                raise subprocess.TimeoutExpired(arguments, timeout)
            match endpoint:
                case "releases/9":
                    body = release
                case "releases/9/assets?per_page=100":
                    body = [[asset]]
                case "git/ref/tags/v1.2.3":
                    obj = {"type": "commit", "sha": target.commit} if fetch and not downloads else {"type": "tag", "sha": annotations[0]}
                    body = {"ref": "refs/tags/v1.2.3", "object": obj}
                case _:
                    index = annotations.index(endpoint.removeprefix("git/tags/"))
                    if index == 4:
                        raise subprocess.CalledProcessError(1, arguments, stderr=f"HTTP {status}".encode())
                    body = {"sha": annotations[index], "object": {"type": "tag", "sha": annotations[index + 1]}}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(body).encode())

        def download(root, repository, identifier, limit, timeout, environment):
            downloads.append((identifier, timeout))
            return b"x"

        monkeypatch.setattr(release_assets, "run_command_bytes", read)
        monkeypatch.setattr(release_assets, "_download_once", download)
        clock = SimpleNamespace(sleep=sleeps.append, monotonic=lambda: len(requests) * 600 + sum(sleeps))
        monkeypatch.setattr(release_validation, "time", clock)
        monkeypatch.setattr(staged_benchmark, "time", clock)
        assert cli.main(args) == 1
        assert requests.count("git/tags/" + annotations[-1]) == attempts
        if slow_confirmation:
            assert sleeps == [1, 2] * 8
            assert clock.monotonic() == 8 * (3 * 600 + 3)
        else:
            assert sleeps == ([1, 2] if attempts == 3 else [])
        assert output.read_bytes() == (b"transient_read=true\n" if attempts == 3 else b"")
        assert downloads == ([(14, 600)] if fetch else [])
        assert not (self.root / "incoming").exists()

    def test_visibility_cli_checks_completed_assets_and_checksum_without_a_checkout(self):
        repository, tag, name = "example/project", "v1.2.3", "benchmark-1.2.3.tar.gz"
        version_url = "https://crates.io/api/v1/crates/sample/1.2.3"
        target = ReleaseTarget(repository, tag, 9, "a" * 40, tag)
        (self.root / "target.json").write_bytes(serialize_release_target(target))
        release = {
            "id": 9,
            "url": f"https://api.github.com/repos/{repository}/releases/9",
            "tag_name": tag,
            "name": tag,
            "draft": False,
            "immutable": True,
            "prerelease": False,
            "assets": [],
        }
        asset = {"id": 14, "name": name, "size": 24, "state": "uploaded"}
        checksum = "b" * 64
        version = json.dumps({"version": {"crate": "sample", "num": "1.2.3", "yanked": False, "checksum": checksum}}).encode()

        def github(program, arguments, *, cwd, **kwargs):
            assert program == "gh"
            assert cwd.samefile(self.root)
            match arguments:
                case ["release", "view", "v1.2.3", "--repo", "example/project", "--json", "databaseId,tagName"]:
                    body = {"databaseId": 9, "tagName": tag}
                case ["api", "repos/example/project/releases/9"]:
                    body = release
                case ["api", "--paginate", "--slurp", "repos/example/project/releases/9/assets?per_page=100"]:
                    body = [[asset]]
                case ["api", "repos/example/project/git/ref/tags/v1.2.3"]:
                    body = {"ref": f"refs/tags/{tag}", "object": {"type": "commit", "sha": target.commit}}
                case _:
                    raise AssertionError(arguments)
            return subprocess.CompletedProcess(arguments, 0, json.dumps(body).encode(), b"")

        args = [
            "--root",
            str(self.root),
            "release",
            "visibility",
            tag,
            "--repository",
            repository,
            "--registry",
            "crates-io",
            "--package",
            "sample",
            "--required-asset",
            name,
            "--target",
            "target.json",
            "--attempts",
            "2",
            "--interval",
            "0",
        ]
        with (
            substitute("research_repo_tools.release_assets.run_command_bytes", Recorder(github)) as provider,
            substitute(
                "research_repo_tools._registry_requests._request",
                Recorder(scripted([urllib.error.HTTPError(version_url, 404, "missing", Message(), None), version])),
            ) as registry_get,
            substitute("research_repo_tools._registry_requests._requested_at", None),
            substitute("research_repo_tools._registry_requests.time.sleep", returns(None)),
            substitute("research_repo_tools.dependency_provenance.check_release_dependencies", raises(AssertionError("unexpected dependency check"))),
            substitute("research_repo_tools.changelog.notes", raises(AssertionError("unexpected notes generation"))),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            assert cli.main(args) == 0
            assert checksum in output.getvalue()
            assert [call.args[0] for call in registry_get.calls] == [version_url, version_url]
            assert len(provider.calls) == 8

            asset["state"] = "starter"
            registry_get.calls.clear()
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                assert cli.main(args) == 1
            assert not registry_get.calls
            assert "empty or incomplete" in errors.getvalue()

            asset["state"] = "uploaded"
            registry_get.action = scripted([b"{"])
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                assert cli.main(args) == 1
            assert len(registry_get.calls) == 1
            assert "malformed JSON" in errors.getvalue()

    def test_captured_draft_id_is_preserved_through_publication_and_event_gate(self, subtests):
        class CapturedTarget(ReleaseTarget):
            def __bool__(self) -> bool:
                return False

        settings = self.settings("pypi", **{"expected-title": "tag", "generated-notes": True, "require-immutable": True})
        sha = "a" * 40
        target = CapturedTarget("example/project", "v1.2.3", 9, sha, "v1.2.3")
        draft = GitHubRelease("example/project", "v1.2.3", 9, True, False, False, (), title="v1.2.3", body="notes\n")
        with (
            substitute("research_repo_tools.release_publishing._check_release_source", returns(sha)),
            substitute("research_repo_tools.release_publishing.run_git_command", returns(subprocess.CompletedProcess([], 0, sha, ""))),
            substitute("research_repo_tools.changelog.notes", returns(("notes\n", self.root / "CHANGELOG.md", "heading"))),
            substitute("research_repo_tools.release_publishing.lookup_release", Recorder(returns(replace(draft, identifier=10)))) as lookup,
            substitute("research_repo_tools.release_publishing.revalidate_release_target", returns(draft)),
            substitute("research_repo_tools.release_workflow._released_workflow_policy", returns(None)),
            substitute("research_repo_tools.release_publishing._publish_release", Recorder(returns(replace(draft, draft=False, immutable=True)))) as publish,
        ):
            with contextlib.redirect_stdout(io.StringIO()) as progress, pytest.raises(ValueError):
                publish_reviewed_release(settings, "v1.2.3", target=target)
            assert progress.getvalue().splitlines() == ["Running initial checks on release metadata, CI results, and the GitHub draft."]
            assert not publish.calls
            lookup.action = returns(draft)
            with pytest.raises(ValueError, match="reviewed inventory"):
                publish_reviewed_release(settings, "v1.2.3", target=target, expected_assets=frozenset({("crate", 99, 10, "1" * 64)}))
            assert not publish.calls
            publish_reviewed_release(settings, "v1.2.3", target=target)
            assert publish.calls == [expected_call(settings.root, target)]

            def publish_then_lose_notes(*_args):
                (self.root / "notes-unavailable").touch()
                return replace(draft, draft=False, immutable=True)

            def read_notes(*_args, **_kwargs):
                if (self.root / "notes-unavailable").exists():
                    raise OSError("notes unavailable")
                return "notes\n", self.root / "CHANGELOG.md", "heading"

            with (
                substitute("research_repo_tools.changelog.notes", read_notes),
                substitute("research_repo_tools.release_publishing._publish_release", publish_then_lose_notes),
                pytest.raises(ReleasePublicationUnknownError, match="inspect before retrying"),
            ):
                publish_reviewed_release(settings, "v1.2.3", target=target)
            lookup.action = returns(replace(draft, identifier=10, draft=False, immutable=True))
            with pytest.raises(ValueError):
                check_reviewed_release(settings, "v1.2.3", event=ReviewedRelease("v1.2.3", sha, 10), target=target)
            lookup.action = returns(replace(draft, draft=False, immutable=True))
            assert check_reviewed_release(settings, "v1.2.3", event=ReviewedRelease("v1.2.3", sha, 9), target=target).identifier == 9
            for changed in (replace(target, commit="b" * 40), replace(target, repository="other/project"), replace(target, tag="v1.2.4")):
                with subtests.test(target=changed), pytest.raises(ValueError):
                    check_reviewed_release(settings, "v1.2.3", target=changed)

    def test_installed_cli_final_verification_keeps_target_relative_to_explicit_root(self):
        target = ReleaseTarget("example/project", "v1.2.3", 9, "a" * 40, "v1.2.3")
        (self.root / "captured.json").write_bytes(serialize_release_target(target))
        with substitute("research_repo_tools.release_publishing.verify_publication", Recorder()) as verify, contextlib.redirect_stdout(io.StringIO()):
            assert cli.main(["--root", str(self.root), "release", "verify", "v1.2.3", "--target", "captured.json"]) == 0
        assert verify.calls[-1].kwargs["target"] == target
        assert verify.calls[-1].args[0].root.samefile(self.root)
        with substitute("research_repo_tools.release_publishing.publish_reviewed_release", Recorder()) as publish, contextlib.redirect_stdout(io.StringIO()):
            assert cli.main(["--root", str(self.root), "release", "publish", "v1.2.3", "--target", "captured.json", "--approve"]) == 0
        assert publish.calls[-1].kwargs["target"] == target

    def published_event_environment(self):
        event = self.root / "event.json"
        event.write_bytes(
            b'{"action":"published","repository":{"full_name":"example/project"},"release":{"id":9,"tag_name":"v1.2.3","draft":false,"prerelease":false}}'
        )
        return {
            "GITHUB_EVENT_NAME": "release",
            "GITHUB_REPOSITORY": "example/project",
            "GITHUB_EVENT_PATH": str(event),
            "GITHUB_SHA": "a" * 40,
            "GITHUB_REF": "refs/tags/v1.2.3",
        }

    def test_cli_target_reads_are_bounded_before_parsing_or_release_effects(self, subtests):
        target = self.root / "large target café.json"
        target.write_bytes(b" " * (2 * 1024 * 1024))
        original_open = Path.open
        reads = []

        @contextlib.contextmanager
        def tracked_open(path, *args, **kwargs):
            with original_open(path, *args, **kwargs) as stream:
                if path.samefile(target):
                    original_read = stream.read

                    def bounded_read(size=-1):
                        assert size > 0, "target must never be read without a byte bound"
                        assert size <= 1024 * 1024 + 1
                        payload = original_read(size)
                        reads.append(len(payload))
                        return payload

                    with attribute(stream, "read", bounded_read):
                        yield stream
                else:
                    yield stream

        environment = self.published_event_environment()
        commands = []
        for action, handler in (("gate", "check_reviewed_release"), ("publish", "publish_reviewed_release"), ("verify", "verify_publication")):
            arguments = ["release", action, "v1.2.3", "--target", target.name]
            if action == "publish":
                arguments.append("--approve")
            commands.append((arguments, f"research_repo_tools.release_publishing.{handler}"))
        commands.append(
            (
                ["performance", "release-upload", "example/project", "v1.2.3", "asset.tar.gz", "--target", target.name],
                "research_repo_tools.release_assets.publish_release_asset",
            )
        )
        (self.root / "assets.toml").write_bytes(b'schema=1\nrepository="example/project"\n')
        for operation in ("verify", "upload"):
            arguments = [
                "release",
                "assets",
                operation,
                "assets.toml",
                "--checkout",
                str(self.root),
                "--commit",
                "a" * 40,
                "--tag",
                "v1.2.3",
                "--target",
                target.name,
            ]
            if operation == "upload":
                arguments.extend(["--asset", "asset.tar.gz", "--approve"])
            commands.append((arguments, "research_repo_tools.release_interfaces.revalidate_release_target"))
        for arguments, handler in commands:
            with (
                subtests.test(arguments=arguments),
                temporary_mapping(os.environ, environment),
                attribute(Path, "open", tracked_open),
                substitute("research_repo_tools.release_assets.parse_release_target", Recorder()) as parse,
                substitute("research_repo_tools.dependency_provenance.check_release_dependencies", returns(None)),
                substitute("research_repo_tools.release_interfaces.resolve_revision", returns("a" * 40)),
                substitute("research_repo_tools.release_interfaces.require_release_checkout", returns(None)),
                substitute(handler, Recorder()) as effect,
                pytest.raises(ValueError, match="release target exceeds the byte limit"),
            ):
                cli.run(cli.parser().parse_args(arguments), self.settings("pypi"))
            assert len(parse.calls) == 0
            assert not effect.calls
        assert reads == [1024 * 1024 + 1] * len(commands)

    def test_cli_release_handlers_preserve_optional_and_maximum_size_targets(self, subtests):
        target = ReleaseTarget("example/project", "v1.2.3", 9, "a" * 40, "v1.2.3")
        (self.root / "captured.json").write_bytes(serialize_release_target(target).ljust(1024 * 1024, b" "))
        environment = self.published_event_environment()
        for action, handler in (("gate", "check_reviewed_release"), ("publish", "publish_reviewed_release"), ("verify", "verify_publication")):
            for selected in (False, True):
                arguments = ["release", action, "v1.2.3"]
                if action == "publish":
                    arguments.append("--approve")
                if selected:
                    arguments.extend(["--target", "captured.json"])
                with (
                    subtests.test(action=action, selected=selected),
                    temporary_mapping(os.environ, environment),
                    substitute(f"research_repo_tools.release_publishing.{handler}", Recorder()) as effect,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    assert cli.run(cli.parser().parse_args(arguments), self.settings("pypi")) == 0
                assert len(effect.calls) == 1
                assert effect.calls[-1].kwargs.get("target") == (target if selected else None)
                if not selected and action != "verify":
                    assert "target" not in effect.calls[-1].kwargs

    def test_declared_release_assertions_preserve_note_content_and_lifecycle(self, subtests):
        settings = self.settings("pypi", **{"expected-title": "tag", "generated-notes": True, "require-immutable": True})
        sha = "a" * 40
        release = GitHubRelease("example/project", "v1.2.3", 9, False, True, False, (), title="v1.2.3", body="- Authored notes.\n")
        remote = {
            "": {"full_name": "example/project", "default_branch": "main"},
            "branches/main": {"name": "main", "protected": True},
            f"compare/{sha}...main": {"status": "identical"},
            f"commits/{sha}/check-runs?filter=latest&per_page=100": [
                {
                    "total_count": 1,
                    "check_runs": [
                        {"id": 7, "name": "native", "app": {"id": 15368}, "head_sha": sha, "status": "completed", "conclusion": "success"},
                    ],
                }
            ],
        }
        with (
            substitute("research_repo_tools.release_publishing.check_metadata", returns(None)),
            substitute("research_repo_tools.release_publishing.require_release_checkout", returns(None)),
            substitute("research_repo_tools.release_publishing.run_git_command", returns(subprocess.CompletedProcess([], 0, sha, ""))),
            substitute("research_repo_tools.release_publishing._remote_commit", returns(sha)),
            substitute("research_repo_tools.release_publishing._api", lambda root, repo, endpoint, **kwargs: remote[endpoint]),
            substitute("research_repo_tools.changelog.notes", returns(("- Authored notes.\n", self.root / "CHANGELOG.md", "heading"))),
        ):
            for body in ("- Authored notes.", "- Authored notes.\n", "- Authored notes.\r\n"):
                current = replace(release, body=body)
                with subtests.test(body=body), substitute("research_repo_tools.release_publishing.lookup_release", returns(current)):
                    assert check_reviewed_release(settings, "v1.2.3") == current
            for changed in (
                replace(release, title="changed"),
                replace(release, title=None),
                replace(release, body=None),
                replace(release, body="- Authored notes. \n"),
                replace(release, body="- Authored notes.\n\n"),
                replace(release, body="- Authored\rnotes.\n"),
                replace(release, immutable=False),
                replace(release, immutable=None),
                replace(release, immutable=1),
            ):
                with subtests.test(changed=changed), substitute("research_repo_tools.release_publishing.lookup_release", returns(changed)):
                    with pytest.raises(ValueError):
                        check_reviewed_release(settings, "v1.2.3")
            for immutable in (False, True):
                draft = replace(release, draft=True, immutable=immutable)
                with subtests.test(immutable=immutable), substitute("research_repo_tools.release_publishing.lookup_release", returns(draft)):
                    if immutable:
                        with pytest.raises(ValueError):
                            check_reviewed_release(settings, "v1.2.3", draft=True)
                    else:
                        assert check_reviewed_release(settings, "v1.2.3", draft=True) == draft

    def test_final_publication_assertions_reject_drift_before_effect_and_after_registry(self, subtests):
        settings = self.settings("pypi", **{"expected-title": "tag", "generated-notes": True, "require-immutable": True})
        sha = "a" * 40
        draft = GitHubRelease("example/project", "v1.2.3", 9, True, False, False, (), title="v1.2.3", body="notes\n")
        with (
            substitute("research_repo_tools.release_publishing.run_git_command", returns(subprocess.CompletedProcess([], 0, sha, ""))),
            substitute("research_repo_tools.release_publishing._check_release_source", returns(sha)),
            substitute("research_repo_tools.release_publishing.lookup_release", returns(draft)),
            substitute("research_repo_tools.release_publishing.revalidate_release_target", returns(replace(draft, body="edited"))),
            substitute("research_repo_tools.changelog.notes", returns(("notes\n", self.root / "CHANGELOG.md", "heading"))),
            substitute("research_repo_tools.release_publishing._publish_release", Recorder()) as publish,
        ):
            with pytest.raises(ValueError, match="generated changelog"):
                publish_reviewed_release(settings, "v1.2.3")
            assert not publish.calls
        published = replace(draft, draft=False, immutable=True)
        for changed in (replace(published, identifier=10), replace(published, body="edited"), replace(published, immutable=False)):
            with (
                subtests.test(changed=changed),
                substitute("research_repo_tools.release_publishing.lookup_release", scripted([published, changed])),
                substitute("research_repo_tools.release_publishing._remote_commit", returns(sha)),
                substitute(
                    "research_repo_tools.release_publishing.wait_for_version",
                    returns(registry.RegistryVersion(package="sample", version="1.2.3", status="published-pypi")),
                ),
                substitute("research_repo_tools.changelog.notes", returns(("notes\n", self.root / "CHANGELOG.md", "heading"))),
            ):
                with pytest.raises(ValueError):
                    verify_publication(settings, "v1.2.3", target=ReleaseTarget("example/project", "v1.2.3", 9, sha))

    def test_release_assets_bind_upload_state_to_provider_identity(self, subtests):
        one = ReleaseAsset("one", 7, 32, "a" * 64, "uploaded")
        two = ReleaseAsset("two", 8, 0, None, "starter")
        release = GitHubRelease(
            "example/project", "v1.2.3", 9, True, False, False, (one.identity, two.identity), asset_states=((8, "starter"), (7, "uploaded"))
        )
        assert release.asset_records == (one, two)
        assert release.asset_states == ((7, "uploaded"), (8, "starter"))
        assert release.uploaded_assets == {one.identity}
        assert replace(release) == release
        changed = replace(release, assets=((one.name, 10, one.size, one.digest),))
        assert changed.asset_states == ()
        assert not changed.uploaded_assets
        assert replace(release, assets=()).asset_records == ()
        assert replace(release, asset_states=((8, "uploaded"),)).uploaded_assets == {two.identity}
        for states in (((7, "uploaded"), (7, "starter")), ((11, "uploaded"),), ((7, "unknown"),)):
            with subtests.test(states=states), pytest.raises(ValueError):
                replace(release, asset_states=states)
        with pytest.raises(ValueError, match="duplicate release asset"):
            replace(release, asset_records=(one, replace(two, identifier=7)))
        with pytest.raises(TypeError, match="explicit asset inventory"):
            GitHubRelease("example/project", "v1.2.3", 9, True, False, False)
        for invalid in ({"identifier": True}, {"identifier": 0}, {"size": -1}):
            with subtests.test(invalid=invalid), pytest.raises(ValueError, match="identity or size"):
                replace(one, **invalid)
        with pytest.raises(ValueError, match="upload state"):
            replace(one, state=cast(Any, "unknown"))
        with pytest.raises(ValueError, match="digest"):
            replace(one, digest="invalid")
        assert release.assets == (one.identity, two.identity)

    def test_configured_publication_requires_a_completed_asset_upload(self):
        settings = self.settings("pypi", **{"required-assets": ["sample-{version}.tgz"]})
        tag = "v1.2.3"
        draft = GitHubRelease("example/project", tag, 9, True, False, False, (("sample-1.2.3.tgz", 2, 20, None),), asset_states=((2, "starter"),))
        with (
            substitute("research_repo_tools.release_publishing.run_git_command", returns(subprocess.CompletedProcess([], 0, "a" * 40))),
            substitute("research_repo_tools.release_publishing._check_release_source", returns("a" * 40)),
            substitute("research_repo_tools.release_publishing.lookup_release", Recorder(returns(draft))) as lookup,
            substitute("research_repo_tools.release_publishing.revalidate_release_target", raises(AssertionError("incomplete upload passed the draft gate"))),
            substitute("research_repo_tools.release_publishing._publish_release", Recorder()) as publish,
            substitute("research_repo_tools.release_publishing.wait_for_version", Recorder()) as registry_lookup,
        ):
            with pytest.raises(ValueError, match=r"sample-1\.2\.3\.tgz.*incomplete"):
                publish_reviewed_release(settings, tag)
            assert not publish.calls
            lookup.action = returns(replace(draft, draft=False))
            with pytest.raises(ValueError, match=r"sample-1\.2\.3\.tgz.*incomplete"):
                verify_publication(settings, tag)
            assert not registry_lookup.calls

    def test_one_shot_required_checks_cannot_disappear_before_enforcement(self):
        checks = iter((RequiredCheck("native", 1),))
        with pytest.raises(ValueError, match=r"required check 'native' \(app ID 1\): missing"):
            require_checks([{"total_count": 0, "check_runs": []}], "a" * 40, checks)

    def test_all_unmet_checks_have_actionable_exact_commit_diagnostics(self):
        sha = "a" * 40
        checks = tuple(RequiredCheck(name, 15368) for name in ("running", "queued", "failed", "cancelled", "missing", "ambiguous", "wrong-provider", "passed"))
        runs = []
        for name, status, conclusion, provider in (
            ("running", "in_progress", None, 15368),
            ("queued", "queued", None, 15368),
            ("failed", "completed", "failure", 15368),
            ("cancelled", "completed", "cancelled", 15368),
            ("ambiguous", "completed", "success", 15368),
            ("ambiguous", "completed", "success", 15368),
            ("wrong-provider", "completed", "success", 27),
            ("wrong-provider", "queued", None, 28),
            ("passed", "completed", "success", 15368),
        ):
            identifier = len(runs) + 1
            runs.append(
                {
                    "id": identifier,
                    "name": name,
                    "app": {"id": provider},
                    "head_sha": sha,
                    "status": status,
                    "conclusion": conclusion,
                    "html_url": f"https://github.com/example/project/runs/{identifier}?token=secret",
                }
            )
        with pytest.raises(ValueError) as caught:
            require_checks([{"total_count": len(runs), "check_runs": runs}], sha, checks)
        message = str(caught.value)
        assert sha in message
        for name in ("running", "queued", "failed", "cancelled", "missing", "ambiguous", "wrong-provider"):
            assert f"required check '{name}' (app ID 15368)" in message
        assert "pending/running" in message
        assert "status='in_progress', conclusion=None" in message
        assert "conclusion='cancelled'" in message
        wrong_provider = next(line for line in message.splitlines() if "required check 'wrong-provider'" in line)
        assert "missing; same name observed from app IDs [27, 28]" in wrong_provider
        assert "check ID 7, status='completed', conclusion='success', https://github.com/example/project/runs/7" in wrong_provider
        assert "check ID 8, status='queued', conclusion=None, https://github.com/example/project/runs/8" in wrong_provider
        assert "ambiguous (2 results)" in message
        assert "https://github.com/example/project/runs/1" in message
        assert "Wait for the existing run to succeed, then manually retry" in message
        assert "secret" not in message
        assert "required check 'passed'" not in message

    @pytest.fixture(autouse=True)
    def prepare_publishing_consumer(self, resources):
        self.temporary = tempfile.TemporaryDirectory(prefix="published consumer café ")
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def settings(self, registry_name, **fields):
        return config.parse(
            {
                "publishing": {
                    "registry": registry_name,
                    "package": "sample",
                    "repository": "example/project",
                    "required-checks": [{"name": "native", "app-id": 15368}],
                    **fields,
                }
            },
            root=self.root,
        )

    def test_release_assertions_load_from_standalone_and_pyproject_toml(self, subtests):
        policy = (
            'registry="pypi"\npackage="sample"\nrepository="example/project"\n'
            'required-checks=[{name="native",app-id=15368}]\n'
            'expected-title="tag"\ngenerated-notes=true\nrequire-immutable=true\n'
        )
        for filename, section in (("research.toml", "publishing"), ("pyproject.toml", "tool.research-repo-tools.publishing")):
            with subtests.test(filename=filename):
                path = self.root / filename
                path.write_text(f"[{section}]\n" + policy, encoding="utf-8", newline="\n")
                settings = config.load(path, root=self.root).publishing
                assert settings is not None
                assert settings.expected_title == "tag"
                assert settings.generated_notes is True
                assert settings.require_immutable is True

    def test_release_assertions_reject_invalid_public_configuration_values(self, subtests):
        for field, value in (
            ("expected-title", "release"),
            ("generated-notes", 1),
            ("generated-notes", "true"),
            ("require-immutable", 0),
            ("require-immutable", "false"),
        ):
            diagnostic = "expected-title must be 'tag'" if field == "expected-title" else "must be booleans"
            with subtests.test(field=field, value=value), pytest.raises(ValueError, match=diagnostic):
                self.settings("pypi", **{field: value})

    def test_release_gate_rejects_hidden_checkout_changes_before_remote_queries(self, subtests):
        sha = "a" * 40
        (self.root / "pyproject.toml").write_bytes(b'[project]\nname="sample"\nversion="1.2.3"\n')
        (self.root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Authored notes.\n")
        release = GitHubRelease("example/project", "v1.2.3", 9, False, False, False, ())
        remote = {
            "": {"full_name": "example/project", "default_branch": "main"},
            "branches/main": {"name": "main", "protected": True},
            f"compare/{sha}...main": {"status": "identical"},
            f"commits/{sha}/check-runs?filter=latest&per_page=100": [
                {
                    "total_count": 1,
                    "check_runs": [{"id": 7, "name": "native", "app": {"id": 15368}, "head_sha": sha, "status": "completed", "conclusion": "success"}],
                }
            ],
        }
        for damage in (None, "assume-unchanged", "skip-worktree", "child-index", "submodule", "head"):
            heads = []

            def git(command, args, **kwargs):
                assert Path(command).is_absolute()
                assert "--no-optional-locks" in args
                assert "core.fsmonitor=false" in args
                if "rev-parse" in args:
                    heads.append(True)
                    output = ("b" * 40 if damage == "head" and len(heads) > 1 else sha).encode()
                elif "ls-files" in args:
                    output = {"assume-unchanged": b"h tracked\0", "skip-worktree": b"S tracked\0"}.get(damage, b"H tracked\0")
                elif "submodule" in args:
                    output = b"h child\0" if damage == "child-index" else b"H child\0"
                elif "status" in args:
                    assert "--ignore-submodules=none" in args
                    output = b" M child\0" if damage == "submodule" else b""
                else:
                    pytest.fail(f"unexpected Git command: {args}")
                return subprocess.CompletedProcess(args, 0, output, b"")

            with (
                subtests.test(damage=damage),
                substitute("research_repo_tools.release_publishing.run_git_command", returns(subprocess.CompletedProcess([], 0, sha, ""))),
                substitute("research_repo_tools.release_assets.run_command_bytes", git),
                substitute("research_repo_tools.release_publishing._remote_commit", Recorder(returns(sha))) as remote_commit,
                substitute("research_repo_tools.release_publishing._api", lambda root, repo, endpoint, **kwargs: remote[endpoint]),
                substitute("research_repo_tools.release_publishing.lookup_release", returns(release)),
            ):
                if damage is None:
                    assert check_reviewed_release(self.settings("pypi"), "v1.2.3") == release
                else:
                    with pytest.raises(ValueError, match="observed release checkout"):
                        check_reviewed_release(self.settings("pypi"), "v1.2.3")
                    assert not remote_commit.calls

    def test_normalize_interrupt_restores_original_changelog(self):
        path = self.root.resolve() / "CHANGELOG.md"
        original = b"# Changelog\r\n\r\n- Existing entry\r\n\r\n"
        path.write_bytes(original)
        replace = Path.replace
        interrupt = KeyboardInterrupt("after changelog replacement")

        def interrupted_replace(source, destination):
            result = replace(source, destination)
            if source.suffix == ".tmp" and Path(destination) == path:
                raise interrupt
            return result

        with attribute(Path, "replace", interrupted_replace), pytest.raises(KeyboardInterrupt) as caught:
            cli.main(["--root", str(self.root), "changelog", "normalize"])
        assert caught.value is interrupt
        assert path.read_bytes() == original
        assert set(self.root.iterdir()) == {self.root / path.name}

    def test_installed_sync_changelog_date_preserves_unicode_prose_and_exact_bytes(self, subtests):
        (self.root / "pyproject.toml").write_text('[project]\nname="sample"\nversion="1.2.3"\n', encoding="utf-8", newline="\n")
        (self.root / "CITATION.cff").write_text("version: 1.2.3\ndate-released: 2026-09-07\n", encoding="utf-8", newline="\n")
        path = self.root / "CHANGELOG.md"
        source = (
            "# Changelog\n\nPreserve pre\u2028amble.\n\n## [Unreleased]\n\n- Earlier body\x85text\u2029continues.\n\n"
            "## [1.2.3](https://example.org/v1.2.3) - 2000-01-01\n\n- Target notes."
        )
        for newline in ("\n", "\r\n"):
            for final_newline in (False, True):
                with subtests.test(newline=newline, final_newline=final_newline):
                    text = (source + ("\n" if final_newline else "")).replace("\n", newline)
                    path.write_bytes(text.encode("utf-8"))
                    before = {item: item.read_bytes() for item in self.root.iterdir()}
                    before[path] = text.replace(" - 2000-01-01", " - 2026-09-07").encode("utf-8")
                    args = ["v1.2.3", "--repo-root", str(self.root), "--sync-changelog-date"]
                    assert update_release.main(args) == 0
                    assert {item: item.read_bytes() for item in self.root.iterdir()} == before
                    assert update_release.main(args) == 0
                    assert {item: item.read_bytes() for item in self.root.iterdir()} == before

    def test_installed_generation_applies_dates_after_unicode_separators(self, subtests):
        policy = self.root / "research.toml"
        policy.write_text('[changelog]\nowner="example"\nrepository="project"\n', encoding="utf-8", newline="\n")
        path = self.root / "CHANGELOG.md"
        original = "# Changelog\n\n## [1.2.2] - 2026-09-06\n\n- Previous.\n\n## [1.2.1] - 2026-09-05\n\n- First.\n"
        generated = (
            "# Changelog\n\nPreserve pre\u2028amble.\n\n## [1.2.3] - 2000-01-01\n\n"
            "- Latest body\x85text\u2029continues.\n\n## [1.2.2] - 2000-01-02\n\n- Previous.\n\n## [1.2.1]"
        )
        expected = generated.replace(" - 2000-01-01", " - 2026-09-07").replace(" - 2000-01-02", " - 2026-09-06") + " - 2026-09-05\n"
        args = ["--config", str(policy), "changelog", "generate", "--tag", "v1.2.3", "--date", "2026-09-07"]
        for newline in ("\n", "\r\n"):
            with subtests.test(newline=newline):
                path.write_bytes(original.encode("utf-8"))
                with substitute(
                    "research_repo_tools.changelog.run_safe_command", returns(subprocess.CompletedProcess([], 0, generated.replace("\n", newline), ""))
                ):
                    assert changelog.generate(config.load(policy), tag="v1.2.3", released="2026-09-07", dry_run=True) == expected
                    assert path.read_bytes() == original.encode("utf-8")
                    assert cli.main(args) == 0
                    assert path.read_bytes() == expected.encode("utf-8")
                    assert cli.main(["--config", str(policy), "changelog", "generate"]) == 0
                    assert path.read_bytes() == expected.encode("utf-8")

    def test_installed_version_diagnostic_keeps_heading_text_after_unicode_separators(self):
        (self.root / "pyproject.toml").write_text('[project]\nname="sample"\nversion="1.2.3"\n', encoding="utf-8", newline="\n")
        path = self.root / "CHANGELOG.md"
        heading = "## [1.2.2] - 2026-09-06"
        source = f"# Changelog\n\nBefore\u2028heading.\n\n## [Unreleased]\n\n- Earlier\x85body\u2029text.\n\n{heading}\n"
        path.write_bytes(source.replace("\n", "\r\n").encode("utf-8"))
        mismatches = release_metadata.find_version_mismatches(self.root)
        assert len(mismatches) == 1
        reference = mismatches[0].reference
        assert reference.kind == release_metadata.ReferenceKind.CHANGELOG
        assert reference.line == 9
        assert reference.text == heading

    def test_installed_normalization_preserves_literal_email_entities(self):
        path = self.root / "CHANGELOG.md"
        source = (
            "# Changelog\n\n## [Unreleased]\n\n### Changed\n\n"
            "- Keep `&lt;single@example.com&gt;` and ``&lt;multi@example.com&gt;\nand `nested` &lt;other@example.com&gt;``.\n\n"
            "```text\nCo-Authored-By: Code &lt;fenced@example.com&gt;\n```\n\n"
            "| Literal |\n| --- |\n| &lt;table@example.com&gt; |\n\n"
            "Co-Authored-By: Dev &lt;author@example.com&gt;\n"
        )
        path.write_bytes(source.replace("\n", "\r\n").encode("utf-8"))
        expected = source.replace("&lt;author@example.com&gt;", "<author@example.com>").encode("utf-8")
        args = ["--root", str(self.root), "changelog", "normalize"]
        assert cli.main(args) == 0
        assert path.read_bytes() == expected
        assert cli.main(args) == 0
        assert path.read_bytes() == expected

    def test_installed_normalizer_preserves_a_linked_detail_and_its_code(self):
        from markdown_it import MarkdownIt

        path = self.root / "CHANGELOG.md"
        url = "https://github.com/example/project"
        commit = f"[`abcdef0`]({url}/commit/abcdef0)"
        source = (
            f"# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- First {commit}\n\n  #### Example\n\n"
            f"  - See [#2]({url}/pull/2) and {commit}\n\n        ```text\n          literal\n        ```\n\n- Next {commit}\n"
        )
        path.write_bytes(source.replace("\n", "\r\n").encode())
        args = ["--root", str(self.root), "changelog", "normalize"]
        assert cli.main(args) == 0
        result = path.read_bytes()
        text = result.decode()
        assert "### Merged Pull Requests" not in text
        assert f"\n---\n\n- Next {commit}" in text
        assert text.count("\n---\n") == 1
        blocks = MarkdownIt("commonmark").parse(text)
        assert [block.content for block in blocks if block.type == "code_block"] == ["```text\n  literal\n```\n"]
        assert cli.main(args) == 0
        assert path.read_bytes() == result

    def test_generated_archive_has_its_own_heading_targets(self):
        history = (
            "# Changelog\n\n## [2.0.0]\n\n### Added\n\n#### Verify\n\nSee [the second check](docs/archives/changelog/1.0.md#verify-1).\n\n"
            "## [1.0.0]\n\n### Added\n\n#### Verify\n\nFirst.\n\n#### Verify\n\nSecond.\n"
        )
        settings = config.parse({"changelog": {"owner": "example", "repository": "project"}}, root=self.root)
        archive = self.root / "docs/archives/changelog/1.0.md"
        with attribute(changelog, "_run_cliff", returns(history)):
            root = changelog.generate(settings)
            assert "docs/archives/changelog/1.0.md#verify-1" in root
            assert b"#### Verify\n\nFirst.\n\n#### Verify (1)\n\nSecond." in archive.read_bytes()

    def test_python_and_rust_final_metadata_and_cli_contract(self, subtests):
        for registry_name in ["pypi", "crates-io"]:
            with subtests.test(registry=registry_name):
                manifest = self.root / ("pyproject.toml" if registry_name == "pypi" else "Cargo.toml")
                manifest.write_text(
                    f'[{"project" if registry_name == "pypi" else "package"}]\nname="sample"\nversion="1.2.3"\n', encoding="utf-8", newline="\n"
                )
                (self.root / "CHANGELOG.md").write_bytes(b"# Changelog\r\n\r\n## [1.2.3] - 2026-09-01\r\n\r\n- Reviewed.\r\n")
                settings = self.settings(registry_name)
                before = manifest.read_bytes()
                check_metadata(settings, "v1.2.3")
                with contextlib.redirect_stdout(io.StringIO()):
                    assert cli.run(cli.parser().parse_args(["release", "check", "v1.2.3"]), settings) == 0
                    assert cli.run(cli.parser().parse_args(["release", "check", "v1.2.3", "--previous-release", "v1.2.2"]), settings) == 0
                with pytest.raises(ValueError, match="metadata validation failed"), contextlib.redirect_stderr(io.StringIO()):
                    cli.run(cli.parser().parse_args(["release", "check", "v1.2.3", "--previous-release", "v1.2.3"]), settings)
                with pytest.raises(ValueError):
                    check_metadata(settings, "v1.2.4")
                assert manifest.read_bytes() == before
                manifest.unlink()

    def test_github_only_automatic_package_names_follow_the_selected_manifest(self):
        settings = config.parse(
            {"publishing": {"package": "my-tool", "repository": "example/project", "required-checks": [{"name": "native", "app-id": 15368}]}},
            root=self.root,
        )
        (self.root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Reviewed.\n")
        (self.root / "pyproject.toml").write_bytes(b'[project]\nname="my_tool"\nversion="1.2.3"\n')
        check_metadata(settings, "v1.2.3")
        (self.root / "Cargo.toml").write_bytes(b'[package]\nname="my_tool"\nversion="1.2.3"\n')
        with pytest.raises(ValueError, match="manifest package differs"):
            check_metadata(settings, "v1.2.3")

    def test_github_only_trailing_underscore_is_valid_only_for_a_cargo_package(self):
        publishing = {"package": "sample_", "repository": "example/project", "required-checks": [{"name": "native", "app-id": 15368}]}
        (self.root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Reviewed.\n")
        cargo = self.root / "Cargo.toml"
        cargo.write_bytes(b'[package]\nname="sample_"\nversion="1.2.3"\n')
        settings = config.parse({"publishing": publishing}, root=self.root)
        check_metadata(settings, "v1.2.3")
        cargo.unlink()
        (self.root / "pyproject.toml").write_bytes(b'[project]\nname="sample_"\nversion="1.2.3"\n')
        with pytest.raises(ValueError, match="invalid"):
            check_metadata(settings, "v1.2.3")

    def test_release_event_and_paginated_exact_commit_evidence(self, subtests):
        sha = "a" * 40
        event = {
            "action": "published",
            "repository": {"full_name": "example/project"},
            "release": {"id": 9, "tag_name": "v1.2.3", "draft": False, "prerelease": False},
        }
        assert validate_event(event, "example/project", sha, "refs/tags/v1.2.3").commit == sha
        event["release"]["prerelease"] = True
        with pytest.raises(ValueError):
            validate_event(event, "example/project", sha, "refs/tags/v1.2.3")
        checks = (RequiredCheck("native", 15368),)
        run: dict[str, object] = {"id": 7, "name": "native", "app": {"id": 15368}, "head_sha": sha, "status": "completed", "conclusion": "success"}
        require_checks([{"total_count": 1, "check_runs": [run]}], sha, checks)
        run["conclusion"] = "failure"
        with pytest.raises(ValueError):
            require_checks([{"total_count": 1, "check_runs": [run]}], sha, checks)
        run["conclusion"] = "success"
        for provider, required_id in [(15368.0, 15368), (True, 1)]:
            with subtests.test(provider=provider):
                run["app"] = {"id": provider}
                with pytest.raises(ValueError):
                    require_checks([{"total_count": 1, "check_runs": [run]}], sha, (RequiredCheck("native", required_id),))

    def test_registry_rejects_ambiguous_nonfinite_and_deep_json(self, subtests):
        class Response(io.BytesIO):
            status = 200
            url = "https://crates.io/api/v1/crates/sample/1.2.3"

        version = b'"version":{"crate":"sample","num":"1.2.3","yanked":false,"checksum":"' + b"a" * 64 + b'"}'
        depth = sys.getrecursionlimit() + 100
        for extra in [b'"version":{},', b'"extra":NaN,', b'"extra":' + b"[" * depth + b"0" + b"]" * depth + b","]:
            with subtests.test(prefix=extra[:20]):

                def response(request, **kwargs):
                    assert request.full_url == Response.url
                    return Response(b"{" + extra + version + b"}")

                with substitute("research_repo_tools._registry_requests._OPENER.open", response):
                    with pytest.raises(registry.RegistryLookupError):
                        registry.lookup_version("crates-io", "sample", "1.2.3")

    def test_cli_gate_rejects_ambiguous_event_before_remote_checks(self):
        policy = self.root / "research.toml"
        policy.write_text(
            '[publishing]\nregistry="pypi"\npackage="sample"\nrepository="example/project"\nrequired-checks=[{name="native",app-id=15368}]\n',
            encoding="utf-8",
            newline="\n",
        )
        event = self.root / "event.json"
        event.write_bytes(
            b'{"action":"published","repository":{"full_name":"example/project"},'
            b'"release":{"id":9,"tag_name":"v1.2.3","draft":true,"draft":false,"prerelease":false}}'
        )
        environment = {
            "GITHUB_EVENT_NAME": "release",
            "GITHUB_REPOSITORY": "example/project",
            "GITHUB_EVENT_PATH": str(event),
            "GITHUB_SHA": "a" * 40,
            "GITHUB_REF": "refs/tags/v1.2.3",
        }
        stdout, stderr = io.StringIO(), io.StringIO()
        with temporary_mapping(os.environ, environment), substitute("research_repo_tools.release_publishing.check_reviewed_release", Recorder()) as gate:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                assert cli.main(["--config", str(policy), "release", "gate", "v1.2.3"]) == 1
        assert stdout.getvalue() == ""
        assert "duplicate JSON field" in stderr.getvalue()
        assert not gate.calls

    def test_changed_draft_blocks_mutation_after_final_recheck(self):
        draft = GitHubRelease("example/project", "v1.2.3", 9, True, False, False, ())
        changed = GitHubRelease("example/project", "v1.2.3", 9, True, True, False, ())
        with (
            substitute("research_repo_tools.release_publishing._check_release_source", returns("a" * 40)),
            substitute("research_repo_tools.release_publishing.lookup_release", scripted([draft, changed])),
            substitute("research_repo_tools.release_publishing.run_git_command", returns(subprocess.CompletedProcess([], 0, "a" * 40, ""))),
            substitute("research_repo_tools.release_assets.run_command_bytes", Recorder()) as command,
        ):
            with pytest.raises(ValueError, match="mutable stable draft"):
                publish_reviewed_release(self.settings("crates-io"), "v1.2.3")
        assert not command.calls

    def test_github_publication_refreshes_dependencies_before_changing_the_draft(self):
        sha = "a" * 40
        draft = GitHubRelease("example/project", "v1.2.3", 9, True, False, False, ())
        with (
            substitute("research_repo_tools.release_publishing._check_release_source", Recorder(returns(sha))) as source,
            substitute("research_repo_tools.release_publishing.lookup_release", returns(draft)),
            substitute("research_repo_tools.release_publishing.run_git_command", returns(subprocess.CompletedProcess([], 0, sha, ""))),
            substitute("research_repo_tools.release_assets._observe_release_target", returns(draft)),
            substitute("research_repo_tools.release_workflow._released_workflow_policy", returns(None)),
            substitute(
                "research_repo_tools.dependency_provenance.check_release_dependencies", Recorder(scripted([(), ValueError("upstream crate was yanked")]))
            ) as proof,
            substitute("research_repo_tools.release_publishing._publish_release", Recorder(returns(replace(draft, draft=False)))) as publish,
        ):
            with pytest.raises(ValueError, match="upstream crate was yanked"):
                publish_reviewed_release(self.settings("crates-io"), "v1.2.3")
            assert len(source.calls) == 2
            assert len(proof.calls) == 2
            assert not publish.calls

            proof.calls.clear()
            proof.action = returns(())
            publish_reviewed_release(self.settings("crates-io"), "v1.2.3")
            assert len(proof.calls) == 2
            assert len(publish.calls) == 1

    def test_exact_registry_http_errors_and_post_upload_timeout(self):
        def absent(request, **kwargs):
            raise urllib.error.HTTPError(request.full_url, 404, "missing", Message(), None)

        with substitute("research_repo_tools._registry_requests._OPENER.open", absent):
            assert not registry.lookup_version("crates-io", "sample", "1.2.3").present

        def unavailable(request, **kwargs):
            raise urllib.error.HTTPError(request.full_url, 429, "rate limited", Message(), None)

        with substitute("research_repo_tools._registry_requests._OPENER.open", unavailable):
            with pytest.raises(registry.RegistryLookupError):
                registry.lookup_version("crates-io", "sample", "1.2.3")
        release = GitHubRelease("example/project", "v1.2.3", 9, False, False, False, ())
        with pytest.raises(registry.RegistryLookupError, match="checksum"):
            registry.PublishedCrate(None)  # ty: ignore[invalid-argument-type]  A published crate requires a checksum.
        absent_result = registry.RegistryVersion(package="sample", version="1.2.3", status=registry.AbsentVersion("crates-io"))
        visible = registry.RegistryVersion(package="sample", version="1.2.3", status=registry.PublishedCrate("c" * 64))
        assert visible.status == registry.PublishedCrate("c" * 64)
        assert replace(visible, status=registry.AbsentVersion("crates-io")) == absent_result
        with (
            substitute("research_repo_tools.release_publishing.lookup_release", returns(release)),
            substitute("research_repo_tools.registry.time.sleep", returns(None)),
        ):
            with substitute("research_repo_tools.registry.lookup_version", scripted([absent_result, visible])):
                verify_publication(self.settings("crates-io"), "v1.2.3", attempts=2, interval=0)
            with substitute("research_repo_tools.registry.lookup_version", returns(absent_result)):
                with pytest.raises(ValueError, match="not yet visible"):
                    verify_publication(self.settings("crates-io"), "v1.2.3", attempts=2, interval=0)

    def test_crates_io_workflow_rejects_missing_or_mismatched_retained_archive(self, subtests):
        tag = "v1.2.3"
        commit = "a" * 40
        repository = "example/project"
        checksum = hashlib.sha256(b"retained crate bytes").hexdigest()
        asset = ("sample-1.2.3.crate", 14, 20, checksum)
        release = GitHubRelease(repository, tag, 9, False, True, False, (asset,), asset_states=((14, "uploaded"),))
        policy = self.root / "research.toml"
        policy.write_bytes(
            b'[publishing]\nregistry="crates-io"\npackage="sample"\nrepository="example/project"\nrequired-checks=[{name="native",app-id=15368}]\n'
        )
        event = self.root / "event.json"
        event.write_bytes(
            json.dumps(
                {"action": "published", "repository": {"full_name": repository}, "release": {"id": 9, "tag_name": tag, "draft": False, "prerelease": False}}
            ).encode()
        )
        environment = {
            "GITHUB_EVENT_NAME": "release",
            "GITHUB_EVENT_PATH": str(event),
            "GITHUB_REF": f"refs/tags/{tag}",
            "GITHUB_REPOSITORY": repository,
            "GITHUB_SHA": commit,
        }

        def command(action, *options):
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                status = cli.main(["--config", str(policy), "release", action, tag, "--require-crate-asset", *options])
            return status, stdout.getvalue(), stderr.getvalue()

        with (
            temporary_mapping(os.environ, environment),
            substitute("research_repo_tools.release_publishing.check_release_source", returns(commit)),
            substitute("research_repo_tools.release_publishing.lookup_release", Recorder(returns(release))) as github,
            substitute(
                "research_repo_tools.registry.lookup_version",
                Recorder(returns(published_version := registry.RegistryVersion(package="sample", version="1.2.3", status=registry.PublishedCrate(checksum)))),
            ) as lookup,
        ):
            assert command("gate") == (0, "", "")
            assert not lookup.calls
            assert command("verify") == (0, "Verified published GitHub Release and registry version v1.2.3.\n", "")
            assert lookup.calls == [expected_call("crates-io", "sample", "1.2.3")]
            lookup.action = returns(replace(published_version, status=registry.PublishedCrate("b" * 64)))
            with substitute("research_repo_tools.dependency_provenance.check_release_dependencies", raises(AssertionError("post-upload dependency lookup"))):
                status, stdout, stderr = command("verify", "--publication-only")
            assert (status, stdout) == (1, "")
            assert f"expected {checksum} from the retained .crate" in stderr

            lookup.calls.clear()
            for broken, message in (
                (replace(release, immutable=False), "requires an immutable GitHub Release"),
                (replace(release, assets=()), "requires an uploaded sample-1.2.3.crate with a SHA-256"),
                (replace(release, assets=((asset[0], asset[1], asset[2], None),)), "requires an uploaded sample-1.2.3.crate with a SHA-256"),
                (replace(release, asset_states=((14, "starter"),)), "requires an uploaded sample-1.2.3.crate with a SHA-256"),
            ):
                with subtests.test(broken=broken):
                    github.action = returns(broken)
                    for action in ("gate", "verify"):
                        status, stdout, stderr = command(action)
                        assert (status, stdout) == (1, "")
                        assert message in stderr
            assert not lookup.calls

            github.action = scripted([release, replace(release, assets=((asset[0], asset[1], asset[2], "b" * 64),))])
            status, stdout, stderr = command("verify")
            assert (status, stdout) == (1, "")
            assert "retained crate SHA-256 changed during registry verification" in stderr

    def test_registry_closes_http_error_responses(self, subtests):
        for code in [404, 429]:
            with subtests.test(code=code):
                body = io.BytesIO(b"registry response")
                error = urllib.error.HTTPError("https://crates.io/api/v1/crates/sample/1.2.3", code, "unavailable", Message(), body)

                def failed(*args, **kwargs):
                    raise error

                with substitute("research_repo_tools._registry_requests._OPENER.open", failed):
                    if code == 404:
                        assert not registry.lookup_version("crates-io", "sample", "1.2.3").present
                    else:
                        with pytest.raises(registry.RegistryLookupError):
                            registry.lookup_version("crates-io", "sample", "1.2.3")
                assert body.closed

    def test_registry_cleanup_failure_preserves_request_error_and_never_proves_absence(self, subtests):
        for code in (404, 429):
            with subtests.test(code=code), io.BytesIO(b"registry response") as body:
                error = urllib.error.HTTPError("https://crates.io/api/v1/crates/sample/1.2.3", code, "unavailable", Message(), body)
                cleanup = OSError("close failed")
                with (
                    substitute("research_repo_tools._registry_requests._OPENER.open", Recorder(raises(error))) as transport,
                    attribute(error, "close", Recorder(raises(cleanup))) as close,
                    pytest.raises(ExceptionGroup, match="HTTP request and response cleanup failed") as caught,
                ):
                    registry.wait_for_version("crates-io", "sample", "1.2.3", attempts=3)
                assert caught.value.exceptions == (error, cleanup)
                assert len(transport.calls) == 1
                assert close.calls == [expected_call()]

    def test_truncated_registry_metadata_restarts_and_exhaustion_stops_publication_polling(self, subtests):
        def response(url: str, body: bytes, length: int) -> http.client.HTTPResponse:
            return http_response(url, f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n".encode() + body)

        url = "https://pypi.org/pypi/sample/1.2.3/json"
        complete = json.dumps(
            {"info": {"name": "sample", "version": "1.2.3"}, "urls": [{"packagetype": kind, "yanked": False} for kind in ("sdist", "bdist_wheel")]}
        ).encode()
        for recover in (True, False):
            parts = [response(url, b"partial", 100), response(url, complete, len(complete))] if recover else [response(url, b"partial", 100) for _ in range(3)]
            with (
                subtests.test(recover=recover),
                temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "60"}),
                attribute(_registry_requests._OPENER, "open", Recorder(scripted(parts))) as opener,
                attribute(_registry_requests.time, "sleep", Recorder()) as wait,
            ):
                if recover:
                    assert registry.wait_for_version("pypi", "sample", "1.2.3", attempts=3).present
                else:
                    with pytest.raises(registry.TransientRegistryError, match="pypi.org sample/1.2.3.*truncated response body"):
                        registry.wait_for_version("pypi", "sample", "1.2.3", attempts=3)
                assert len(opener.calls) == len(parts)
                assert [call.args[0] for call in wait.calls] == ([1] if recover else [1, 2])
                assert all(item.closed for item in parts)

        index = "https://registry.example/pypi"
        truncated = response(f"{index}/pypi/sample/1.2.3/json", b"{}", 100)
        with (
            attribute(_registry_requests._OPENER, "open", Recorder(returns(truncated))) as get,
            pytest.raises(registry.TransientRegistryError, match="configured-index registry response was truncated"),
        ):
            registry.lookup_version("pypi", "sample", "1.2.3", index_url=index)
        assert len(get.calls) == 1
        assert truncated.closed

    def test_protected_registry_upload_requires_verification_from_the_current_dispatch_attempt(self, subtests):
        shell = get_safe_executable("sh")
        for workflow in ("publish-crates.yml", "publish-python.yml"):
            jobs = yaml.safe_load(changelog.template(workflow, owner="example", repository="project"))["jobs"]
            assert jobs["verify"]["outputs"]["attempt"] == "${{ github.run_attempt }}"
            publish = jobs["publish"]
            assert publish["needs"] == "verify"
            guard = publish["steps"][0]
            assert guard["env"] == {"VERIFIED_ATTEMPT": "${{ needs.verify.outputs.attempt }}"}
            for current, verified, status in (("1", "1", 0), ("2", "2", 0), ("2", "1", 1), ("2", "", 1)):
                with subtests.test(workflow=workflow, current=current, verified=verified):
                    result = subprocess.run(
                        [shell, "-eu", "-c", guard["run"]],
                        cwd=self.root,
                        env={**os.environ, "GITHUB_RUN_ATTEMPT": current, "VERIFIED_ATTEMPT": verified},
                        capture_output=True,
                        timeout=30,
                    )
                    assert result.returncode == status, result.stderr
                    if status:
                        assert b"Rerun all jobs of the original dispatch" in result.stderr

    def test_exported_release_guides(self):
        from tests.fixtures.release_guides import check_guide_pair

        guides = []
        for name in ("RELEASING.md", "RECOVERING_RELEASES.md"):
            assert cli.main(["--root", str(self.root), "templates", name, "--output", name]) == 0
            payload = (self.root / name).read_bytes()
            assert payload == changelog.template(name).encode("utf-8")
            guides.append(payload.decode("utf-8"))
        check_guide_pair(*guides, benchmarks=True)

    def test_installed_resources_and_bounded_dependency_policy(self):
        for name in ["RECOVERING_RELEASES.md", "RELEASING.md", "publish-crates.yml", "publish-python.yml", "publishing.toml"]:
            rendered = changelog.template(name, owner="example", repository="project")
            assert "__OWNER__" not in rendered
            assert rendered.strip()
        for policy, condition in [("concise", 'entry_body and group != "Dependencies"'), ("preserve", "entry_body")]:
            rendered = changelog.template("cliff.toml", dependency_bodies=policy)
            assert "{%" in tomllib.loads(rendered)["changelog"]["body"]
            assert f"if {condition}" in rendered
        with pytest.raises(ValueError):
            config.parse({"changelog": {"dependency-bodies": "deps-dev"}}, root=self.root)

    def test_installed_release_recipes_forward_tag_preflight_and_use_the_managed_cache(self, subtests):
        (self.root / "justfile").write_text(changelog.template("justfile"), encoding="utf-8", newline="\n")
        recipes = inspect_justfile(self.root)
        assert not recipes.aliases
        for recipe in ["release-tag", "release-tag-preview", "release-update"]:
            assert recipe not in recipes.recipes
        for cargo in (False, True):
            if cargo:
                (self.root / "Cargo.toml").write_bytes(b"[workspace]\nmembers=[]\n")
                fetch = dry_run(self.root, "release-cargo-fetch", []).stderr
                assert "toolchain run --tool cargo -- cargo fetch --locked" in fetch
            for recipe in ["tag", "tag-preview"]:
                with subtests.test(recipe=recipe, cargo=cargo):
                    output = dry_run(self.root, recipe, ["v1.2.3", "--commit", "a" * 40]).stderr
                    assert 'python -I -m research_repo_tools changelog tag "$@"' in output
                    assert "--isolated-runtime" in output
                    assert "toolchain run" not in output
                    assert ("--dry-run" in output) == (recipe == "tag-preview")
        (self.root / "Cargo.toml").unlink()
        manifest = self.root / "crates" / "app" / "Cargo.toml"
        manifest.parent.mkdir(parents=True)
        manifest.write_bytes(b"[workspace]\nmembers=[]\n")
        recipe = self.root / "justfile"
        recipe.write_bytes(recipe.read_bytes().replace(b'release_cargo := path_exists("Cargo.toml")', b'release_cargo := "true"'))
        assert 'python -I -m research_repo_tools changelog tag "$@" --isolated-runtime' in dry_run(self.root, "tag", ["v1.2.3"]).stderr
        assert "toolchain run --tool cargo" in dry_run(self.root, "release-dependencies", []).stderr
        for arguments in [["v1.2.3"], ["v1.2.3", "--previous-release", "v1.2.2", "--date", "2026-09-01", "--dry-run"]]:
            with subtests.test(arguments=arguments):
                assert 'release update "$@"' in dry_run(self.root, "update-version", arguments).stderr
        assert 'release workflow verify "$@"' in dry_run(self.root, "release-verify", ["v1.2.3"]).stderr

    def test_tag_preview_stdout_contains_only_the_annotation(self):
        notes = "Release notes for café.\n"
        with (
            substitute("research_repo_tools.releases.check_release", returns(SimpleNamespace(problems=()))),
            attribute(changelog, "tag", returns(notes)),
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            status = cli.main(["--root", str(self.root), "changelog", "tag", "v1.2.3", "--commit", "a" * 40, "--dry-run"])
        assert (status, output.getvalue(), errors.getvalue()) == (0, notes, "")

    @pytest.mark.parametrize("cargo", [False, True], ids=["python", "cargo"])
    def test_isolated_tag_asserts_the_reviewed_candidate_before_replaying_evidence(self, cargo, git_mutations_allowed, monkeypatch, capsys):
        from research_repo_tools import release_backup, release_runtime

        root = self.root.resolve() / "reviewer's checkout"
        commit = tag_checkout(root, cargo=cargo, publishing=True)
        git = partial(fixture_git_text, root)
        tag = "v1.2.3"
        state = self.root.resolve() / "release-handoffs" / "example" / "project" / tag / commit
        acceptance = state / "acceptance.json"
        relative = os.path.relpath(acceptance, root)
        managed = self.root.resolve() / "managed tools"
        monkeypatch.setenv("RESEARCH_REPO_TOOLS_HOME", str(managed))
        ambient = str(self.root.resolve() / "ambient cargo")
        monkeypatch.setenv("CARGO_HOME", ambient)
        isolated = SimpleNamespace(flags=SimpleNamespace(isolated=1), executable=sys.executable, prefix=sys.prefix, platform=sys.platform)
        monkeypatch.setattr(release_runtime, "sys", isolated)
        calls = []

        def replay(settings, *, require_saved):
            assert require_saved
            assert settings.root == root
            runtime = toolchain.Runtime(toolchain_config.load(settings))
            assert os.environ["CARGO_HOME"] == (str(runtime.manager / "cargo") if cargo else ambient)
            calls.append(settings.root)
            if len(calls) == 1:
                raise ValueError("saved evidence expired")
            return state / "evidence", b"selection"

        monkeypatch.setattr(release_backup, "accept_native_evidence", replay)
        command = ["--root", str(root), "changelog", "tag", tag, "--isolated-runtime"]

        def reject(path, reason, reviewed=commit):
            arguments = [*command, "--commit", reviewed, "--acceptance", str(path)]
            assert cli.main(arguments) == 1
            captured = capsys.readouterr()
            assert reason in captured.err
            assert "Created local annotated tag" not in captured.out
            assert shlex.split(captured.err.splitlines()[-1]) == [sys.executable, "-I", "-m", "research_repo_tools", *arguments]
            assert git("tag", "--list") == ""
            assert os.environ["CARGO_HOME"] == ambient

        reject(relative, str(acceptance))
        assert not state.exists()
        state.mkdir(parents=True)
        acceptance.write_bytes(b"reviewed candidate")
        previous = git("rev-parse", "HEAD^")
        for copy in (state / "evidence" / acceptance.name, state.with_name(previous) / acceptance.name):
            copy.parent.mkdir()
            copy.write_bytes(acceptance.read_bytes())
            assert copy.read_bytes() == acceptance.read_bytes() and not copy.samefile(acceptance)
            reject(copy, str(acceptance))
        reject(relative, "differs from the captured commit", previous)
        before = snapshot(state)
        launcher = shlex.join([Path(sys.executable).as_posix(), "-I", "-X", "utf8", "-m", "research_repo_tools"])
        preview = subprocess.run(
            [get_safe_executable("just"), "--set", "release_controller", launcher, "tag-preview", tag, "--acceptance", relative],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )
        assert preview.returncode == 0, preview.stderr
        assert preview.stdout == "- Reviewed notes.\n"
        assert changelog.tag(config.load(root=root), tag, acceptance=Path(relative), dry_run=True) == preview.stdout
        assert snapshot(state) == before and not git("tag", "--list")
        assert not calls
        reject(relative, "saved evidence expired")
        assert cli.main([*command, "--acceptance", relative]) == 0
        assert f"Created local annotated tag {tag} at {commit}" in capsys.readouterr().out
        assert git("cat-file", "-t", f"refs/tags/{tag}") == "tag"
        assert git("rev-parse", f"refs/tags/{tag}^{{commit}}") == commit
        assert calls == [root, root]
        assert os.environ["CARGO_HOME"] == ambient

    def test_tag_rejects_a_named_record_without_a_benchmark_workflow(self, git_mutations_allowed, capsys):
        root = self.root.resolve() / "checkout"
        tag_checkout(root, publishing=True)
        (root / "tooling/release-workflow.toml").write_bytes(b"schema=1\n")
        commit_fixture_tree(root, "publish without a benchmark")
        commit = fixture_git_text(root, "rev-parse", "HEAD")
        acceptance = root.parent / "release-handoffs/example/project/v1.2.3" / commit / "acceptance.json"
        acceptance.parent.mkdir(parents=True)
        acceptance.write_bytes(b"reviewed candidate")
        assert cli.main(["--root", str(root), "changelog", "tag", "v1.2.3", "--acceptance", str(acceptance)]) == 1
        assert "--acceptance requires a configured benchmark candidate" in capsys.readouterr().err
        assert not fixture_git_text(root, "tag", "--list")

    def test_nonpublishing_tag_rejects_an_unverifiable_acceptance_and_still_supports_plain_tagging(self, git_mutations_allowed, capsys):
        root = self.root / "checkout"
        commit = tag_checkout(root)
        command = ["--root", str(root), "changelog", "tag", "v1.2.3"]
        assert cli.main([*command, "--acceptance", "acceptance.json"]) == 1
        assert "--acceptance requires a configured publishing repository" in capsys.readouterr().err
        assert not fixture_git_text(root, "tag", "--list")
        assert cli.main(command) == 0
        assert fixture_git_text(root, "cat-file", "-t", "refs/tags/v1.2.3") == "tag"
        assert fixture_git_text(root, "rev-parse", "refs/tags/v1.2.3^{commit}") == commit

    @pytest.mark.parametrize("result", ["missing", "lightweight", "wrong target"])
    def test_successful_tag_write_requires_an_annotated_local_ref_at_the_reviewed_commit(self, result, git_mutations_allowed, monkeypatch, capsys):
        root = self.root / "checkout"
        commit = tag_checkout(root)
        git = partial(fixture_git_text, root)
        tag = "v1.2.3"
        ref = f"refs/tags/{tag}"
        run = changelog.run_command_bytes
        writes = []

        def simulate_write(program, args, **kwargs):
            if "tag" not in args or "-a" not in args:
                return run(program, args, **kwargs)
            writes.append(args)
            if result == "missing":
                git("branch", ref, commit)
            elif result == "lightweight":
                git("tag", tag, commit)
            else:
                git("tag", "-a", tag, "-m", "wrong", "HEAD^")
                git("tag", "-a", "replacement", "-m", "substitute", commit)
                git("replace", ref, "refs/tags/replacement")
                assert git("rev-parse", f"{ref}^{{commit}}") == commit
                assert git("--no-replace-objects", "rev-parse", f"{ref}^{{commit}}") != commit
            return subprocess.CompletedProcess(args, 0, b"", b"")

        monkeypatch.setattr(changelog, "run_command_bytes", simulate_write)
        status = cli.main(["--root", str(root), "changelog", "tag", tag, "--commit", commit, "--force"])
        captured = capsys.readouterr()
        assert len(writes) == 1
        assert status == 1, captured
        assert "Created local annotated tag" not in captured.out and "Reviewed notes" not in captured.out
        assert "Stop before pushing" in captured.err and commit in captured.err
        assert f"git --no-pager --no-replace-objects show-ref --verify --dereference {ref}" in captured.err
        assert "Resume in a POSIX shell" not in captured.err
        assert (tag in git("tag", "--list").splitlines()) == (result != "missing")

    @pytest.mark.parametrize("failure", ["timeout", "signal", "windows-interrupt", "io", "ref-moved"])
    def test_uncertain_force_tag_requires_inspection_before_retry(self, monkeypatch, capsys, failure):
        commit = "a" * 40
        (self.root / "pyproject.toml").write_bytes(b'[project]\nname="sample"\nversion="1.2.3"\n[tool.research-repo-tools.release]\ndate-policy="declared"\n')
        (self.root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Ready.\n")
        writes = []
        objects = iter([b"b" * 40, b"c" * 40])

        def git(_executable, arguments, **_kwargs):
            assert "--no-replace-objects" in arguments
            output = b""
            if "tag" in arguments:
                writes.append(arguments)
                if failure == "timeout":
                    raise subprocess.TimeoutExpired(arguments, 10)
                if failure == "signal":
                    raise subprocess.CalledProcessError(-15, arguments)
                if failure == "windows-interrupt":
                    raise subprocess.CalledProcessError(0xC000013A, arguments)
                if failure == "io":
                    raise OSError("lost contact with Git")
            elif "--hash" in arguments:
                output = next(objects)
            elif "cat-file" in arguments:
                output = b"tag"
            elif "rev-parse" in arguments:
                output = commit.encode()
            return subprocess.CompletedProcess(arguments, 0, output, b"")

        monkeypatch.setattr(changelog, "run_command_bytes", git)
        with substitute("research_repo_tools.release_assets.require_release_checkout", returns(None)):
            assert cli.main(["--root", str(self.root), "changelog", "tag", "v1.2.3", "--commit", commit, "--force"]) == 1
        diagnostic = capsys.readouterr().err
        assert len(writes) == 1 and "-f" in writes[0]
        assert "Inspect the local ref" in diagnostic and "refs/tags/v1.2.3" in diagnostic
        assert "Resume in a POSIX shell" not in diagnostic

    def test_tag_metadata_failure_preserves_preview_and_force_in_recovery_command(self):
        policy = self.root / "reviewer's policy.toml"
        policy.write_bytes(b"")
        commit = "a" * 40
        tag_args = ["changelog", "tag", "v1.2.3", "--commit", commit, "--dry-run", "--force"]
        with (
            substitute("research_repo_tools.release_metadata.check", returns(1)),
            attribute(changelog, "tag", Recorder()) as tag,
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            assert cli.main(tag_args) == 1
            assert "commit and review the correction" in errors.getvalue()
            assert "Retry in a POSIX shell" in errors.getvalue()
            assert "just tag-preview v1.2.3 --commit REVIEWED_COMMIT --force" in errors.getvalue()
            root_arg = str(self.root.resolve())
            globals_ = ["--root", root_arg, "--config", str(policy)]
            assert cli.main([*globals_, *tag_args]) == 1
            recovery_args = ["REVIEWED_COMMIT" if value == commit else value for value in tag_args]
            assert shlex.split(errors.getvalue().splitlines()[-1]) == ["research-repo-tools", *globals_, *recovery_args]
            assertion = ["--acceptance", str(self.root / "reviewer's candidate" / "acceptance.json")]
            assert cli.main([*tag_args, *assertion]) == 1
            assert shlex.split(errors.getvalue().splitlines()[-1]) == ["just", "tag-preview", "v1.2.3", "--commit", "REVIEWED_COMMIT", *assertion, "--force"]
        assert not tag.calls

    def test_tag_cli_checks_reviewed_commit_and_resumes_after_offline_preflight(self, subtests, git_mutations_allowed):
        timeout_key = "RRT_REGISTRY_TIMEOUT_SECONDS"
        for cargo in (False, True):
            with subtests.test(cargo=cargo):
                checkout = self.root / ("cargo" if cargo else "python")
                checkout.mkdir()
                environment = {key: value for key, value in git_environment().items() if key.upper() != timeout_key}
                git = partial(fixture_git_text, checkout, env=environment)

                annotation = "- Authored notes from the reviewed commit. 修訂"
                (checkout / "CHANGELOG.md").write_bytes(f"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n{annotation}\n".encode())
                config = '[tool.research-repo-tools.release]\ndate-policy="declared"\n'
                files = {"pyproject.toml": '[project]\nname="sample"\nversion="1.2.3"\n' + config}
                if cargo:
                    files |= {
                        "Cargo.toml": '[package]\nname="sample"\nversion="1.2.3"\n',
                        "Cargo.lock": 'version=4\n[[package]]\nname="sample"\nversion="1.2.3"\n',
                        "dependency-sources.toml": 'schema=1\n[projects.main]\necosystem="cargo"\n',
                    }
                for name, content in files.items():
                    (checkout / name).write_bytes(content.encode())
                git("init", "--quiet", "--template=")
                git("config", "core.hooksPath", ".no-hooks")
                configure_fixture_git(checkout)
                commit_fixture_tree(checkout, "candidate")
                commit = git("rev-parse", "HEAD")
                retained = self.root / (checkout.name + "-reviewed.json")
                retained.write_bytes(json.dumps({"tag": "v1.2.3", "commit": commit}).encode())

                def invoke(reviewed: str, *, timeout_override: str | None = None) -> tuple[int, str, str]:
                    with temporary_mapping(os.environ, {}), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                        os.environ.pop(timeout_key, None)
                        if timeout_override is not None:
                            os.environ[timeout_key] = timeout_override
                        result = cli.main(["--root", str(checkout), "changelog", "tag", "v1.2.3", "--commit", reviewed])
                    return result, out.getvalue(), err.getvalue()

                status, _, errors = invoke("a" * 40)
                assert status == 1, errors
                assert "differs from the captured commit" in errors
                assert git("tag", "--list") == ""

                if cargo:
                    package = {"id": "sample", "name": "sample", "version": "1.2.3", "manifest_path": str(checkout / "Cargo.toml"), "source": None}
                    graph = {"workspace_root": str(checkout), "packages": [package], "resolve": {"nodes": [{"id": "sample", "dependencies": []}]}}
                    with (
                        substitute("research_repo_tools.dependency_graphs._resolve_cargo", returns(None)),
                        substitute("research_repo_tools.process.run_command", Recorder()) as cargo_command,
                        temporary_mapping(os.environ, {"CARGO_HOME": str(self.root / "managed")}),
                    ):
                        cargo_command.action = raises(subprocess.CalledProcessError(101, ["cargo", "metadata"], stderr=b"cold cache: failed to download"))
                        status, _, errors = invoke(commit)
                        assert status == 1, errors
                        assert "cold cache: failed to download" in errors
                        assert "just release-cargo-fetch" in errors
                        assert "Resume in a POSIX shell" in errors
                        assert f"--commit {commit}" in errors
                        assert git("tag", "--list") == ""
                        cargo_command.action = returns(subprocess.CompletedProcess([], 0, json.dumps(graph), ""))
                        status, output, errors = invoke(json.loads(retained.read_bytes())["commit"])
                        assert "--offline" in cargo_command.calls[-1].args[1]
                        assert cargo_command.calls[-1].kwargs["env"]["CARGO_HOME"] == str(self.root / "managed")
                else:
                    status, _, errors = invoke(commit, timeout_override="901")
                    assert status == 1
                    assert "from 1 to 900" in errors
                    assert git("tag", "--list") == ""
                    reviewed = json.loads(retained.read_bytes())
                    # Keep the checkout and user site off sys.path while allowing the caller's stream encoding.
                    env = {
                        key: value
                        for key, value in environment.items()
                        if key not in {"CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN"} and not key.upper().startswith("PYTHON")
                    }
                    resumed = subprocess.run(
                        [sys.executable, "-sP", "-X", "utf8", "-m", "research_repo_tools", "changelog", "tag", reviewed["tag"], "--commit", reviewed["commit"]],
                        cwd=checkout,
                        env=env | {"PYTHONIOENCODING": "cp1252:strict"},
                        capture_output=True,
                        check=False,
                        timeout=30,
                    )
                    status, output, errors = resumed.returncode, resumed.stdout.decode("cp1252"), resumed.stderr.decode("cp1252")
                assert status == 0, errors
                assert f"Created local annotated tag v1.2.3 at {commit}" in output
                display = annotation if cargo else annotation.encode("cp1252", "backslashreplace").decode("cp1252")
                assert display in output
                assert git("rev-parse", "v1.2.3^{commit}") == commit
                assert annotation in git("cat-file", "tag", "v1.2.3")

    def test_installed_cli_generation_with_real_external_generator(self):
        # Synthetic git-cliff context avoids creating Git objects or refs. Hosted
        # changelog CI supplies the external generator; base installations need
        # no Cargo executable to exercise the other public contracts above.
        if shutil.which("git-cliff") is None:
            pytest.skip("external git-cliff is required for generation")
        body = (
            "Ruff [notes](https://github.com/astral-sh/ruff/releases/tag/0.16.9).\n"
            "Ty [comparison](https://github.com/astral-sh/ty/compare/0.0.83...0.0.84).\n"
            "setuptools [changelog](https://setuptools.pypa.io/en/latest/history.html).\n\n"
            "Use `Vec<T>`.\n\n```rust\nfn value<T>() -> Result<T, E>;\n```"
        )
        context: list[dict[str, Any]] = [
            {
                "version": "v1.2.3",
                "timestamp": 0,
                "previous": None,
                "submodule_commits": {},
                "commits": [
                    {
                        "id": "a" * 40,
                        "message": "bump authored tools",
                        "group": "Dependencies",
                        "links": [],
                        "footers": [],
                        "author": {"name": None, "email": None, "timestamp": 0},
                        "committer": {"name": None, "email": None, "timestamp": 0},
                        "conventional": True,
                        "merge_commit": False,
                        **{
                            host: {
                                "username": None,
                                "pr_author": None,
                                "pr_title": None,
                                "pr_number": None,
                                "pr_numbers": [],
                                "pr_labels": [],
                                "is_first_time": False,
                            }
                            for host in ("github", "gitlab", "gitea", "bitbucket", "azure_devops")
                        },
                        "scope": "deps-dev",
                        "body": body,
                        "raw_message": f"chore(deps-dev)!: bump authored tools\n\n{body}\n\nBREAKING CHANGE: Return `Result<T>`.\nMigrate explicitly.",
                        "breaking": True,
                        "breaking_description": "Return `Result<T>`.\nMigrate explicitly.",
                    },
                ],
                **{host: {"contributors": []} for host in ("github", "gitlab", "gitea", "bitbucket", "azure_devops")},
            }
        ]
        description = (
            "The source fields in\n"
            "ConversionError::Failed, QualityError::EdgeLength,\n"
            "RandomError::Vector and\n"
            "AngleError::Failed now contain Box<LaError>.\n"
            "Dereference the boxed source or downcast Error::source() to Box<LaError>.\n"
            "Existing From<LaError> conversions remain available."
        )
        # Real git-cliff parsing is covered by the native template suite. Keep
        # its split-trailer representation here to exercise the packaged
        # template through the installed CLI without requiring a Git checkout.
        commits = cast("list[dict[str, Any]]", context[0]["commits"])
        commits.append(
            {
                **context[0]["commits"][0],
                "id": "b" * 40,
                "message": "box error sources",
                "body": None,
                "raw_message": f"refactor!: box error sources\n\nBREAKING CHANGE: {description}\n\nRefs #42",
                "breaking_description": "The source fields in",
                "footers": [
                    {"token": "BREAKING CHANGE", "separator": ":", "value": "The source fields in", "breaking": True},
                    {"token": "ConversionError", "separator": ":", "value": ":Failed, QualityError::EdgeLength,", "breaking": False},
                    {"token": "RandomError", "separator": ":", "value": ":Vector and", "breaking": False},
                    {
                        "token": "AngleError",
                        "separator": ":",
                        "value": ":Failed now contain Box<LaError>.\nDereference the boxed source or downcast Error::source() to Box<LaError>.\n"
                        "Existing From<LaError> conversions remain available.",
                        "breaking": False,
                    },
                    {"token": "Refs", "separator": " #", "value": "42", "breaking": False},
                ],
            }
        )
        squash = (
            "Ship reporting tools\n\n* feat(export): add CSV output\n\n- Write one row per observation.\n  Keep its label.\n\n"
            "* fix: validate rows\n\n- Reject missing labels.\n\n* fix: validate rows\n\n- Reject missing values."
        )
        commits.append(
            {
                **commits[0],
                "id": "c" * 40,
                "group": "Changed",
                "conventional": False,
                "scope": None,
                "message": squash,
                "raw_message": squash,
                "body": None,
                "breaking": False,
                "breaking_description": None,
            }
        )
        source = self.root / "context.json"
        source.write_text(json.dumps(context), encoding="utf-8", newline="\n")
        (self.root / "research.toml").write_text(
            '[changelog]\nowner="example"\nrepository="project"\ndependency-bodies="preserve"\n', encoding="utf-8", newline="\n"
        )

        def generate(program, args, **kwargs):
            # Use the real rendered configuration but a fixture history producer.
            if "--context" in args:
                return subprocess.CompletedProcess(args, 0, source.read_text(encoding="utf-8"), "")
            context_path = args[args.index("--from-context") + 1] if "--from-context" in args else str(source)
            return subprocess.run(
                [program, "--config", args[1], "--offline", "--no-exec", "--from-context", context_path],
                cwd=self.root,
                capture_output=True,
                encoding="utf-8",
                check=True,
                timeout=30,
            )

        def history(_args, *, input, cwd):
            # Match the immutable Git messages to the same synthetic commit identities.
            history_commits = [commit for release in context for commit in release["commits"]]
            assert set(input.decode("ascii").splitlines()) == {commit["id"] for commit in history_commits}
            assert cwd.samefile(self.root)
            fields = [field for commit in history_commits for field in (commit["id"], commit["raw_message"])]
            return subprocess.CompletedProcess([], 0, ("\0".join(fields) + "\0").encode(), b"")

        commits[-1]["raw_message"] += "\n\nCloses #17\nFixes example/other#19"
        args = ["--config", str(self.root / "research.toml"), "changelog", "generate", "--tag", "v1.2.3", "--date", "2026-09-01"]
        with substitute("research_repo_tools.changelog_issues.run_git_bytes", history), substitute("research_repo_tools.changelog.run_safe_command", generate):
            assert cli.main(args) == 0
            before = (self.root / "CHANGELOG.md").read_bytes()
            assert cli.main(args) == 0
        result = before.decode("utf-8")
        assert "## [1.2.3] - 2026-09-01" in result
        changed = result.split("### Changed\n\n", 1)[1].split("\n### ", 1)[0]
        assert changed.startswith("- Ship reporting tools")
        assert "Closes [#17](https://github.com/example/project/issues/17), [example/other#19](https://github.com/example/other/issues/19)." in changed
        assert "\n\n#### feat(export): add CSV output\n\n- Write one row per observation.\n  Keep its label." in changed
        assert changed.count("- **fix: validate rows**") == 2
        assert "- **fix: validate rows**\n\n  - Reject missing labels." in changed
        assert "- **fix: validate rows**\n\n  - Reject missing values." in changed
        assert "### Dependencies" in result
        assert "Ruff [notes]" in result
        assert "Ty [comparison]" in result
        assert "setuptools [changelog]" in result
        assert "Return `Result<T>`.\n  Migrate explicitly." in result
        summary = result.split("### ⚠️ Breaking Changes\n\n", 1)[1].split("\n### ", 1)[0]
        expected = description.replace("<", "&lt;").replace(">", "&gt;").replace("\n", "\n  ")
        assert "- " + expected in summary
        assert "Refs" not in summary
        assert "fn value<T>() -> Result<T, E>;" in result
        assert (self.root / "CHANGELOG.md").read_bytes() == before

        # Repeat with the citation-owned default through the same real generator.
        policy = self.root / "research.toml"
        policy.write_bytes(policy.read_bytes() + b'date-source="citation"\n')
        citation = self.root / "CITATION.cff"
        citation.write_bytes(b"version: 1.2.3\r\ndate-released: '2026-09-01'\r\n")
        snapshot = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        with (
            substitute("research_repo_tools.changelog_issues.run_git_bytes", history),
            substitute("research_repo_tools.changelog.run_safe_command", generate),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            assert cli.main(args[:-2]) == 0
            assert cli.main(args[:-2]) == 0
            assert cli.main([*args[:-2], "--dry-run"]) == 0
        assert {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()} == snapshot

        # Ordinary package installations also render navigable repeat headings.
        for field in ("message", "raw_message"):
            commits[-1][field] += "\n\n[Second validation](CHANGELOG.md#fix-validate-rows-1)\n\nLiteral ``first\nCloses #88\nlast``."
        source.write_text(json.dumps(context), encoding="utf-8", newline="\n")
        with (
            substitute("research_repo_tools.changelog_issues.run_git_bytes", history),
            substitute("research_repo_tools.changelog.run_safe_command", generate),
            contextlib.redirect_stdout(io.StringIO()) as preview,
        ):
            assert cli.main([*args, "--dry-run"]) == 0
        assert "#### fix: validate rows (1)" in preview.getvalue()
        assert "[Second validation](CHANGELOG.md#fix-validate-rows-1)" in preview.getvalue()
        assert "Closes #88" in preview.getvalue()
        assert "/issues/88)" not in preview.getvalue()

        # Upgrade a retained archive written when plain squash titles had no body.
        title = "Introduce samples (#98)"
        archived = {**commits[-1], "id": "d" * 40, "message": title, "raw_message": title + "\n\nPreserve sample weights."}
        context.append({**context[0], "version": "v1.1.0", "commits": [archived]})
        source.write_text(json.dumps(context), encoding="utf-8", newline="\n")
        archive_path = self.root / "docs/archives/changelog/1.1.md"
        with substitute("research_repo_tools.changelog_issues.run_git_bytes", history), substitute("research_repo_tools.changelog.run_safe_command", generate):
            assert cli.main(args) == 0
            assert "Preserve sample weights." not in archive_path.read_text(encoding="utf-8")
            archived["message"] = archived["raw_message"]
            source.write_text(json.dumps(context), encoding="utf-8", newline="\n")
            assert cli.main(args) == 0
            migrated = archive_path.read_bytes()
            assert b"Preserve sample weights." in migrated
            assert cli.main(args) == 0
            assert archive_path.read_bytes() == migrated

    def test_managed_cargo_home_preserves_oidc_token_and_failed_publish_status(self):
        plan = toolchain_config.Toolchain(self.root, "0.12.23", "3.15", toolchain_config.RustToolchain("1.98.0", (), (), "minimal"), ())
        runtime = toolchain.Runtime(plan)
        user_home = self.root / "user cargo"
        status = toolchain.Status("uv", "0.12.23", "0.12.23", sys.executable, True)
        with (
            temporary_mapping(os.environ, {"CARGO_HOME": str(user_home), "CARGO_REGISTRY_TOKEN": "inert temporary token"}),
            attribute(runtime, "uv_status", returns(status)),
        ):
            environment = runtime._environment()
            assert environment["CARGO_HOME"] == str(runtime.manager / "cargo")
            assert environment["CARGO_HOME"] != str(user_home)
            assert environment["CARGO_REGISTRY_TOKEN"] == "inert temporary token"
            with (
                attribute(runtime, "inspect", returns([])),
                attribute(runtime, "environment", returns(environment)),
                substitute("research_repo_tools.toolchain.resolve_executable", returns(Path(sys.executable))),
                substitute("research_repo_tools.toolchain.run_safe_command", Recorder(returns(subprocess.CompletedProcess([], 101)))) as command,
            ):
                assert toolchain.run_command(runtime, ["cargo", "publish", "--locked", "--registry", "crates-io"]) == 101
                assert command.calls[-1].kwargs["env"]["CARGO_REGISTRY_TOKEN"] == "inert temporary token"
