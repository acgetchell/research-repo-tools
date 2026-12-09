"""Installed evidence contracts using inert provider data and real archive bytes."""

import contextlib
import copy
import gzip
import hashlib
import io
import json
import os
import runpy
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import unittest
import urllib.error
import urllib.request
import urllib.response
import zipfile
import zlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path
from subprocess import run as run_subprocess
from typing import Any, override
from unittest.mock import patch

import yaml

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research_repo_tools import cli, release_validation
from research_repo_tools.archives import extract_archive
from research_repo_tools.changelog import template
from research_repo_tools.evidence import deterministic_json
from research_repo_tools.files import RecoveryError
from research_repo_tools.process import run_git_bytes
from research_repo_tools.registry import lookup_version, verify_published_distributions
from research_repo_tools.release_assets import parse_release_target, require_release_checkout, serialize_release_target
from research_repo_tools.release_drafts import DraftPreparationUnknownError, prepare_release_draft
from research_repo_tools.release_evidence import (
    EvidencePolicy,
    PythonDistributionPolicy,
    create_evidence_manifest,
    verify_cargo_archive,
    verify_release_evidence,
)
from research_repo_tools.release_interfaces import load_evidence_policy, write_release_outputs
from research_repo_tools.release_metadata import PackageInfo, read_package_info
from research_repo_tools.release_summary import render_distribution_summary, render_release_summary
from research_repo_tools.release_validation import (
    ValidationPolicy,
    parse_release_json,
    read_pages,
    redact_release_diagnostic,
    verify_attestation,
    verify_distributions,
)
from tests.fixture_environment import workflow_bash
from tests.fixtures import directory_alias, release_evidence
from tests.fixtures.release_evidence import (
    COMMIT,
    SOURCE,
    VALIDATION,
    AuthenticatedDraft,
    DraftProvider,
    Provider,
    WorkflowProvider,
    encode,
    interface_fixture,
    interface_policy,
)

TOOLS = {"cargo": "cargo 1.99.0 (fixture)", "rustc": "rustc 1.99.0\nhost: fixture"}
CARGO = EvidencePolicy(VALIDATION, "sample", "cargo-package", "cargo-archive")
PYTHON = EvidencePolicy(
    VALIDATION,
    "Example.App",
    "python-evidence",
    "python-distributions",
    package_kind="python",
    distributions=PythonDistributionPolicy(
        ("example_app-{version}-cp315-cp315-win_amd64.whl", "example_app-{version}-py3-none-any.whl", "example_app-{version}.tar.gz"),
        index_url="https://test.pypi.org",
        max_age_seconds=86400,
    ),
)


def crate(*, extra=None, vcs=None, manifest=None, kind=tarfile.REGTYPE):
    contents = {
        "sample-1.2.3/.cargo_vcs_info.json": encode(vcs if vcs is not None else {"git": {"sha1": COMMIT}, "path_in_vcs": ""}),
        "sample-1.2.3/Cargo.toml": manifest if manifest is not None else b'[package]\nname="sample"\nversion="1.2.3"\n',
        "sample-1.2.3/src/lib.rs": b"// synthetic\r\npub fn value() {}\n",
    }
    if extra is not None:
        contents[extra] = b"extra"
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:") as archive:
        for name, payload in contents.items():
            member = tarfile.TarInfo(name)
            member.size = len(payload)
            if name == extra:
                member.type = kind
            archive.addfile(member, io.BytesIO(payload))
    # Verify fixture names survived the writer, especially on Windows.
    with tarfile.open(fileobj=io.BytesIO(stream.getvalue()), mode="r:") as archive:
        assert archive.getnames() == list(contents)
    return gzip.compress(stream.getvalue(), mtime=0)


class TestEvidenceConsumer(unittest.TestCase):
    def test_invalid_manifest_inputs_are_rejected_before_reading_the_provider(self):
        def unexpected_read(endpoint):
            self.fail(f"unexpected provider read: {endpoint}")

        for policy, archive, tools, diagnostic in (
            (SOURCE, Path("unused"), None, "signed source"),
            (CARGO, None, None, "retained archive"),
            (CARGO, Path("unused"), {}, "tool identities"),
            (PYTHON, None, None, "retained distributions"),
        ):
            with self.subTest(guarantee=policy.guarantee, diagnostic=diagnostic), self.assertRaisesRegex(ValueError, diagnostic):
                create_evidence_manifest(policy, "1.2.3", COMMIT, 123, 2, unexpected_read, archive=archive, tools=tools)

    def test_policy_rejects_scalar_requirements_and_freezes_caller_sequences(self):
        for changes, diagnostic in (
            ({"workflow_name": 7}, "workflow name"),
            ({"required_steps": (("build", "Test"),)}, "step requirements"),
            ({"required_steps": (("build", (["Test"],)),)}, "step requirements"),
            ({"runner_labels": (("linux", "ubuntu-latest"),)}, "runner labels"),
            ({"runner_labels": (("linux", (["ubuntu-latest"],)),)}, "runner labels"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, diagnostic):
                replace(VALIDATION, **changes)
        steps, labels = ["Test"], ["ubuntu-latest"]
        # Untyped configuration callers may supply mutable sequences; the
        # resulting public policy must own an immutable snapshot.
        policy = ValidationPolicy("example/package", ".github/workflows/ci.yml", "CI", [("build", steps)], runner_labels=[("build", labels)])  # ty: ignore[invalid-argument-type]
        steps.append("Changed")
        labels.clear()
        self.assertEqual(policy.required_steps, (("build", ("Test",)),))
        self.assertEqual(policy.runner_labels, (("build", ("ubuntu-latest",)),))
        # Repeated labels were already supported and do not change the hosted
        # platform assertion. Preserve their original policy representation.
        repeated = (("build", ("ubuntu-latest", "ubuntu-latest")),)
        self.assertEqual(replace(policy, runner_labels=repeated).runner_labels, repeated)

    def test_malformed_workflow_is_rejected_before_run_discovery_and_can_be_retried(self):
        for change in ({"id": None}, {"id": True}, {"path": "other.yml"}, {"name": []}, {"state": "disabled_manually"}):
            provider = Provider(SOURCE)
            original = dict(provider.workflow)
            provider.workflow.update(change)
            if change == {"id": None}:
                del provider.workflow["id"]
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "workflow (ID|identity)"):
                release_validation.select_main_run(VALIDATION, COMMIT, provider.read, attempts=1)
            self.assertEqual(provider.requests, ["actions/workflows/ci.yml"])
            self.assertEqual(provider.commands, [])
            provider.workflow = original
            selected = release_validation.select_main_run(VALIDATION, COMMIT, provider.read, attempts=1)
            self.assertEqual((selected["id"], selected["run_attempt"]), (123, 2))

    def test_malformed_hosted_runner_labels_have_a_contextual_rejection(self):
        provider = Provider(SOURCE)
        for labels in ([{}], ["ubuntu-latest", ["nested"]], "ubuntu-latest"):
            provider.jobs[0]["labels"] = labels
            with self.subTest(labels=labels), self.assertRaisesRegex(ValueError, "linux.*hosted platform"):
                release_validation.validate_jobs(VALIDATION, provider.run, provider.jobs)

    def test_cargo_ci_handoff_signs_only_the_exact_producer_bytes(self):
        from research_repo_tools import cargo_handoff, config

        policy = replace(SOURCE, guarantee="cargo-archive")
        provider = Provider(policy)
        with tempfile.TemporaryDirectory(prefix="cargo CI package ") as directory:
            work = Path(directory).resolve()
            checkout = work / "checkout"
            (checkout / "tooling").mkdir(parents=True)
            (checkout / "Cargo.toml").write_bytes(b'[package]\nname="sample"\nversion="1.2.3"\n')
            (checkout / "pyproject.toml").write_bytes(
                b'[tool.research-repo-tools.publishing]\nregistry="crates-io"\npackage="sample"\nrepository="example/package"\n'
                b'required-checks=[{name="native",app-id=1}]\n'
                b'[tool.research-repo-tools.release]\npublished-dependencies=["research-repo-tools"]\n'
            )
            policy_file = interface_policy(checkout / "tooling", policy).rename(checkout / "tooling/release-evidence.toml")
            package = "sample-1.2.3.crate"
            validated = work / "validated"
            validated.mkdir()
            payload = crate()
            (validated / package).write_bytes(payload)
            output = work / "handoff"
            outputs = work / "outputs"
            command = [
                "--root",
                str(checkout),
                "release",
                "cargo-handoff",
                "--directory",
                str(validated),
                "--output",
                str(output),
                "--github-output",
                str(outputs),
            ]
            env = dict(
                os.environ,
                GITHUB_REPOSITORY="example/package",
                GITHUB_EVENT_NAME="push",
                GITHUB_REF="refs/heads/main",
                GITHUB_REF_NAME="main",
                GITHUB_WORKFLOW_REF="example/package/.github/workflows/ci.yml@refs/heads/main",
                GITHUB_RUN_ID="123",
                GITHUB_RUN_ATTEMPT="2",
                GITHUB_REPOSITORY_ID="7",
                GITHUB_SHA=COMMIT,
            )
            with (
                patch.dict(os.environ, env),
                patch.object(cargo_handoff, "_tools", return_value=TOOLS),
                patch("research_repo_tools.release_interfaces.require_release_checkout"),
                patch.object(cargo_handoff, "api", side_effect=lambda endpoint, **kw: provider.read(endpoint)),
                patch("research_repo_tools.dependency_provenance.check_release_dependencies") as published,
            ):
                with patch.object(cargo_handoff, "check_development_dependency", return_value=object()):
                    self.assertEqual(cli.main(command), 0)
                    self.assertEqual(outputs.read_bytes(), b"eligible=false\n")
                    self.assertFalse(output.exists())
                    published.assert_not_called()
                outputs.unlink()
                config_at_checkout = config.load(root=checkout)
                for destination, actions_output in ((checkout / "handoff", outputs), (validated, outputs), (validated / "nested", outputs)):
                    with self.subTest(destination=destination), self.assertRaisesRegex(ValueError, "separate external Cargo signing handoff"):
                        cargo_handoff.prepare_cargo_handoff(config_at_checkout, validated, destination, actions_output)
                    self.assertFalse(actions_output.exists())
                for invalid, error in ((work, ValueError), (work / "absent" / "command", FileNotFoundError)):
                    with self.subTest(invalid=invalid), self.assertRaises(error):
                        cargo_handoff.prepare_cargo_handoff(config_at_checkout, validated, output, invalid)
                    self.assertFalse(output.exists())
                with self.subTest(command_file="symlink to a separate regular file"):
                    link = work / "linked-output"
                    outputs.write_bytes(b"original\n")
                    try:
                        link.symlink_to(outputs)
                    except OSError as error:
                        if getattr(error, "winerror", None) == 1314:
                            self.skipTest("Windows account lacks file symlink privilege")
                        raise
                    self.assertTrue(link.samefile(outputs))
                    with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                        cargo_handoff.prepare_cargo_handoff(config_at_checkout, validated, output, link)
                    self.assertEqual(outputs.read_bytes(), b"original\n")
                    self.assertFalse(output.exists())
                outputs.unlink()
                archive = validated / package
                alternate = validated.with_name(validated.name.upper()) / package
                if alternate.exists() and alternate.samefile(archive):
                    self.assertEqual(archive.stat().st_nlink, 1)
                    with self.assertRaisesRegex(ValueError, "separate Actions output file"):
                        cargo_handoff.prepare_cargo_handoff(config_at_checkout, validated, output, alternate)
                    self.assertEqual(archive.read_bytes(), payload)
                    self.assertFalse(output.exists())
                alias = work / "command-file-alias"
                alias.hardlink_to(archive)
                original_policy = policy_file.read_bytes()
                for actions_output in (archive, alias, policy_file, output / "actions-output"):
                    for event_name in ("push", "pull_request"):
                        with self.subTest(actions_output=actions_output, event=event_name), patch.dict(os.environ, GITHUB_EVENT_NAME=event_name):
                            with self.assertRaisesRegex(ValueError, "separate Actions output file"):
                                cargo_handoff.prepare_cargo_handoff(config_at_checkout, validated, output, actions_output)
                            self.assertEqual(archive.read_bytes(), payload)
                            self.assertEqual(policy_file.read_bytes(), original_policy)
                            self.assertFalse(output.exists())
                alias.unlink()
                create_manifest = cargo_handoff.create_evidence_manifest

                for changed, diagnostic in ((validated / package, "validated archive changed"), (policy_file, "Cargo signing policy changed")):

                    def change_after_validation(*args, path=changed, **kwargs):
                        evidence = create_manifest(*args, **kwargs)
                        with path.open("ab") as stream:
                            stream.write(b"\n")
                        return evidence

                    with self.subTest(changed=changed), patch.object(cargo_handoff, "create_evidence_manifest", side_effect=change_after_validation):
                        with self.assertRaisesRegex(ValueError, diagnostic):
                            cargo_handoff.prepare_cargo_handoff(config_at_checkout, validated, output, outputs)
                        self.assertFalse(output.exists())
                        self.assertFalse(outputs.exists())
                    (validated / package).write_bytes(payload)
                    policy_file.write_bytes(original_policy)
                self.assertEqual(cli.main(command), 0)
                self.assertEqual(published.call_args.kwargs["packages"], ("research-repo-tools",))
                self.assertEqual(outputs.read_bytes(), b"eligible=true\npackage=sample-1.2.3.crate\n")
                frozen = (output / "validation.json").read_bytes()
                self.assertEqual((output / package).read_bytes(), payload)
                manifest = json.loads(frozen)
                self.assertEqual(manifest["archive"]["sha256"], hashlib.sha256(payload).hexdigest())
                workflow = policy.validation.workflow
                self.assertEqual(manifest["run"]["path"], workflow)
                for suffix in ("@main", "@refs/heads/main"):
                    provider.run["path"] = workflow + suffix
                    self.assertEqual(cli.main(command), 0)
                    self.assertEqual((output / "validation.json").read_bytes(), frozen)
                provider.run["path"] = workflow + "@refs/tags/main"
                with contextlib.redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(cli.main(command), 1)
                self.assertIn("trusted main-push", error.getvalue())
                provider.run["path"] = workflow
                (output / package).write_bytes(b"changed handoff")
                with contextlib.redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(cli.main(command), 1)
                self.assertIn("existing Cargo signing handoff differs", error.getvalue())
                self.assertEqual((output / package).read_bytes(), b"changed handoff")
                (output / package).write_bytes(payload)
                failed = work / "failed handoff"

                def interrupted(*args, **kwargs):
                    (failed / "recovery").write_bytes(b"retained")
                    raise OSError("handoff write interrupted")

                with patch.object(cargo_handoff, "replace_many", side_effect=interrupted), self.assertRaisesRegex(OSError, "handoff write interrupted"):
                    cargo_handoff.prepare_cargo_handoff(config.load(root=checkout), validated, failed, outputs)
                self.assertEqual((failed / "recovery").read_bytes(), b"retained")
            steps = yaml.safe_load(template("cargo-ci.yml", owner="example", repository="package"))["jobs"]["release-evidence"]["steps"]
            self.assertEqual(
                [step["uses"].split("@")[0] for step in steps if "uses" in step], ["actions/download-artifact", "actions/attest", "actions/upload-artifact"]
            )
            self.assertEqual(steps[1]["with"]["digest-mismatch"], "error")
            provider.retain(frozen, payload)
            artifact = dict(provider.artifact, name="cargo-producer-123-2")
            artifact_digest = artifact["digest"]
            assert isinstance(artifact_digest, str)
            env.update(
                HANDOFF_ID="42",
                HANDOFF_DIGEST=artifact_digest[7:],
                HANDOFF_ATTEMPT="2",
                HANDOFF_PREFIX="cargo-producer",
                PACKAGE_NAME=package,
                RESPONSE_DIR=work.as_posix(),
            )
            (work / "123.json").write_bytes(encode(provider.run))
            (work / "42.json").write_bytes(encode(artifact))
            shell = workflow_bash()
            capture = steps[2]["run"]
            prefix = 'gh() { cat "$RESPONSE_DIR/${2##*/}.json"; }\n'

            def check(**changes):
                return run_subprocess(
                    [shell, "-euo", "pipefail"], input=(prefix + capture).encode(), cwd=output, env={**env, **changes}, capture_output=True, timeout=30
                )

            for _ in range(2):
                result = check()
                self.assertEqual(result.returncode, 0, result.stderr)
            for suffix, accepted in (("@main", True), ("@refs/heads/main", True), ("@other", False), ("@refs/tags/main", False)):
                with self.subTest(workflow_ref=suffix):
                    (work / "123.json").write_bytes(encode(dict(provider.run, path=workflow + suffix)))
                    result = check()
                    self.assertEqual(result.returncode == 0, accepted, result.stderr)
            (work / "123.json").write_bytes(encode(provider.run))
            stale = check(HANDOFF_ATTEMPT="1")
            self.assertNotEqual(stale.returncode, 0)
            self.assertIn(b"Re-run all jobs", stale.stderr)
            (work / "124.json").write_bytes(encode(dict(provider.run, id=124)))
            (work / "42.json").write_bytes(encode(artifact | {"name": "cargo-producer-124-2"}))
            wrong_run = check(GITHUB_RUN_ID="124")
            self.assertNotEqual(wrong_run.returncode, 0)
            self.assertIn(b"Producer artifact belongs to a different run", wrong_run.stderr)
            (work / "42.json").write_bytes(encode(artifact))
            for changes in (
                {"HANDOFF_DIGEST": "0" * 64},
                {"GITHUB_SHA": "0" * 40},
                {"GITHUB_WORKFLOW_REF": "example/package/.github/workflows/other.yml@refs/heads/main"},
                {"PACKAGE_NAME": "other-1.2.3.crate"},
                {"GITHUB_REPOSITORY": "example/other"},
                {"GITHUB_EVENT_NAME": "pull_request"},
            ):
                self.assertNotEqual(check(**changes).returncode, 0, changes)
            for change, message in (({"expired": True}, b"expired or empty"), ({"digest": "sha256:" + "0" * 64}, b"digest changed")):
                (work / "42.json").write_bytes(encode(artifact | change))
                rejected = check()
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn(message, rejected.stderr)
            (work / "42.json").write_bytes(encode(artifact))
            (output / package).write_bytes(payload + b"changed")
            self.assertNotEqual(check().returncode, 0)

    def source(self):
        provider = Provider(SOURCE)
        manifest = create_evidence_manifest(SOURCE, "1.2.3", COMMIT, 123, 2, provider.read)
        document = json.loads(manifest)
        self.assertEqual(document["jobs"], {"linux": 10, "macos": 11, "windows": 12, "package": 13})
        self.assertEqual(
            document["run"],
            {
                "id": 123,
                "run_attempt": 2,
                "head_sha": COMMIT,
                "head_branch": "main",
                "workflow_id": 13,
                "path": ".github/workflows/ci.yml",
                "name": "CI",
                "event": "push",
                "repository_id": 7,
                "head_repository_id": 7,
            },
        )
        self.assertEqual(document["policy"]["guarantee"], "signed-source")
        self.assertNotIn("archive", document)
        provider.retain(manifest)
        return provider

    def verify(self, provider, **kwargs):
        with patch("research_repo_tools.release_validation.subprocess.run", provider.execute):
            return verify_release_evidence(provider.policy, "1.2.3", COMMIT, provider.read, **kwargs)

    def test_signed_source_and_exact_approval_handoff(self):
        provider = self.source()
        selected = self.verify(provider)
        self.assertEqual(json.loads(selected)["artifact"]["id"], 42)
        self.assertEqual(json.loads(selected)["jobs"]["sign"], 14)
        provider.requests.clear()
        self.assertEqual(self.verify(provider, expected=selected), selected)
        self.assertFalse(any("/runs?" in endpoint for endpoint in provider.requests))
        attestation = next(args for args in provider.commands if args[1:3] == ["attestation", "verify"])
        for option, value in (
            ("--repo", "example/package"),
            ("--signer-workflow", "example/package/.github/workflows/ci.yml"),
            ("--signer-digest", COMMIT),
            ("--source-digest", COMMIT),
            ("--source-ref", "refs/heads/main"),
            ("--predicate-type", "https://slsa.dev/provenance/v1"),
        ):
            self.assertEqual(attestation[attestation.index(option) + 1], value)
        self.assertIn("--deny-self-hosted-runners", attestation)

    def test_every_native_job_and_required_step_is_mandatory(self):
        for damage in ("missing", "duplicate", "failed", "pending", "step", "platform", "self-hosted", "attempt", "commit", "id"):
            with self.subTest(damage=damage):
                provider = self.source()
                if damage == "missing":
                    provider.jobs.pop(2)
                elif damage == "duplicate":
                    provider.jobs.append(copy.deepcopy(provider.jobs[2]))
                elif damage == "step":
                    provider.jobs[2]["steps"][0]["conclusion"] = "skipped"
                elif damage == "platform":
                    provider.jobs[2]["labels"] = ["ubuntu-latest"]
                elif damage == "self-hosted":
                    provider.jobs[2]["labels"].append("self-hosted")
                else:
                    field, value = {
                        "failed": ("conclusion", "failure"),
                        "pending": ("status", "in_progress"),
                        "attempt": ("run_attempt", 1),
                        "commit": ("head_sha", "b" * 40),
                        "id": ("id", True),
                    }[damage]
                    provider.jobs[2][field] = value
                with self.assertRaises(ValueError) as rejected:
                    self.verify(provider)
                if damage == "failed":
                    self.assertIn("windows: expected completed/success", str(rejected.exception))
                    self.assertIn("original main-push CI run", str(rejected.exception))
                self.assertEqual(provider.commands, [])

    def test_wrong_context_and_artifact_rejected_before_download(self):
        for damage in (
            "repository",
            "fork",
            "workflow",
            "event",
            "branch",
            "commit",
            "expired",
            "artifact-repository",
            "artifact-commit",
            "artifact-attempt",
            "digest",
            "ambiguous",
        ):
            with self.subTest(damage=damage):
                provider = self.source()
                if damage == "repository":
                    provider.run["repository"]["full_name"] = "other/repo"
                elif damage == "fork":
                    provider.run["head_repository"]["id"] = 8
                elif damage in ("workflow", "event", "branch", "commit"):
                    field, value = {
                        "workflow": ("workflow_id", 14),
                        "event": ("event", "pull_request"),
                        "branch": ("head_branch", "dev"),
                        "commit": ("head_sha", "b" * 40),
                    }[damage]
                    provider.run[field] = value
                elif damage == "expired":
                    provider.artifact["expired"] = True
                elif damage.startswith("artifact-"):
                    if damage == "artifact-attempt":
                        provider.artifact["name"] = "release-evidence-123-1"
                    else:
                        field, value = ("repository_id", 8) if damage == "artifact-repository" else ("head_sha", "b" * 40)
                        provider.artifact["workflow_run"][field] = value
                elif damage == "digest":
                    provider.artifact["digest"] = None
                else:
                    provider.duplicates = True
                with self.assertRaises(ValueError):
                    self.verify(provider)
                self.assertEqual(provider.commands, [])

    def test_approval_rechecks_run_jobs_policy_and_artifact(self):
        for damage in ("attempt", "job", "artifact", "policy", "bool-id", "extra", "manifest"):
            with self.subTest(damage=damage):
                provider = self.source()
                selected = self.verify(provider)
                if damage == "attempt":
                    provider.run["run_attempt"] = 3
                elif damage == "job":
                    provider.jobs[2]["id"] = 22
                elif damage == "artifact":
                    provider.artifact["id"] = 43
                elif damage == "policy":
                    provider.policy = replace(SOURCE, validation=replace(VALIDATION, runner_labels=()))
                elif damage == "manifest":
                    provider.files["validation.json"] += b" "
                    provider.repack()
                else:
                    pin = json.loads(selected)
                    if damage == "bool-id":
                        pin["run"]["repository_id"] = 7.0
                    else:
                        pin["unrecognized"] = "ignored?"
                    selected = encode(pin)
                with self.assertRaises(ValueError):
                    self.verify(provider, expected=selected)

    def test_signed_manifest_and_signing_invocation_reject_tampering(self):
        for damage in ("manifest", "float-id", "signature-attempt", "signature-event", "unsigned", "zip-bytes"):
            with self.subTest(damage=damage):
                provider = self.source()
                if damage in ("manifest", "float-id"):
                    document = json.loads(provider.files["validation.json"])
                    document["jobs"]["windows"] = 99 if damage == "manifest" else 12.0
                    provider.files["validation.json"] = encode(document)
                    provider.repack()
                elif damage == "signature-attempt":
                    provider.certificate["runInvocationURI"] = provider.certificate["runInvocationURI"].replace("attempts/2", "attempts/1")
                elif damage == "signature-event":
                    provider.certificate["buildTrigger"] = "pull_request"
                elif damage == "unsigned":
                    del provider.files["validation.sigstore.json"]
                    provider.repack()
                else:
                    provider.payload += b"tampered"
                with self.assertRaises(ValueError):
                    self.verify(provider)

    def test_signature_verification_failure_is_never_accepted(self):
        with patch("research_repo_tools.release_validation.subprocess.run", side_effect=subprocess.CalledProcessError(1, ["gh"])):
            with self.assertRaises(subprocess.CalledProcessError):
                verify_attestation(Path("subject"), Path("bundle"), COMMIT, VALIDATION.workflow, "refs/heads/main", 123, 2, repository=VALIDATION.repository)

    def test_signed_predicate_preserves_nested_json_types(self):
        certificate = {"runInvocationURI": f"https://github.com/{VALIDATION.repository}/actions/runs/123/attempts/2", "buildTrigger": "push"}
        expected = {"id": 1, "steps": [{"accepted": True}]}
        for observed, matches in (
            ({"steps": [{"accepted": True}], "id": 1}, True),
            ({**expected, "id": 1.0}, False),
            ({**expected, "steps": [{"accepted": 1}]}, False),
        ):
            result = [{"verificationResult": {"signature": {"certificate": certificate}, "statement": {"predicate": observed}}}]
            with self.subTest(observed=observed), patch("research_repo_tools.release_validation.gh", return_value=json.dumps(result)):

                def verify():
                    verify_attestation(
                        Path("subject"),
                        Path("bundle"),
                        COMMIT,
                        VALIDATION.workflow,
                        "refs/heads/main",
                        123,
                        2,
                        repository=VALIDATION.repository,
                        predicate=expected,
                    )

                if matches:
                    verify()
                else:
                    with self.assertRaisesRegex(ValueError, "signed promotion predicate"):
                        verify()

    def test_provider_changes_during_download_reject(self):
        provider = self.source()

        def execute(args, **kwargs):
            result = provider.execute(args, **kwargs)
            if args[1] == "api":
                provider.jobs[2]["id"] = 99
            return result

        with patch("research_repo_tools.release_validation.subprocess.run", execute):
            with self.assertRaisesRegex(ValueError, "changed during"):
                verify_release_evidence(SOURCE, "1.2.3", COMMIT, provider.read)

    def test_cargo_archive_and_reproduction_are_separate_from_source_validation(self):
        provider = Provider(CARGO)
        with tempfile.TemporaryDirectory(prefix="archive café ") as temporary:
            path = Path(temporary) / "sample.crate"
            payload = crate()
            path.write_bytes(payload)
            manifest = create_evidence_manifest(CARGO, "1.2.3", COMMIT, 123, 2, provider.read, archive=path, tools=TOOLS)
            self.assertEqual(json.loads(manifest)["archive"]["sha256"], hashlib.sha256(payload).hexdigest())
            provider.retain(manifest, payload)
            selected = self.verify(provider)
            self.assertEqual(self.verify(provider, expected=selected, reproduced_archive=path, reproduced_tools=TOOLS), selected)
            retained = []
            self.assertEqual(self.verify(provider, expected=selected, collect_crate=retained.append), selected)
            self.assertEqual(retained, [payload])
            self.assertFalse(any(args[1] == "attestation" for args in provider.commands))
            with self.assertRaisesRegex(ValueError, "tools differ"):
                self.verify(provider, expected=selected, reproduced_archive=path, reproduced_tools={**TOOLS, "cargo": "another cargo"})
            path.write_bytes(crate(extra="sample-1.2.3/src/extra.rs"))
            with self.assertRaisesRegex(ValueError, "bytes or tools"):
                self.verify(provider, expected=selected, reproduced_archive=path, reproduced_tools=TOOLS)
            with self.assertRaisesRegex(ValueError, "both"):
                self.verify(provider, reproduced_archive=path)
            with self.assertRaises(ValueError):
                self.verify(self.source(), reproduced_archive=path, reproduced_tools=TOOLS)

    def test_cargo_rejects_wrong_source_package_and_unsafe_members(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sample.crate"
            for payload in (
                crate(vcs={"git": {"sha1": "b" * 40}, "path_in_vcs": ""}),
                crate(vcs={"git": {"sha1": COMMIT, "dirty": True}, "path_in_vcs": ""}),
                crate(vcs={"git": {"sha1": COMMIT}, "path_in_vcs": "nested"}),
                crate(manifest=b'[package]\nname="different"\nversion="1.2.3"\n'),
                crate(extra="sample-1.2.3/../escape"),
                crate(extra="sample-1.2.3/link", kind=tarfile.SYMTYPE),
                crate(extra="sample-1.2.3/back\\slash"),
                crate(extra="/absolute"),
            ):
                with self.subTest(digest=hashlib.sha256(payload).hexdigest()):
                    path.write_bytes(payload)
                    with self.assertRaises(ValueError):
                        verify_cargo_archive(path, "sample", "1.2.3", COMMIT)
            path.write_bytes(crate())
            with patch("research_repo_tools.release_evidence.MAX_CRATE_MEMBERS", 2):
                with self.assertRaisesRegex(ValueError, "inventory exceeds"):
                    verify_cargo_archive(path, "sample", "1.2.3", COMMIT)
            with patch("research_repo_tools.release_evidence.MAX_METADATA_BYTES", 1):
                with self.assertRaisesRegex(ValueError, "metadata exceeds"):
                    verify_cargo_archive(path, "sample", "1.2.3", COMMIT)
            with patch("research_repo_tools.release_evidence.MAX_CRATE_BYTES", 4096):
                with self.assertRaisesRegex(ValueError, "expanded size"):
                    verify_cargo_archive(path, "sample", "1.2.3", COMMIT)

    def test_cargo_archive_read_errors_preserve_the_cause(self):
        cases = (
            ("not-gzip", b"not a gzip archive", gzip.BadGzipFile),
            ("truncated-gzip", crate()[:-1], EOFError),
            ("invalid-deflate", bytes.fromhex("1f8b08000000000002ff07"), zlib.error),
            ("not-tar", gzip.compress(b"not a tar archive", mtime=0), tarfile.ReadError),
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sample.crate"
            for name, payload, error_type in cases:
                with self.subTest(name=name):
                    # Verify the serialized corruption reaches the expected reader.
                    with self.assertRaises(error_type):
                        expanded = gzip.decompress(payload)
                        with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:"):
                            pass
                    path.write_bytes(payload)
                    with self.assertRaisesRegex(ValueError, "not a readable gzip/tar package") as caught:
                        verify_cargo_archive(path, "sample", "1.2.3", COMMIT)
                    self.assertIsInstance(caught.exception.__cause__, error_type)
                    self.assertEqual(path.read_bytes(), payload)
            path.write_bytes(b"")
            with self.assertRaisesRegex(ValueError, "nonempty byte bound") as caught:
                verify_cargo_archive(path, "sample", "1.2.3", COMMIT)
            self.assertIsNone(caught.exception.__cause__)

    def test_cargo_archive_rejects_overlapping_and_aliased_member_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sample.crate"
            for name, diagnostic in (
                ("sample-1.2.3/src", "file overlaps a directory"),
                ("sample-1.2.3/src/lib.rs/child", "file overlaps a directory"),
                ("sample-1.2.3/SRC/other.rs", "paths alias"),
            ):
                with self.subTest(name=name):
                    payload = crate(extra=name)
                    path.write_bytes(payload)
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        verify_cargo_archive(path, "sample", "1.2.3", COMMIT)
                    self.assertEqual(path.read_bytes(), payload)

    def test_cargo_archive_limits_member_path_components(self):
        max_components = 128
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "sample.crate"
            for directory_count in (2, max_components - 2):
                with self.subTest(directory_count=directory_count):
                    payload = crate(extra="sample-1.2.3/" + "nested/" * directory_count + "data.rs")
                    path.write_bytes(payload)
                    self.assertEqual(verify_cargo_archive(path, "sample", "1.2.3", COMMIT), hashlib.sha256(payload).hexdigest())

            path.write_bytes(crate(extra="sample-1.2.3/" + "nested/" * (max_components - 1) + "data.rs"))
            with self.assertRaisesRegex(ValueError, rf"path exceeds the {max_components}-component limit"):
                verify_cargo_archive(path, "sample", "1.2.3", COMMIT)

    def test_json_and_pagination_fail_closed(self):
        for payload in (b'{"id":1,"id":2}', b'{"id":NaN}', b'{"id":1e999}', b"\xff", b"[" * 2000 + b"]" * 2000):
            with self.subTest(payload=payload[:30]), self.assertRaises(ValueError):
                parse_release_json(payload)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            read_pages(lambda endpoint: {"jobs": [{"id": 1}], "total_count": 2}, "jobs", "jobs")
        with self.assertRaisesRegex(ValueError, "bounded page limit"):
            read_pages(lambda endpoint: {"jobs": [{}] * 100}, "jobs", "jobs")

    def test_transport_diagnostics_redact_signed_urls_and_credentials(self):
        from research_repo_tools._diagnostics import workflow_diagnostic

        message = redact_release_diagnostic(b"failed https://user:secret@example.org/artifact?sig=sensitive#fragment ghp_inert github_pat_inert")
        self.assertIn("https://example.org/artifact?<redacted>", message)
        for secret in ("user", "secret", "sensitive", "fragment", "ghp_inert", "github_pat_inert"):
            self.assertNotIn(secret, message)
        for single_line in (False, True):
            with self.subTest(single_line=single_line):
                styled = "failed gh\x1b[31mp_inert\x1b[0m and git\x1b]0;title\x07hub_pat_inert"
                self.assertEqual(workflow_diagnostic(styled, single_line=single_line), "failed <redacted-token> and <redacted-token>")

    def test_clean_checkout_assertion_is_observed_and_read_only(self):
        commands = []
        executables = []

        def execute(command, args, **kwargs):
            self.assertTrue(Path(command).is_absolute())
            self.assertFalse(any(key.upper().startswith("GIT_") for key in kwargs["env"]))
            self.assertEqual(kwargs["env"]["CHECKOUT_FIXTURE"], "preserved")
            executables.append(Path(command))
            commands.append(args)
            if "ls-files" in args or "submodule" in args:
                return subprocess.CompletedProcess(args, 0, b"H tracked\0", b"")
            return subprocess.CompletedProcess(args, 0, b"" if "status" in args else COMMIT.encode(), b"")

        with (
            patch.dict(os.environ, {"GIT_DIR": "elsewhere", "git_work_tree": "elsewhere", "Git_Index_File": "elsewhere", "CHECKOUT_FIXTURE": "preserved"}),
            patch("research_repo_tools.release_assets.run_command_bytes", execute),
        ):
            require_release_checkout(Path("source"), COMMIT)
        prefix = ["--no-pager", "--no-optional-locks", "--no-replace-objects", "-c", "core.fsmonitor=false", "-c", "diff.autoRefreshIndex=false"]
        self.assertEqual(len(set(executables)), 1)
        self.assertEqual(
            commands,
            [
                [*prefix, "rev-parse", "HEAD"],
                [*prefix, "ls-files", "-v", "-z"],
                [*prefix, "submodule", "foreach", "--quiet", "--recursive", shlex.join([executables[0].as_posix(), *prefix, "ls-files", "-v", "-z"])],
                [
                    *prefix,
                    "status",
                    "--porcelain",
                    "-z",
                    "--untracked-files=all",
                    "--ignore-submodules=none",
                ],
                [*prefix, "rev-parse", "HEAD"],
            ],
        )
        for outputs in ((COMMIT, "?? dirty", COMMIT), (COMMIT, "", "b" * 40)):
            responses = [subprocess.CompletedProcess([], 0, value.encode(), b"") for value in (outputs[0], "", "", *outputs[1:])]
            with patch("research_repo_tools.release_assets.run_command_bytes", side_effect=responses):
                with self.assertRaisesRegex(ValueError, "observed release checkout"):
                    require_release_checkout(Path("source"), COMMIT)

    def test_install_free_checkout_observation_rejects_hidden_index_entries(self):

        observe = runpy.run_path(release_validation.__file__)["_checkout_identity"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            project = b'[project]\nname="research-repo-tools"\nversion="0.2.3"\n'
            (root / "pyproject.toml").write_bytes(project)
            for hidden in (None, b"h tracked\0", b"S tracked\0"):

                def git(args, **kwargs):
                    self.assertTrue(Path(args[0]).is_absolute())
                    self.assertIn("--no-optional-locks", args)
                    self.assertIn("core.fsmonitor=false", args)
                    if "--show-toplevel" in args:
                        output = str(root).encode("utf-8")
                    elif "rev-parse" in args:
                        output = COMMIT.encode()
                    elif "ls-files" in args:
                        output = b"H tracked\0" if hidden is None else hidden
                    else:
                        output = b""
                    return subprocess.CompletedProcess(args, 0, output, b"")

                with self.subTest(hidden=hidden), patch("subprocess.run", git):
                    if hidden is None:
                        self.assertEqual(observe(root), ("v0.2.3", COMMIT))
                    else:
                        with self.assertRaisesRegex(ValueError, "requires a clean checkout.*index entries"):
                            observe(root)
                self.assertEqual((root / "pyproject.toml").read_bytes(), project)
                self.assertEqual([path.name for path in root.iterdir()], ["pyproject.toml"])

    def test_checkout_rejects_untrusted_only_path_before_launching_git(self):

        standalone = runpy.run_path(release_validation.__file__)["_checkout_identity"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for path in ("", "bin", str(root / "bin")):
                with (
                    self.subTest(path=path),
                    patch.dict(os.environ, {"PATH": path}),
                    patch("subprocess.run", side_effect=AssertionError("untrusted executable launched")),
                ):
                    with self.assertRaisesRegex(ValueError, "absolute PATH entry outside the checkout"):
                        require_release_checkout(root, COMMIT)
                    with self.assertRaisesRegex(ValueError, "absolute PATH entry outside the checkout"):
                        standalone(root)


class TestEvidenceInterfaces(unittest.TestCase):
    @override
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="evidence café ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        (self.checkout / "Cargo.toml").write_bytes(b'[package]\nname="sample"\nversion="1.2.3"\n')
        self.policy = interface_policy(self.root)
        self.output = self.root / "selection.json"
        self.command_file = self.root / "actions-output"
        self.command_file.write_bytes(b"prior=value\n")
        self.args = [
            "release",
            "evidence",
            "verify",
            "evidence.toml",
            "--checkout",
            str(self.checkout),
            "--commit",
            COMMIT,
            "--version",
            "1.2.3",
            "--output",
            str(self.output),
            "--github-output",
            str(self.command_file),
        ]

    def test_sibling_forks_keep_independent_handoffs_for_the_same_commit_and_tag(self):
        from research_repo_tools.release_backup import evidence_directory

        fork = self.root / "second checkout"
        fork.mkdir()
        tag = "v1.2.3"
        external = self.root / "release-handoffs"
        upstream = evidence_directory(self.checkout, "example/package", tag, COMMIT)
        downstream = evidence_directory(fork, "fork/package", tag, COMMIT)
        self.assertEqual(upstream, external / "example" / "package" / tag / COMMIT / "evidence")
        self.assertEqual(downstream, external / "fork" / "package" / tag / COMMIT / "evidence")
        for path in (upstream, downstream):
            path.mkdir(parents=True)
        self.assertEqual(evidence_directory(fork, "EXAMPLE/Package", tag, COMMIT), upstream)
        self.assertEqual(
            evidence_directory(self.checkout, release_validation.REPOSITORY, tag, COMMIT),
            external / "research-repo-tools" / tag / COMMIT / "evidence",
        )
        portable = evidence_directory(fork, "con/package.", tag, COMMIT)
        portable.mkdir(parents=True)
        self.assertEqual(portable, external / "%636f6e" / "%7061636b6167652e" / tag / COMMIT / "evidence")

    def test_pre_tag_cargo_backup_replays_signed_zip_and_rejects_drift(self):
        from research_repo_tools import config
        from research_repo_tools.release_backup import accept_native_evidence, evidence_directory, require_tag_evidence

        self.enterContext(patch("research_repo_tools.release_workflow._released_workflow_policy", return_value=None))
        policy = replace(CARGO, signing_job=SOURCE.signing_job)
        tooling = self.checkout / "tooling"
        tooling.mkdir()
        interface_policy(tooling, policy).rename(tooling / "release-evidence.toml")
        settings = config.parse(
            {
                "publishing": {
                    "registry": "crates-io",
                    "package": "sample",
                    "repository": "example/package",
                    "required-checks": [{"name": "linux", "app-id": 7}],
                }
            },
            root=self.checkout,
        )
        provider = Provider(policy)
        archive = self.root / "sample-1.2.3.crate"
        archive.write_bytes(crate())
        provider.retain(create_evidence_manifest(policy, "1.2.3", COMMIT, 123, 2, provider.read, archive=archive, tools=TOOLS), archive.read_bytes())
        directory = evidence_directory(self.checkout, "example/package", "v1.2.3", COMMIT)
        tag = "v1.2.3"
        with (
            patch("research_repo_tools.measurement.resolve_revision", return_value=COMMIT),
            patch("research_repo_tools.release_interfaces.require_release_checkout") as checkout,
            patch("research_repo_tools.release_validation.api", side_effect=lambda endpoint, **kwargs: provider.read(endpoint)),
            patch("research_repo_tools.release_validation.subprocess.run", provider.execute),
        ):
            interface_policy(tooling, SOURCE).replace(tooling / "release-evidence.toml")
            with self.assertRaisesRegex(ValueError, "signed cargo-archive evidence"):
                accept_native_evidence(settings)
            with self.assertRaisesRegex(ValueError, "signed cargo-archive evidence"):
                require_tag_evidence(settings, tag, COMMIT)
            self.assertFalse(directory.exists())
            interface_policy(tooling, policy).replace(tooling / "release-evidence.toml")
            with self.assertRaisesRegex(ValueError, "missing accepted pre-tag"):
                require_tag_evidence(settings, tag, COMMIT)
            override_policy = (tooling / "release-evidence.toml").rename(tooling / "custom.toml")
            with self.assertRaisesRegex(ValueError, "configured native policy.*tooling/release-workflow.toml"):
                cli.run(cli.parser().parse_args(["release", "evidence", "accept", str(override_policy)]), settings)
            self.assertFalse(directory.exists())
            (tooling / "release-workflow.toml").write_bytes(b'schema = 1\nnative-policy = "tooling/custom.toml"\n')
            original_policy = override_policy.read_bytes()

            def replace_policy(endpoint, **kwargs):
                if override_policy.is_file():
                    override_policy.unlink()
                    override_policy.mkdir()
                return provider.read(endpoint)

            with patch("research_repo_tools.release_validation.api", side_effect=replace_policy), self.assertRaisesRegex(ValueError, "unsupported-kind"):
                accept_native_evidence(settings)
            self.assertFalse(directory.exists())
            override_policy.rmdir()
            override_policy.write_bytes(original_policy)
            accept = cli.parser().parse_args(["release", "evidence", "accept", "tooling/custom.toml"])

            def reserve_destination(endpoint, **kwargs):
                directory.mkdir(exist_ok=True)
                return provider.read(endpoint)

            with patch("research_repo_tools.release_validation.api", side_effect=reserve_destination), self.assertRaisesRegex(ValueError, "selection.json"):
                cli.run(accept, settings)
            self.assertEqual(list(directory.iterdir()), [])
            directory.rmdir()

            def competing_rename(candidate, destination):
                self.assertEqual(destination, directory)
                shutil.copytree(candidate, destination, ignore=omitted)
                raise FileExistsError("competing evidence directory won the rename")

            omitted = shutil.ignore_patterns("acceptance.json")
            with patch.object(Path, "rename", competing_rename), self.assertRaises(ValueError) as conflict:
                cli.run(accept, settings)
            self.assertIn("competing evidence directory won the rename", str(conflict.exception))
            self.assertIn(f"incomplete or invalid accepted release evidence: {directory / 'acceptance.json'}", str(conflict.exception))
            self.assertEqual((directory / "42.zip").read_bytes(), provider.payload)
            directory.rename(self.root / "incomplete competing evidence")

            omitted = None
            with patch.object(Path, "rename", competing_rename), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.run(accept, settings), 0)
            enrolled = {path.name: path.read_bytes() for path in directory.iterdir()}
            self.assertEqual(enrolled["42.zip"], provider.payload)
            record = json.loads(enrolled["selection.json"])
            self.assertEqual(record["run"]["head_sha"], COMMIT)
            self.assertEqual(record["run"]["run_attempt"], 2)
            self.assertEqual(record["policy"]["signing_job"], {"sign": ["Capture", "Sign", "Upload"]})
            self.assertEqual(json.loads(enrolled["acceptance.json"])["archives"], {"42.zip": provider.artifact["digest"]})

            provider.commands.clear()
            files = {}
            self.assertEqual(accept_native_evidence(settings, collect_files=files), (directory, enrolled["selection.json"]))
            self.assertEqual(files, {archive.name: archive.read_bytes()})
            self.assertEqual(require_tag_evidence(settings, tag, COMMIT), COMMIT)
            self.assertFalse(any(command[-1].endswith("/zip") for command in provider.commands))
            checkout.assert_called_with(self.checkout, COMMIT)
            self.assertFalse(any("git/ref/tags/" in endpoint for endpoint in provider.requests))
            with patch.dict(provider.artifact, {"expired": True}), self.assertRaisesRegex(ValueError, "expired"):
                accept_native_evidence(settings)
            provider.run["run_attempt"] = 3
            with self.assertRaisesRegex(ValueError, "attempt changed"):
                require_tag_evidence(settings, tag, COMMIT)
            provider.run["run_attempt"] = 2
            provider.artifact["id"] = 43
            with self.assertRaises(ValueError):
                accept_native_evidence(settings)
            self.assertEqual({path.name: path.read_bytes() for path in directory.iterdir()}, enrolled)
            provider.artifact["id"] = 42
            (directory / "42.zip").write_bytes(b"damaged")
            with self.assertRaisesRegex(ValueError, "size or SHA-256"):
                require_tag_evidence(settings, tag, COMMIT)
            self.assertEqual((directory / "42.zip").read_bytes(), b"damaged")
            (directory / "42.zip").write_bytes(enrolled["42.zip"])

            # A maintainer can archive the complete untagged handoff before accepting a newly reviewed attempt.
            provider.run["run_attempt"] = 3
            for job in provider.jobs:
                job["run_attempt"] = 3
            provider.certificate["runInvocationURI"] = "https://github.com/example/package/actions/runs/123/attempts/3"
            provider.artifact.update(id=44, name=f"{policy.artifact_prefix}-123-3")
            provider.retain(create_evidence_manifest(policy, "1.2.3", COMMIT, 123, 3, provider.read, archive=archive, tools=TOOLS), archive.read_bytes())
            with self.assertRaisesRegex(ValueError, "attempt changed"):
                accept_native_evidence(settings)
            archived = directory.parent.with_name(f"{COMMIT}-attempt-2")
            directory.parent.rename(archived)
            with self.assertRaisesRegex(ValueError, "missing accepted pre-tag"):
                require_tag_evidence(settings, tag, COMMIT)
            path, renewed = accept_native_evidence(settings)
            self.assertEqual(path, directory)
            self.assertEqual(json.loads(renewed)["run"]["run_attempt"], 3)
            self.assertEqual(require_tag_evidence(settings, tag, COMMIT), COMMIT)
            self.assertEqual({path.name: path.read_bytes() for path in (archived / "evidence").iterdir()}, enrolled)

    def test_pre_tag_policy_requires_bounded_regular_file(self):
        from research_repo_tools.release_evidence import MAX_METADATA_BYTES

        tooling = self.checkout / "tooling"
        tooling.mkdir()
        policy = tooling / "release-evidence.toml"
        (self.checkout / "pyproject.toml").write_bytes(
            b'[tool.research-repo-tools.publishing]\nregistry = "crates-io"\npackage = "sample"\nrepository = "example/package"\n'
            b'required-checks = [{name = "linux", app-id = 7}]\n'
        )
        command = [sys.executable, "-I", "-B", "-X", "utf8", "-m", "research_repo_tools", "--root", str(self.checkout), "release", "evidence", "accept"]

        def rejected(diagnostic):
            result = subprocess.run(command, cwd=self.checkout, capture_output=True, timeout=30, check=False)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(diagnostic, result.stderr)
            self.assertFalse((self.root / "release-handoffs").exists())

        policy.write_bytes(b"#" * (MAX_METADATA_BYTES + 1))
        rejected(b"exceeds the byte budget")
        policy.unlink()
        policy.mkdir()
        rejected(b"unsupported-kind")
        mkfifo = getattr(os, "mkfifo", None)
        if mkfifo is not None:
            policy.rmdir()
            mkfifo(policy)
            rejected(b"unsupported-kind")

    def test_package_selection_requires_a_policy_inside_the_checkout(self):
        from research_repo_tools import config
        from research_repo_tools.release_metadata import configured_metadata_policy
        from research_repo_tools.release_workflow import cargo_target

        settings = config.parse(
            {
                "publishing": {
                    "registry": "crates-io",
                    "package": "sample",
                    "repository": "example/package",
                    "required-checks": [{"name": "linux", "app-id": 7}],
                }
            },
            root=self.checkout,
        )
        tooling = self.checkout / "tooling"
        tooling.mkdir()
        self.assertEqual(configured_metadata_policy(settings), settings.release)
        options = tooling / "release-workflow.toml"
        options.write_bytes(b'schema=1\nnative-policy="policies/native.toml"\n')
        with self.assertRaisesRegex(FileNotFoundError, "missing native evidence policy"):
            configured_metadata_policy(settings)
        outside = self.root / "outside"
        outside.mkdir()
        policy = outside / "native.toml"
        policy.write_bytes(self.policy.read_bytes())
        alias = self.checkout / "policies"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", alias.name, r"..\outside"], cwd=self.checkout, check=True, capture_output=True, timeout=30)
            self.assertTrue(alias.is_junction())
        else:
            alias.mkdir()
            (alias / policy.name).symlink_to(policy)
        self.assertTrue((alias / policy.name).samefile(policy))
        for select in (configured_metadata_policy, cargo_target):
            with self.subTest(select=select.__name__), self.assertRaisesRegex(ValueError, "regular file|unsupported-kind"):
                select(settings)
        options.unlink()
        tooling.rmdir()
        alias.rename(tooling)
        default = tooling / "release-evidence.toml"
        if os.name != "nt":
            (tooling / policy.name).rename(default)
            policy.unlink()
            self.assertTrue(default.is_symlink())
        self.assertFalse(default.exists())
        with self.assertRaisesRegex(ValueError, "regular file|unsupported-kind"):
            configured_metadata_policy(settings)

    def test_built_in_distribution_acceptance_rejects_an_explicit_policy_before_verifying(self):
        from research_repo_tools import config

        settings = config.parse(
            {
                "publishing": {
                    "registry": "pypi",
                    "package": "research-repo-tools",
                    "repository": release_validation.REPOSITORY,
                    "required-checks": [{"name": "linux", "app-id": 7}],
                }
            },
            root=self.checkout,
        )
        args = cli.parser().parse_args(["release", "evidence", "accept", "typo.toml"])
        with patch("research_repo_tools.release_backup.accept_distribution_evidence") as verify, self.assertRaisesRegex(ValueError, "omit the policy path"):
            cli.run(args, settings)
        verify.assert_not_called()

    def test_release_recipe_runs_locked_tooling_outside_checkout_with_real_uv(self):
        # Probe the real Just and uv boundary with offline wheels; the
        # evidence acceptance test exercises the verifier installed from RRT.
        from research_repo_tools.process import resolve_executable
        from tests.fixtures.wheels import fixture_wheel

        root = self.root / "python release café"
        root.mkdir()
        wheel = self.root / "research_repo_tools-1.2.3-py3-none-any.whl"
        info = "research_repo_tools-1.2.3.dist-info"
        main = (
            "import json, os, sys\nfrom pathlib import Path\n"
            "Path(os.environ['RRT_VERIFIER_MARKER']).touch()\n"
            "print(json.dumps([str(Path(__file__).resolve()), sys.argv[1:], sys.flags.isolated]))\n"
        )
        with zipfile.ZipFile(wheel, "w") as package:
            files = {
                f"{info}/METADATA": "Metadata-Version: 2.1\nName: research-repo-tools\nVersion: 1.2.3\n",
                f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
                "research_repo_tools/__init__.py": "",
                "research_repo_tools/__main__.py": main,
            }
            files[f"{info}/RECORD"] = "".join(f"{name},,\n" for name in (*files, f"{info}/RECORD"))
            for name, data in files.items():
                package.writestr(name, data)
        uv = resolve_executable("uv", cwd=root)
        version = subprocess.check_output([uv, "--version"], cwd=root, timeout=30).decode().split()[1]
        project = root / "pyproject.toml"
        project.write_text(
            '[project]\nname="release-fixture"\nversion="0.1.0"\nrequires-python=">=3.15"\n[dependency-groups]\ntooling=["research-repo-tools==1.2.3"]\n'
            f'[tool.uv]\nrequired-version="=={version}"\n[tool.uv.sources]\nresearch-repo-tools={{path="../{wheel.name}"}}\n',
            encoding="utf-8",
            newline="\n",
        )
        (root / "justfile").write_text(template("justfile"), encoding="utf-8", newline="\n")
        # An ordinary interpreter started from this checkout could import it.
        (root / "research_repo_tools.py").write_bytes(b'raise RuntimeError("checkout module was imported")\n')
        marker = self.root / "verifier-started"
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("UV_") or key.upper() == "UV_PYTHON_INSTALL_DIR"}
        env.update(UV_OFFLINE="1", UV_PYTHON=sys.executable, UV_CACHE_DIR=str(root / ".uv-cache"), RRT_VERIFIER_MARKER=str(marker))
        just = resolve_executable("just", cwd=root)
        subprocess.run([uv, "lock", "--offline"], cwd=root, env=env, check=True, capture_output=True, timeout=60)
        probe = subprocess.run([just, "release-evidence"], cwd=root, env=env, check=True, capture_output=True, timeout=60)
        path, args, isolated = json.loads(probe.stdout)
        self.assertEqual(args, ["release", "evidence", "accept"])
        self.assertEqual(isolated, 1)
        self.assertFalse(Path(path).is_relative_to(root))
        self.assertFalse((root / ".venv").exists())
        self.assertTrue(marker.is_file())
        marker.unlink()

        # The new requirement is satisfiable offline, so an unlocked run could start the verifier.
        lock = root / "uv.lock"
        original = lock.read_bytes()
        helper = self.root / "fixture_helper-1.0.0-py3-none-any.whl"
        helper.write_bytes(fixture_wheel("fixture-helper", "1.0.0", "py3-none-any"))
        project.write_bytes(
            project.read_bytes().replace(b'tooling=["research-repo-tools==1.2.3"]', b'tooling=["research-repo-tools==1.2.3", "fixture-helper==1.0.0"]')
            + f'fixture-helper={{path="../{helper.name}"}}\n'.encode()
        )
        stale = subprocess.run([just, "release-evidence"], cwd=root, env=env, check=False, capture_output=True, timeout=60)
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn(b"--locked", stale.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(lock.read_bytes(), original)
        subprocess.run([uv, "lock", "--offline"], cwd=root, env=env, check=True, capture_output=True, timeout=60)
        self.assertNotEqual(lock.read_bytes(), original)

    def test_cli_wait_uses_exact_main_run_without_setup_or_evidence_effects(self):
        provider = Provider(SOURCE)
        polls = 0

        def read(endpoint, **kwargs):
            nonlocal polls
            self.assertEqual(kwargs, {"repository": "example/package"})
            if endpoint.startswith("actions/workflows/13/runs?"):
                polls += 1
                provider.run.update(status="completed" if polls == 3 else "in_progress", conclusion="success" if polls == 3 else None)
            return provider.read(endpoint)

        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        output = io.StringIO()
        with (
            patch("research_repo_tools.release_interfaces.api", side_effect=read),
            patch("research_repo_tools.dependency_provenance.check_release_dependencies", side_effect=AssertionError("waiting must not run setup")),
            patch("subprocess.run", side_effect=AssertionError("waiting must not execute commands beyond the supplied read transport")),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            self.assertEqual(
                cli.main(["--root", str(self.root), "release", "evidence", "wait", "evidence.toml", "--commit", COMMIT, "--attempts", "3", "--interval", "0"]),
                0,
            )
        self.assertEqual(polls, 3)
        self.assertIn("https://github.com/example/package/actions/runs/123 (attempt 2)", output.getvalue())
        self.assertIn("Verify its release evidence", output.getvalue())
        self.assertIn("Waiting for exact main validation", errors.getvalue())
        self.assertNotIn("Waiting", output.getvalue())
        self.assertTrue(all(endpoint.startswith("actions/workflows/") for endpoint in provider.requests))
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, before)
        self.assertEqual(provider.commands, [])

    def test_cli_wait_rejects_failed_wrong_context_pending_and_changed_policy(self):
        diagnostics = {
            "failure": "missing or failed main-push validation",
            "cancelled": "missing or failed main-push validation",
            "wrong-commit": "expected the exact commit's trusted main-push",
            "pull_request": "expected the exact commit's trusted main-push",
            "pending": "still pending after the bounded wait",
            "status": "invalid validation run status",
            "policy": "release evidence policy changed while waiting",
            "policy-before-poll": "release evidence policy changed while waiting",
            "policy-selection": "release evidence policy changed while waiting",
        }
        for defect, diagnostic in diagnostics.items():
            with self.subTest(defect=defect):
                interface_policy(self.root)
                provider = Provider(SOURCE)
                configuration = ["evidence.toml"]
                if defect == "policy-selection":
                    configuration = []
                    tooling = self.root / "tooling"
                    tooling.mkdir()
                    selection = tooling / "release-workflow.toml"
                    selection.write_bytes(b'schema=1\nnative-policy="evidence.toml"\n')
                if defect in ("failure", "cancelled"):
                    provider.run["conclusion"] = defect
                elif defect == "wrong-commit":
                    provider.run["head_sha"] = "b" * 40
                elif defect == "pull_request":
                    provider.run["event"] = defect
                elif defect == "pending":
                    provider.run.update(status="in_progress", conclusion=None)
                elif defect == "status":
                    provider.run.pop("status")

                def read(endpoint, **kwargs):
                    result = provider.read(endpoint)
                    if defect == "policy-selection" and endpoint == "actions/workflows/ci.yml":
                        selection.write_bytes(b'schema=1\nnative-policy="other.toml"\n')
                    if (defect == "policy" and endpoint.startswith("actions/workflows/13/runs?")) or (
                        defect == "policy-before-poll" and endpoint == "actions/workflows/ci.yml"
                    ):
                        self.policy.write_bytes(self.policy.read_bytes() + b"\n# changed during observation\n")
                    return result

                with (
                    patch("research_repo_tools.release_interfaces.api", side_effect=read),
                    patch("research_repo_tools.dependency_provenance.check_release_dependencies", side_effect=AssertionError("waiting must not run setup")),
                    patch("subprocess.run", side_effect=AssertionError("waiting must not execute commands beyond the supplied read transport")),
                    contextlib.redirect_stdout(io.StringIO()) as output,
                    contextlib.redirect_stderr(io.StringIO()) as errors,
                ):
                    self.assertEqual(
                        cli.main(["--root", str(self.root), "release", "evidence", "wait", *configuration, "--commit", COMMIT, "--attempts", "1"]), 1
                    )
                self.assertEqual(output.getvalue(), "")
                self.assertIn(diagnostic, errors.getvalue())
                self.assertNotIn("Traceback", errors.getvalue())
                self.assertFalse(self.output.exists())
                if defect == "policy-before-poll":
                    self.assertEqual(provider.requests, ["actions/workflows/ci.yml"])

    def test_configured_guarantees_are_distinct_and_strict(self):
        for policy in (SOURCE, CARGO):
            with self.subTest(guarantee=policy.guarantee):
                self.assertEqual(load_evidence_policy(interface_policy(self.root, policy)), policy)
        original = interface_policy(self.root).read_bytes()
        for before, after in (
            (b"schema = 1", b"schema = true"),
            (b"schema = 1", b"schema = 2"),
            (b'guarantee = "signed-source"', b'guarantee = "unsigned"'),
            (b'workflow-name = "CI"', b'workflow-name = "CI"\nunknown = "field"'),
        ):
            self.policy.write_bytes(original.replace(before, after))
            with self.assertRaises(ValueError):
                load_evidence_policy(self.policy)

    def test_cli_file_handoff_and_post_approval_attempt_revalidation(self):
        from research_repo_tools.dependency_provenance import check_release_dependencies

        provider = Provider(SOURCE)
        provider.retain(create_evidence_manifest(SOURCE, "1.2.3", COMMIT, 123, 2, provider.read))
        with (
            patch("research_repo_tools.release_interfaces.api", side_effect=lambda endpoint, **kwargs: provider.read(endpoint)),
            patch("research_repo_tools.dependency_provenance.check_release_dependencies", wraps=check_release_dependencies) as dependencies,
            patch("research_repo_tools.release_interfaces.require_release_checkout") as observe,
            patch("research_repo_tools.release_validation.subprocess.run", provider.execute),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(["--root", str(self.root), *self.args]), 0)
            self.assertGreaterEqual(observe.call_count, 3)
            dependencies.assert_called_once()
            original = self.output.read_bytes()
            command = self.command_file.read_bytes()
            identity_line = next(line for line in command.splitlines() if line.startswith(b"identity="))
            self.assertEqual(json.loads(identity_line.split(b"=", 1)[1]), json.loads(original))
            provider.run["run_attempt"] = 3
            args = [*self.args, "--expected", str(self.output)]
            args[args.index("--output") + 1] = str(self.root / "revalidated.json")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["--root", str(self.root), *args]), 1)
            self.assertEqual(dependencies.call_count, 2)
            self.assertFalse((self.root / "revalidated.json").exists())
            self.assertEqual(self.output.read_bytes(), original)
            self.assertEqual(self.command_file.read_bytes(), command)

    def test_cli_malformed_workflow_preserves_handoffs_and_reports_only_to_stderr(self):
        provider = Provider(SOURCE)
        del provider.workflow["id"]
        self.output.write_bytes(b"previous approval\n")
        for presentation in ("status", "json", "summary"):
            provider.requests.clear()
            with (
                self.subTest(presentation=presentation),
                patch("research_repo_tools.release_interfaces.api", side_effect=lambda endpoint, **kwargs: provider.read(endpoint)),
                patch("research_repo_tools.release_interfaces.require_release_checkout"),
                patch("research_repo_tools.release_validation.subprocess.run", provider.execute),
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(io.StringIO()) as diagnostic,
            ):
                self.assertEqual(cli.main(["--root", str(self.root), *self.args, "--format", presentation]), 1)
            self.assertEqual(output.getvalue(), "")
            self.assertIn("workflow ID must be a positive integer", diagnostic.getvalue())
            self.assertNotIn("Traceback", diagnostic.getvalue())
            self.assertEqual(self.output.read_bytes(), b"previous approval\n")
            self.assertEqual(self.command_file.read_bytes(), b"prior=value\n")
            self.assertEqual(provider.requests, ["actions/workflows/ci.yml"])
            self.assertEqual(provider.commands, [])

    def test_summary_and_json_preserve_handoffs_and_never_accept_failed_evidence(self):
        provider = Provider(SOURCE)
        provider.retain(create_evidence_manifest(SOURCE, "1.2.3", COMMIT, 123, 2, provider.read))
        with (
            patch("research_repo_tools.release_interfaces.api", side_effect=lambda endpoint, **kwargs: provider.read(endpoint)),
            patch("research_repo_tools.release_interfaces.require_release_checkout"),
            # This transport accepts only inert artifact/signature operations;
            # any build, test, acquisition or unexpected process is a failure.
            patch("research_repo_tools.release_validation.subprocess.run", provider.execute),
        ):
            records = []
            commands = []
            for presentation in ("status", "summary", "json"):
                self.command_file.write_bytes(b"prior=value\n")
                with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as diagnostic:
                    self.assertEqual(cli.main(["--root", str(self.root), *self.args, "--format", presentation]), 0)
                self.assertEqual(diagnostic.getvalue(), "")
                records.append(self.output.read_bytes())
                commands.append(self.command_file.read_bytes())
                if presentation == "summary":
                    summary = output.getvalue()
                    for expected in (
                        "v1.2.3",
                        COMMIT,
                        "run 123, attempt 2",
                        "Package evidence: passed (signed-source)",
                        "package-byte equivalence is not established",
                        "Benchmark evidence: not configured",
                        "Signature: passed",
                        "Artifact integrity: passed",
                    ):
                        self.assertIn(expected, summary)
                elif presentation == "json":
                    self.assertEqual(output.getvalue().encode(), records[-1])
            self.assertEqual(records, [records[0]] * 3)
            self.assertEqual(commands, [commands[0]] * 3)
            provider.run["run_attempt"] = 3
            args = [*self.args, "--format", "summary", "--expected", str(self.output)]
            args[args.index("--output") + 1] = str(self.root / "failed.json")
            with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as diagnostic:
                self.assertEqual(cli.main(["--root", str(self.root), *args]), 1)
            self.assertEqual(output.getvalue(), "")
            self.assertIn("attempt changed", diagnostic.getvalue())
            self.assertFalse((self.root / "failed.json").exists())
            self.assertEqual(self.output.read_bytes(), records[-1])
            self.assertEqual(self.command_file.read_bytes(), commands[-1])

    def test_summary_waits_for_handoff_transaction_and_retry_preserves_identity(self):
        from research_repo_tools.files import _replace_path

        provider = Provider(SOURCE)
        provider.retain(create_evidence_manifest(SOURCE, "1.2.3", COMMIT, 123, 2, provider.read))
        prior = {path.relative_to(self.root): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}
        attempted = []

        def fail_command(source, destination):
            if source.suffix == ".tmp" and destination in (self.output, self.command_file):
                attempted.append(destination)
                if destination == self.command_file:
                    self.assertTrue(self.output.exists(), "exercise rollback after the selection was written")
                    raise OSError("Actions output replacement denied")
            _replace_path(source, destination)

        with (
            patch("research_repo_tools.release_interfaces.api", side_effect=lambda endpoint, **kwargs: provider.read(endpoint)),
            patch("research_repo_tools.release_interfaces.require_release_checkout"),
            patch("research_repo_tools.release_validation.subprocess.run", provider.execute),
        ):
            with (
                patch("research_repo_tools.files._replace_path", side_effect=fail_command),
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(io.StringIO()) as diagnostic,
            ):
                self.assertEqual(cli.main(["--root", str(self.root), *self.args, "--format", "summary"]), 1)
            self.assertEqual(attempted, [self.output, self.command_file])
            self.assertEqual(output.getvalue(), "")
            self.assertIn("Actions output replacement denied", diagnostic.getvalue())
            self.assertEqual({path.relative_to(self.root): path.read_bytes() for path in self.root.rglob("*") if path.is_file()}, prior)
            with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as diagnostic:
                self.assertEqual(cli.main(["--root", str(self.root), *self.args, "--format", "summary"]), 0)
            self.assertIn("Release evidence verified", output.getvalue())
            self.assertEqual(diagnostic.getvalue(), "")
            selected = self.output.read_bytes()
            self.assertEqual(json.loads(selected)["run"]["run_attempt"], 2)
            command = self.command_file.read_bytes()
            self.assertTrue(command.startswith(prior[self.command_file.relative_to(self.root)]))
            identity_lines = [line.split(b"=", 1)[1] for line in command.splitlines() if line.startswith(b"identity=")]
            self.assertEqual([json.loads(line) for line in identity_lines], [json.loads(selected)])

    def test_summary_states_optional_signature_and_actual_archive_guarantee(self):
        provider = Provider(CARGO)
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "sample.crate"
            archive.write_bytes(crate())
            provider.retain(create_evidence_manifest(CARGO, "1.2.3", COMMIT, 123, 2, provider.read, archive=archive, tools=TOOLS), archive.read_bytes())
            with patch("research_repo_tools.release_validation.subprocess.run", provider.execute):
                selected = verify_release_evidence(CARGO, "1.2.3", COMMIT, provider.read)
            summary = render_release_summary(json.loads(selected))
            self.assertIn("Package evidence: passed (cargo-archive)", summary)
            self.assertIn("registry bytes are not established", summary)
            self.assertIn("Cargo reproduction: not requested", summary)
            self.assertIn("Signature: not configured", summary)

    def test_json_stdout_preserves_handoff_bytes_under_legacy_encoding_and_crlf(self):
        policy = replace(SOURCE, validation=replace(VALIDATION, workflow_name="CI café β → γ"))
        interface_policy(self.root, policy)
        provider = Provider(policy)
        provider.run["name"] = provider.workflow["name"] = policy.validation.workflow_name
        provider.retain(create_evidence_manifest(policy, "1.2.3", COMMIT, 123, 2, provider.read))
        environment = {
            "GITHUB_REPOSITORY": policy.validation.repository,
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": COMMIT,
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "2",
        }
        with (
            patch("research_repo_tools.release_interfaces.api", side_effect=lambda endpoint, **kwargs: provider.read(endpoint)),
            patch("research_repo_tools.release_interfaces.require_release_checkout"),
            patch("research_repo_tools.release_validation.subprocess.run", provider.execute),
            patch.dict(os.environ, environment),
        ):
            for operation in ("create", "verify"):
                args = [*self.args, "--format", "json"]
                args[2] = operation
                if operation == "create":
                    args.extend(("--attempt", "2", "--run-id", "123"))
                target = self.root / f"{operation}.json"
                args[args.index("--output") + 1] = str(target)
                for encoding in ("utf-8", "cp1252"):
                    for newline in ("\n", "\r\n"):
                        with self.subTest(operation=operation, encoding=encoding, newline=newline):
                            self.command_file.write_bytes(b"prior=value\n")
                            with io.BytesIO() as buffer, io.TextIOWrapper(buffer, encoding=encoding, errors="strict", newline=newline) as stdout:
                                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()) as diagnostic:
                                    self.assertEqual(cli.main(["--root", str(self.root), *args]), 0)
                                stdout.flush()
                                self.assertEqual(stdout.errors, "strict", "restore the caller's stream policy")
                                self.assertEqual(diagnostic.getvalue(), "")
                                self.assertEqual(buffer.getvalue(), target.read_bytes())
                                self.assertIn("café β → γ".encode(), buffer.getvalue())
                            identities = [line.split(b"=", 1)[1] for line in self.command_file.read_bytes().splitlines() if line.startswith(b"identity=")]
                            self.assertEqual([json.loads(line) for line in identities], [json.loads(target.read_bytes())])
        # Exercise a real pipe as well as the deterministic Windows text model.
        payload = b'{"label":"caf\xc3\xa9 \xce\xb2"}\r\n'
        child = (
            "import sys; from research_repo_tools.release_interfaces import _present_evidence; "
            "sys.stdout.reconfigure(encoding='cp1252', errors='strict', newline='\\r\\n'); "
            "_present_evidence(bytes.fromhex(sys.argv[1]), 'json')"
        )
        result = subprocess.run([sys.executable, "-I", "-c", child, payload.hex()], capture_output=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.stdout, payload)

    def test_maintainer_distribution_summary_uses_existing_inspection_result(self):
        result = {
            "tag": "v1.2.3",
            "commit": COMMIT,
            "run": {"head_sha": COMMIT, "id": 123, "run_attempt": 2, "path": ".github/workflows/ci.yml"},
            "artifact": {"id": 42, "digest": "sha256:" + "a" * 64},
            "files": {"sample.whl": "b" * 64, "sample.tar.gz": "c" * 64},
        }
        summary = render_distribution_summary(result)
        for expected in (
            "research-repo-tools v1.2.3",
            COMMIT,
            "run 123, attempt 2",
            "exact retained wheel/sdist bytes",
            "Signature: passed",
            "Benchmark evidence: not configured",
            "immutable artifact 42",
            "SHA-256 " + "b" * 64 + "  sample.whl",
            "SHA-256 " + "c" * 64 + "  sample.tar.gz",
        ):
            self.assertIn(expected, summary)

    def test_maintainer_output_and_diagnostics_respect_console_boundaries(self):

        result = {
            "tag": "v1.2.3",
            "commit": COMMIT,
            "run": {"head_sha": COMMIT, "id": 123, "run_attempt": 2, "path": ".github/workflows/ci.yml", "name": "CI café β"},
            "artifact": {"id": 42, "digest": "sha256:" + "a" * 64},
        }
        for entry in (release_validation.main, runpy.run_path(release_validation.__file__)["main"]):
            for presentation in ("summary", "json", "failure"):
                with self.subTest(source_runner=entry is not release_validation.main, presentation=presentation):
                    with (
                        io.BytesIO() as output,
                        io.BytesIO() as errors,
                        io.TextIOWrapper(output, encoding="cp1252", errors="strict", newline="\r\n") as stdout,
                        io.TextIOWrapper(errors, encoding="cp1252", errors="strict", newline="\r\n") as stderr,
                        patch("sys.stdout", stdout),
                        patch("sys.stderr", stderr),
                        patch("sys.argv", ["release_assets.py", "evidence", "--format", "json" if presentation == "json" else "summary"]),
                    ):
                        inspections = []

                        def inspect(root):
                            inspections.append(root)
                            if presentation == "failure":
                                raise OSError(13, "access denied", "測定.json")
                            return result

                        with patch.dict(entry.__globals__, {"inspect_evidence": inspect}):
                            self.assertEqual(entry(), 1 if presentation == "failure" else 0)
                        stdout.flush()
                        stderr.flush()
                        self.assertEqual(inspections, [Path.cwd()])
                        self.assertEqual((stdout.errors, stderr.errors), ("strict", "strict"))
                        if presentation == "failure":
                            self.assertEqual(output.getvalue(), b"")
                            self.assertIn(b"access denied", errors.getvalue())
                            self.assertIn(b"\\u6e2c\\u5b9a.json", errors.getvalue())
                        else:
                            self.assertEqual(errors.getvalue(), b"")
                            if presentation == "summary":
                                self.assertIn(b"CI caf\xe9 \\u03b2", output.getvalue())
                                self.assertIn(b"Signature: passed", output.getvalue())
                            else:
                                expected = (json.dumps(result, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
                                self.assertEqual(output.getvalue(), expected)
        # The direct source entry point must remain stdlib-only under -I -S.
        script = "import runpy,sys; path=sys.argv[1]; sys.argv=['release_assets.py','evidence','--help']; runpy.run_path(path)['main']()"
        probe = subprocess.run([sys.executable, "-I", "-S", "-c", script, release_validation.__file__], capture_output=True, timeout=30, check=False)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertIn(b"--format", probe.stdout)
        self.assertEqual(probe.stderr, b"")

    def test_relative_evidence_paths_follow_root_from_another_directory(self):
        caller = self.root / "caller"
        caller.mkdir()
        args = [*self.args]
        for flag in ("--checkout", "--output", "--github-output"):
            index = args.index(flag) + 1
            args[index] = str(Path(args[index]).relative_to(self.root))
        with contextlib.chdir(caller), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(interface_fixture(self.root, args), 0)
            original = self.output.read_bytes()
            args += ["--expected", "selection.json"]
            args[args.index("--output") + 1] = "revalidated.json"
            self.assertEqual(interface_fixture(self.root, args), 0)
        self.assertEqual((self.root / "revalidated.json").read_bytes(), original)
        self.assertIn(b"identity=", self.command_file.read_bytes())
        self.assertEqual(list(caller.iterdir()), [])

    def test_create_requires_executing_push_and_observed_package(self):
        provider = Provider(SOURCE)
        args = [*self.args]
        args[2] = "create"
        args += ["--run-id", "123", "--attempt", "2"]
        environment = {
            "GITHUB_REPOSITORY": "example/package",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": COMMIT,
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "2",
        }
        with (
            patch("research_repo_tools.release_interfaces.api", side_effect=lambda endpoint, **kwargs: provider.read(endpoint)),
            patch("research_repo_tools.release_interfaces.require_release_checkout"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with patch.dict(os.environ, {**environment, "GITHUB_EVENT_NAME": "pull_request"}):
                self.assertEqual(cli.main(["--root", str(self.root), *args]), 1)
            self.assertFalse(self.output.exists())
            with patch.dict(os.environ, environment):
                self.assertEqual(cli.main(["--root", str(self.root), *args]), 0)
            self.assertEqual(self.output.read_bytes(), create_evidence_manifest(SOURCE, "1.2.3", COMMIT, 123, 2, provider.read))
            (self.checkout / "Cargo.toml").write_bytes(b'[package]\nname="wrong"\nversion="1.2.3"\n')
            with contextlib.redirect_stderr(io.StringIO()) as diagnostics:
                self.assertEqual(cli.main(["--root", str(self.root), *self.args]), 1)
            self.assertIn("observed checkout package/version differs from release assertions", diagnostics.getvalue())

    def test_cli_preserves_nested_recovery_diagnostics_and_redacts_secrets(self):
        failure = ExceptionGroup(
            "File update failed and rollback was incomplete",
            [
                OSError("publication denied ghp_test_secret"),
                RecoveryError(self.output, None, PermissionError("rollback denied")),
            ],
        )
        with (
            patch("research_repo_tools.release_interfaces.run_evidence", side_effect=failure),
            contextlib.redirect_stderr(io.StringIO()) as diagnostics,
        ):
            self.assertEqual(cli.main(["--root", str(self.root), *self.args]), 1)
        message = diagnostics.getvalue()
        self.assertIn("publication denied <redacted-token>", message)
        self.assertIn(f"failed to restore {self.output}: rollback denied", message)
        self.assertNotIn("ghp_test_secret", message)

    def test_missing_unwritable_and_failed_output_transactions_preserve_records(self):
        from research_repo_tools.files import _replace_path

        self.output.write_bytes(b"original")
        prior = self.command_file.read_bytes()
        with self.assertRaises(FileNotFoundError):
            write_release_outputs(self.output, b"original", github_output=self.root / "missing", values={"identity": "value"})
        self.assertFalse((self.root / "missing").exists())

        def fail_command(source, destination):
            if destination == self.command_file and source.suffix == ".tmp":
                raise OSError("output denied")
            _replace_path(source, destination)

        archive = self.root / "retained.crate"
        with patch("research_repo_tools.files._replace_path", side_effect=fail_command), self.assertRaises(OSError):
            write_release_outputs(self.output, b"original", github_output=self.command_file, values={"identity": "value"}, additional={archive: b"verified"})
        self.assertFalse(archive.exists())
        self.assertEqual(self.output.read_bytes(), b"original")
        self.assertEqual(self.command_file.read_bytes(), prior)
        opening = Path.open

        def unwritable(path, mode="r", *args, **kwargs):
            if path == self.command_file and mode == "rb+":
                raise PermissionError("unwritable command file")
            return opening(path, mode, *args, **kwargs)

        with patch.object(Path, "open", unwritable), self.assertRaises(PermissionError):
            write_release_outputs(self.output, b"original", github_output=self.command_file, values={"identity": "value"})
        with self.assertRaisesRegex(ValueError, "different evidence"):
            write_release_outputs(self.output, b"changed")
        self.assertEqual(self.command_file.read_bytes(), prior)
        self.assertEqual(self.output.read_bytes(), b"original")

    def test_normal_and_quiet_just_produce_the_same_file_based_identity(self):
        from tests.fixture_environment import justfile_with_uv_launcher

        just = shutil.which("just")
        self.assertIsNotNone(just, "Just is a required fixture prerequisite")
        assert just is not None
        uv = shutil.which("uv")
        assert uv is not None
        version = subprocess.check_output([uv, "--version"], cwd=self.root, timeout=30).decode().split()[1]
        (self.root / "pyproject.toml").write_bytes(f'[tool.uv]\nrequired-version="=={version}"\n'.encode())
        driver = self.root / "driver.py"
        driver.write_text(
            "import sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})\n"
            "from tests.fixtures.release_evidence import interface_fixture\n"
            "assert sys.argv[1:6] == ['run', '--locked', '--group', 'dev', 'research-repo-tools']\n"
            "raise SystemExit(interface_fixture(Path.cwd(), sys.argv[6:]))\n",
            encoding="utf-8",
            newline="\n",
        )
        justfile = justfile_with_uv_launcher(template("justfile"), sys.executable, str(driver))
        (self.root / "justfile").write_text(justfile, encoding="utf-8", newline="\n")
        records = []
        for quiet in (False, True):
            self.output.unlink(missing_ok=True)
            self.command_file.write_bytes(b"prior=value\n")
            result = subprocess.run(
                [just, *(["--quiet"] if quiet else []), "release-evidence", *self.args[2:]], cwd=self.root, capture_output=True, encoding="utf-8", timeout=60
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('"artifact"', result.stdout)
            records.append((self.output.read_bytes(), self.command_file.read_bytes()))
        self.assertEqual(records[0], records[1])


def python_distributions(*, package="example-app", version="1.2.3", extra=None, members=()):
    """Tiny inert archives; content bytes and original member names are deliberate."""
    metadata = f"Metadata-Version: 2.4\nName: {package}\nVersion: {version}\n".encode()
    assert PYTHON.distributions is not None
    result = {}
    for name in PYTHON.distributions.filenames(PYTHON.package, "1.2.3"):
        stream = io.BytesIO()
        if name.endswith(".whl"):
            entries = [("example_app-1.2.3.dist-info/METADATA", metadata), ("example_app/__init__.py", b"# caf\xc3\xa9\r\n"), *members]
            if extra is not None:
                entries.append((extra, b"adversarial"))
            with zipfile.ZipFile(stream, "w") as archive:
                for member, payload in entries:
                    entry = zipfile.ZipInfo()
                    # Assign after construction: Windows ZipInfo normalizes
                    # backslashes, which would erase the malformed-path fixture.
                    entry.filename = member + "/" if payload is None else member
                    archive.writestr(entry, b"" if payload is None else payload)
            with zipfile.ZipFile(io.BytesIO(stream.getvalue())) as archive:
                assert [entry.orig_filename for entry in archive.infolist()] == [member + "/" if payload is None else member for member, payload in entries]
        else:
            entries = [("example_app-1.2.3/PKG-INFO", metadata), *((f"example_app-1.2.3/{member}", payload) for member, payload in members)]
            with tarfile.open(fileobj=stream, mode="w:") as archive:
                for member, payload in entries:
                    entry = tarfile.TarInfo(member)
                    entry.type = tarfile.DIRTYPE if payload is None else tarfile.REGTYPE
                    entry.size = 0 if payload is None else len(payload)
                    archive.addfile(entry, None if payload is None else io.BytesIO(payload))
            with tarfile.open(fileobj=io.BytesIO(stream.getvalue()), mode="r:") as archive:
                assert [entry.name for entry in archive] == [member for member, _ in entries]
            stream = io.BytesIO(gzip.compress(stream.getvalue(), mtime=0))
        result[name] = stream.getvalue()
    return result


class TestPythonDistributionEvidence(unittest.TestCase):
    def test_registry_approval_rejects_unsupported_protocol_and_changed_local_bytes(self):
        from research_repo_tools.python_publication import PythonRegistryAuthority, approve_python_publication, verify_python_publication

        authority = PythonRegistryAuthority(
            "https://test.pypi.org", "maintainer", PYTHON.package, "example/package", ".github/workflows/publish.yml", "approval"
        )
        for options in (
            {"protocol": "simple"},
            {"authentication": "basic"},
            {"index_url": "https://user:secret@example.com"},
            {"index_url": "https://test.pypi.org:oops"},
            {"index_url": "https://test.pypi.org:65536"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                replace(authority, **options)
        assert PYTHON.distributions is not None
        policy = replace(PYTHON, distributions=replace(PYTHON.distributions, index_url=None))
        provider = self.provider(policy)
        selected = self.verify(provider, distributions=self.dist)
        with patch("research_repo_tools.release_validation.subprocess.run", provider.execute):
            approved = approve_python_publication(
                policy, "1.2.3", COMMIT, provider.read, selection=selected, authority=authority, distributions=self.dist, approve=True
            )
            for invalid in (b"", b"{}", approved + b"\n"):
                with self.subTest(approval=invalid), self.assertRaisesRegex(ValueError, "new approval"):
                    verify_python_publication(
                        policy, "1.2.3", COMMIT, provider.read, selection=selected, authority=authority, approval=invalid, distributions=self.dist
                    )

            def changed_registry(*args, **kwargs):
                (self.dist / "unexpected.whl").write_bytes(b"changed while checking registry")

            with (
                patch("research_repo_tools.python_publication.verify_published_distributions", side_effect=changed_registry),
                self.assertRaisesRegex(ValueError, "exactly these distributions"),
            ):
                verify_python_publication(
                    policy, "1.2.3", COMMIT, provider.read, selection=selected, authority=authority, approval=approved, distributions=self.dist, published=True
                )
            (self.dist / "unexpected.whl").unlink()
            provider.artifact["expired"] = True
            with self.assertRaises(ValueError):
                verify_python_publication(
                    policy, "1.2.3", COMMIT, provider.read, selection=selected, authority=authority, approval=approved, distributions=self.dist
                )

    def test_destination_undecided_requires_approval_of_original_bytes_and_authority(self):
        from research_repo_tools.python_publication import PythonRegistryAuthority, approve_python_publication, verify_python_publication

        assert PYTHON.distributions is not None
        authority = PythonRegistryAuthority(
            "https://test.pypi.org", "maintainer", PYTHON.package, PYTHON.validation.repository, ".github/workflows/publish.yml", "registry-approval"
        )
        for signing in (None, ("sign", ("Attest",))):
            with self.subTest(signing=signing):
                policy = replace(PYTHON, distributions=replace(PYTHON.distributions, index_url=None), signing_job=signing)
                provider = self.provider(policy)
                selected = self.verify(provider, distributions=self.dist)
                self.assertIsNone(json.loads(selected)["policy"]["distributions"]["index_url"])
                self.assertIn("not publishable", render_release_summary(json.loads(selected)))
                from research_repo_tools.release_interfaces import _present_evidence

                for candidate in (False, True):
                    payload = deterministic_json({"native": json.loads(selected)}) if candidate else selected
                    with self.subTest(candidate=candidate), contextlib.redirect_stdout(io.StringIO()) as status:
                        _present_evidence(payload, "status", candidate=candidate)
                    self.assertIn("destination undecided", status.getvalue())
                with patch("research_repo_tools.release_validation.subprocess.run", provider.execute):
                    with self.assertRaisesRegex(ValueError, "explicit approval"):
                        approve_python_publication(policy, "1.2.3", COMMIT, provider.read, selection=selected, authority=authority, distributions=self.dist)
                    approved = approve_python_publication(
                        policy, "1.2.3", COMMIT, provider.read, selection=selected, authority=authority, distributions=self.dist, approve=True
                    )
                    self.assertEqual(
                        verify_python_publication(
                            policy, "1.2.3", COMMIT, provider.read, selection=selected, authority=authority, approval=approved, distributions=self.dist
                        ),
                        approved,
                    )
                    for changed in (
                        replace(authority, account="another"),
                        replace(authority, index_url="https://pypi.org"),
                        replace(authority, workflow=".github/workflows/other.yml"),
                        replace(authority, environment="other"),
                    ):
                        with self.subTest(authority=changed), self.assertRaisesRegex(ValueError, "new approval"):
                            verify_python_publication(
                                policy, "1.2.3", COMMIT, provider.read, selection=selected, authority=changed, approval=approved, distributions=self.dist
                            )
                    provider.run["run_attempt"] = 3
                    with self.assertRaises(ValueError):
                        verify_python_publication(
                            policy, "1.2.3", COMMIT, provider.read, selection=selected, authority=authority, approval=approved, distributions=self.dist
                        )

    def test_installed_cli_separates_destination_free_evidence_from_registry_approval(self):
        # Handoff inputs use canonical native parents, including macOS /var.
        self.root, self.dist = self.root.resolve(), self.dist.resolve()
        assert PYTHON.distributions is not None
        policy = replace(PYTHON, distributions=replace(PYTHON.distributions, index_url=None))
        provider = self.provider(policy)
        selected = self.verify(provider, distributions=self.dist)
        evidence_policy = interface_policy(self.root, policy)
        selection = self.root / "selection.json"
        selection.write_bytes(selected)
        authority = self.root / "authority.toml"
        authority.write_bytes(
            (
                f'schema=1\nindex-url="https://test.pypi.org"\naccount="maintainer"\nproject="{policy.package}"\n'
                f'repository="{policy.validation.repository}"\nworkflow=".github/workflows/publish.yml"\n'
                'environment="registry-approval"\nprotocol="pypi-json"\nauthentication="none"\n'
            ).encode()
        )
        approved, verified = self.root / "approved.json", self.root / "verified.json"
        common = [
            str(evidence_policy.relative_to(self.root)),
            "--authority",
            str(authority),
            "--commit",
            COMMIT,
            "--version",
            "1.2.3",
            "--distributions",
            str(self.dist),
            "--expected",
            str(selection),
        ]
        with (
            patch("research_repo_tools.release_interfaces.api", side_effect=lambda endpoint, **kwargs: provider.read(endpoint)),
            patch("research_repo_tools.release_validation.subprocess.run", provider.execute),
            patch("research_repo_tools.python_publication.verify_published_distributions", return_value=self.hashes) as registry_check,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(["--root", str(self.root), "release", "evidence", "approve-python", *common, "--approve", "--output", str(approved)]), 0)
            self.assertEqual(
                cli.main(
                    ["--root", str(self.root), "release", "evidence", "verify-python-approval", *common, "--approval", str(approved), "--output", str(verified)]
                ),
                0,
            )
            registry_check.assert_not_called()
            self.assertEqual(approved.read_bytes(), verified.read_bytes())
            self.assertEqual(
                cli.main(
                    ["--root", str(self.root), "release", "evidence", "published-python", *common, "--approval", str(approved), "--output", str(verified)]
                ),
                0,
            )
            registry_check.assert_called_once_with(policy.package, "1.2.3", self.hashes, index_url="https://test.pypi.org")
            original = approved.read_bytes()
            authority.write_bytes(authority.read_bytes().replace(b"test.pypi.org", b"pypi.org"))
            with contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(
                    cli.main(
                        [
                            "--root",
                            str(self.root),
                            "release",
                            "evidence",
                            "verify-python-approval",
                            *common,
                            "--approval",
                            str(approved),
                            "--output",
                            str(verified),
                        ]
                    ),
                    1,
                )
            self.assertIn("new approval", errors.getvalue())
            self.assertEqual(approved.read_bytes(), original)
            self.assertEqual(verified.read_bytes(), original)

    @override
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="python evidence café ")
        self.addCleanup(temporary.cleanup)
        self.now = datetime(2026, 1, 15, 12, tzinfo=UTC)
        self.clock = self.enterContext(patch("research_repo_tools.release_evidence.datetime", wraps=datetime))
        self.clock.now.return_value = self.now
        self.root = Path(temporary.name)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        self.files = python_distributions()
        self.write_distributions(self.files)
        self.hashes = {name: hashlib.sha256(payload).hexdigest() for name, payload in self.files.items()}

    def write_distributions(self, files):
        for name, payload in files.items():
            (self.dist / name).write_bytes(payload)

    def provider(self, policy=PYTHON):
        provider = Provider(policy)
        now = self.now
        provider.run["created_at"] = (now - timedelta(hours=2)).isoformat()
        provider.artifact.update(created_at=(now - timedelta(hours=1)).isoformat(), expires_at=(now + timedelta(days=7)).isoformat())
        manifest = create_evidence_manifest(policy, "1.2.3", COMMIT, 123, 2, provider.read, distributions=self.dist)
        provider.retain(manifest)
        provider.files.update(self.files)
        provider.repack()
        return provider

    def verify(self, provider, **kwargs):
        with patch("research_repo_tools.release_validation.subprocess.run", provider.execute):
            return verify_release_evidence(provider.policy, "1.2.3", COMMIT, provider.read, **kwargs)

    def test_pre_tag_python_backup_yields_exact_files_for_canonical_project_name(self):
        from research_repo_tools import config
        from research_repo_tools.release_backup import accept_native_evidence

        self.enterContext(patch("research_repo_tools.release_workflow._released_workflow_policy", return_value=None))
        checkout = self.root.resolve() / "checkout"
        tooling = checkout / "tooling"
        tooling.mkdir(parents=True)
        (checkout / "pyproject.toml").write_bytes(b'[project]\nname="example_app"\nversion="1.2.3"\n[tool.uv]\npackage=false\n')
        lock = checkout / "uv.lock"
        lock.write_bytes(b'[[package]]\nname="example-app"\nversion="1.2.3"\nsource={virtual="."}\n')
        (checkout / "Cargo.toml").write_bytes(b'[package]\nname="other"\nversion="9.8.7"\n')
        (checkout / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Ready.\n")
        assert PYTHON.distributions is not None
        policy = replace(PYTHON, signing_job=SOURCE.signing_job, distributions=replace(PYTHON.distributions, index_url="https://pypi.org"))
        provider = self.provider(policy)
        settings = config.parse(
            {
                "publishing": {
                    "registry": "pypi",
                    "package": "example-app",
                    "repository": "example/package",
                    "required-checks": [{"name": "native", "app-id": 7}],
                }
            },
            root=checkout,
        )
        with (
            patch("research_repo_tools.measurement.resolve_revision", return_value=COMMIT),
            patch("research_repo_tools.release_interfaces.require_release_checkout"),
            patch("research_repo_tools.release_validation.api", side_effect=lambda endpoint, **kwargs: provider.read(endpoint)),
            patch("research_repo_tools.release_validation.subprocess.run", provider.execute),
        ):
            for destination in (None, "https://test.pypi.org"):
                other = replace(policy, distributions=replace(PYTHON.distributions, index_url=destination))
                interface_policy(tooling, other).replace(tooling / "release-evidence.toml")
                with self.subTest(destination=destination), self.assertRaisesRegex(ValueError, "obtain signed distribution evidence.*https://pypi.org"):
                    accept_native_evidence(settings)
            self.assertFalse((checkout.parent / "release-handoffs").exists())
            interface_policy(tooling, policy).replace(tooling / "release-evidence.toml")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.run(cli.parser().parse_args(["release", "check", "v1.2.3"]), settings), 0)
            original_lock = lock.read_bytes()
            lock.write_bytes(original_lock.replace(b"1.2.3", b"0.1.0"))
            try:
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(ValueError, "metadata validation failed"):
                    cli.run(cli.parser().parse_args(["release", "check", "v1.2.3"]), settings)
            finally:
                lock.write_bytes(original_lock)
            directory, original = accept_native_evidence(settings)
            files = {}
            self.assertEqual(accept_native_evidence(settings, require_saved=True, collect_files=files), (directory, original))
            self.assertEqual(files, self.files)
            self.assertEqual((directory / "42.zip").read_bytes(), provider.payload)

    def test_explicit_python_identity_preserves_cargo_and_virtual_workspace_defaults(self):
        from research_repo_tools.release_metadata import package_version_reference

        (self.root / "pyproject.toml").write_bytes(b'[project]\nname="Example.App"\nversion="1.2.3"\n')
        info = read_package_info(self.root)
        self.assertEqual(package_version_reference(self.root, info), (self.root / "pyproject.toml", 3))
        with self.assertRaises(FileNotFoundError) as missing:
            package_version_reference(self.root, info, kind="cargo")
        self.assertEqual(Path(missing.exception.filename), self.root / "Cargo.toml")
        for cargo, expected in (
            (b'[workspace]\nmembers=[]\n[workspace.package]\nversion="9.8.7"\n', PackageInfo(None, "9.8.7")),
            (b'[package]\nname="rust-package"\nversion="9.8.7"\n', PackageInfo("rust-package", "9.8.7")),
        ):
            with self.subTest(cargo=cargo):
                (self.root / "Cargo.toml").write_bytes(cargo)
                self.assertEqual(read_package_info(self.root), expected)
                self.assertEqual(read_package_info(self.root, kind="cargo"), expected)
                self.assertEqual(read_package_info(self.root, kind="python"), PackageInfo("Example.App", "1.2.3"))
        (self.root / "pyproject.toml").write_bytes(b'[project]\nname="Example.App"\ndynamic=["version"]\n')
        with self.assertRaisesRegex(ValueError, "version"):
            read_package_info(self.root, kind="python")
        with self.assertRaisesRegex(ValueError, "kind"):
            read_package_info(self.root, kind="unknown")  # ty: ignore[invalid-argument-type]  Exercise untyped callers.

    def test_explicit_inherited_cargo_version_in_an_extracted_workspace(self):
        workspace = self.root.resolve()
        member = workspace / "crates" / "app"
        member.mkdir(parents=True)
        (member / "Cargo.toml").write_bytes(b'[package]\nname="app"\nversion.workspace=true\nworkspace="../.."\n')
        owner = workspace / "Cargo.toml"
        manifest = b'[workspace]\nmembers=["crates/app"]\n[workspace.package]\nversion="1.2.3"\n'
        owner.write_bytes(manifest)
        # An installation runner may place its temporary directory inside a Git checkout.
        outer_markers = {parent / ".git" for parent in workspace.parents}
        exists = Path.exists

        def exists_in_archive(path, *, follow_symlinks=True):
            return path not in outer_markers and exists(path, follow_symlinks=follow_symlinks)

        self.enterContext(patch.object(Path, "exists", exists_in_archive))
        self.assertEqual(read_package_info(member, kind="cargo"), PackageInfo("app", "1.2.3"))
        with self.assertRaisesRegex(ValueError, "repository-contained"):
            read_package_info(member, kind="cargo", checkout=member.parent)
        owner.write_bytes(manifest.replace(b'["crates/app"]', b"[]"))
        with self.assertRaisesRegex(ValueError, "does not include this member"):
            read_package_info(member, kind="cargo")
        owner.write_bytes(manifest)
        (member.parent / ".git").mkdir()
        with self.assertRaisesRegex(ValueError, "repository-contained"):
            read_package_info(member, kind="cargo")

    def test_explicit_metadata_requires_regular_manifests_before_open(self):
        package = self.root / "package"
        package.mkdir()
        for kind, name in (("cargo", "Cargo.toml"), ("python", "pyproject.toml")):
            manifest = package / name
            if hasattr(os, "mkfifo"):
                os.mkfifo(manifest)
                self.assertTrue(manifest.is_fifo())
            else:
                manifest.mkdir()
                self.assertTrue(manifest.is_dir())
            with (
                self.subTest(kind=kind),
                patch.object(Path, "open", side_effect=AssertionError("nonregular manifest reached the parser")),
                self.assertRaisesRegex(ValueError, "regular file"),
            ):
                read_package_info(package, kind=kind, checkout=self.root)

    def test_selected_package_manifest_stays_inside_the_supplied_checkout(self):
        fixture = self.root / "literal %SystemRoot%"
        checkout = fixture / "checkout"
        package = checkout / "package"
        outside = fixture / "outside"
        spelling = fixture / "checkout-alias"
        package.mkdir(parents=True)
        outside.mkdir()
        for source in (package, outside):
            (source / "Cargo.toml").write_bytes(b'[package]\nname="example"\nversion="1.2.3"\n')
            (source / "pyproject.toml").write_bytes(b'[project]\nname="example"\nversion="1.2.3"\n')
        for link, target in ((spelling, checkout), (checkout / "escaped", outside)):
            if os.name == "nt":
                # Only the fixture's fixed relative names pass through cmd.exe.
                subprocess.run(
                    ["cmd.exe", "/d", "/c", "mklink", "/J", link.name, os.path.relpath(target, link.parent)],
                    cwd=link.parent,
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
                self.assertTrue(link.is_junction())
            else:
                link.symlink_to(target, target_is_directory=True)
            self.assertTrue(link.samefile(target))
        with contextlib.chdir(fixture):
            for kind in ("cargo", "python"):
                with self.subTest(kind=kind):
                    self.assertEqual(
                        read_package_info(Path("checkout-alias/package"), kind=kind, checkout=Path("checkout-alias")), PackageInfo("example", "1.2.3")
                    )
                    with self.assertRaisesRegex(ValueError, "repository-contained"):
                        read_package_info(Path("checkout-alias/escaped"), kind=kind, checkout=Path("checkout-alias"))
        if os.name != "nt":
            # File links can also redirect a literal Cargo version before workspace lookup.
            (package / "Cargo.toml").unlink()
            (package / "Cargo.toml").symlink_to(outside / "Cargo.toml")
            self.assertTrue((package / "Cargo.toml").samefile(outside / "Cargo.toml"))
            with self.assertRaisesRegex(ValueError, "repository-contained"):
                read_package_info(package, checkout=checkout)

    def test_policy_rejects_implicit_identity_unsafe_inventory_and_destination(self):
        assert PYTHON.distributions is not None
        for changes in (
            {"package_kind": "auto"},
            {"distributions": None},
            {"guarantee": "cargo-archive"},
            {"distributions": replace(PYTHON.distributions, files=("../escape-{version}.whl", "example_app-{version}.tar.gz"))},
            {"distributions": replace(PYTHON.distributions, files=("example_app-{version}.tar.gz",))},
            {"distributions": replace(PYTHON.distributions, files=(*PYTHON.distributions.files, PYTHON.distributions.files[0]))},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(PYTHON, **changes)
        for changes in ({"index_url": "http://pypi.org"}, {"index_url": "https://user:secret@pypi.org"}, {"max_age_seconds": True}, {"max_age_seconds": 0}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(PYTHON.distributions, **changes)

    def test_complete_rerun_requires_new_evidence_and_new_approval(self):
        provider = self.provider()
        original = self.verify(provider)
        provider.run["run_attempt"] = 3
        provider.artifact["id"] = 43
        provider.artifact["name"] = "python-evidence-123-3"
        for job in provider.jobs:
            job["run_attempt"] = 3
            job["id"] += 100
        # Keeping the previous manifest cannot qualify a new complete attempt.
        with self.assertRaises(ValueError):
            self.verify(provider)
        manifest = create_evidence_manifest(PYTHON, "1.2.3", COMMIT, 123, 3, provider.read, distributions=self.dist)
        provider.retain(manifest)
        provider.files.update(self.files)
        provider.repack()
        with self.assertRaisesRegex(ValueError, "attempt changed"):
            self.verify(provider, expected=original)
        replacement = self.verify(provider)
        self.assertEqual(json.loads(replacement)["run"]["run_attempt"], 3)
        self.assertEqual(json.loads(replacement)["files"], self.hashes)
        self.assertEqual(self.verify(provider, expected=replacement), replacement)

    def test_multiple_wheels_above_the_old_artifact_limit_verify_and_publish(self):
        assert PYTHON.distributions is not None
        self.files = python_distributions(members=(("example_app/payload.bin", b"x" * (17 * 1024 * 1024)),))
        self.write_distributions(self.files)
        self.hashes = {name: hashlib.sha256(payload).hexdigest() for name, payload in self.files.items()}
        self.assertTrue(all(len(payload) < 32 * 1024 * 1024 for payload in self.files.values()))
        self.assertGreater(sum(map(len, self.files.values())), 32 * 1024 * 1024)
        policy = replace(PYTHON, distributions=replace(PYTHON.distributions, max_distribution_bytes=36 * 1024 * 1024))
        self.assertEqual(load_evidence_policy(interface_policy(self.root, policy)), policy)
        provider = self.provider(policy)
        self.assertGreater(provider.artifact["size_in_bytes"], 32 * 1024 * 1024)
        selected = self.verify(provider, distributions=self.dist)
        self.assertEqual(json.loads(selected)["files"], self.hashes)
        self.assertEqual(self.verify(provider, expected=selected, distributions=self.dist), selected)
        with self.registry_transport(self.registry()):
            self.assertEqual(verify_published_distributions(PYTHON.package, "1.2.3", self.hashes, index_url="https://test.pypi.org"), self.hashes)
        # The original default artifact contract used by Cargo remains 32 MiB.
        with self.assertRaisesRegex(ValueError, "artifact size exceeds"):
            release_validation.artifact_identity(provider.artifact, provider.run, provider.artifact["name"])
        with (
            patch("research_repo_tools.release_validation.subprocess.run", side_effect=AssertionError("oversized default artifact was downloaded")),
            self.assertRaisesRegex(ValueError, "artifact size exceeds"),
        ):
            release_validation.download_artifact(policy.validation.repository, provider.artifact, self.root / "oversized", tuple(provider.files))
        self.assertFalse((self.root / "oversized").exists())

    def test_total_distribution_budget_is_enforced_at_creation_and_after_approval(self):
        assert PYTHON.distributions is not None
        total = sum(map(len, self.files.values()))
        policy = replace(PYTHON, distributions=replace(PYTHON.distributions, max_distribution_bytes=total))
        provider = self.provider(policy)
        selected = self.verify(provider, distributions=self.dist)
        self.assertEqual(json.loads(selected)["policy"]["distributions"]["max_distribution_bytes"], total)
        for value in (True, 0, -1, 1.5, "1024", 2 * 1024 * 1024 * 1024 + 1):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "max_distribution_bytes"):
                replace(PYTHON.distributions, max_distribution_bytes=value)
        reduced = replace(PYTHON, distributions=replace(PYTHON.distributions, max_distribution_bytes=total - 1))
        with self.assertRaisesRegex(ValueError, "total byte bound"):
            create_evidence_manifest(reduced, "1.2.3", COMMIT, 123, 2, provider.read, distributions=self.dist)
        provider.policy = reduced
        with self.assertRaisesRegex(ValueError, "total byte bound"):
            self.verify(provider)
        provider.policy = replace(PYTHON, distributions=replace(PYTHON.distributions, max_distribution_bytes=total + 1))
        provider.commands.clear()
        with self.assertRaisesRegex(ValueError, "approved evidence policy"):
            self.verify(provider, expected=selected)
        self.assertEqual(provider.commands, [])
        self.assertEqual({name: (self.dist / name).read_bytes() for name in self.files}, self.files)

    def test_python_artifact_and_metadata_bounds_remain_independent_of_the_payload_budget(self):
        assert PYTHON.distributions is not None
        policy = replace(PYTHON, distributions=replace(PYTHON.distributions, max_distribution_bytes=sum(map(len, self.files.values()))))
        assert policy.distributions is not None
        provider = self.provider(policy)
        provider.artifact["size_in_bytes"] = policy.distributions.max_artifact_bytes + 1
        with self.assertRaisesRegex(ValueError, "artifact size exceeds"):
            self.verify(provider)
        self.assertEqual(provider.commands, [])
        for size, message in ((1024 * 1024 + 1, "evidence file exceeds"), (2 * 1024 * 1024 + 1, "artifact expanded size")):
            with self.subTest(size=size):
                provider = self.provider(policy)
                provider.files["validation.json"] = b" " * size
                provider.repack()
                with self.assertRaisesRegex(ValueError, message):
                    self.verify(provider)
        provider = self.provider(replace(policy, signing_job=SOURCE.signing_job))
        provider.files["validation.sigstore.json"] = b"x" * (1024 * 1024 + 1)
        provider.repack()
        with self.assertRaisesRegex(ValueError, "evidence file exceeds"):
            self.verify(provider)
        self.assertFalse(any("attestation" in command for command in provider.commands))

    def test_python_signed_source_remains_a_separate_guarantee(self):
        policy = replace(SOURCE, package="Example.App", package_kind="python")
        provider = Provider(policy)
        provider.retain(create_evidence_manifest(policy, "1.2.3", COMMIT, 123, 2, provider.read))
        selected = self.verify(provider)
        self.assertNotIn("files", json.loads(selected))
        with self.assertRaisesRegex(ValueError, "distribution inputs"):
            self.verify(provider, distributions=self.dist)

    def test_incomplete_native_gates_cannot_create_python_evidence(self):
        provider = Provider(PYTHON)
        provider.jobs[2]["conclusion"] = "failure"
        with self.assertRaisesRegex(ValueError, "windows: expected completed/success"):
            create_evidence_manifest(PYTHON, "1.2.3", COMMIT, 123, 2, provider.read, distributions=self.dist)

    def test_before_tagging_retained_bytes_and_approval_are_exact_with_optional_signatures(self):
        for signing in (None, SOURCE.signing_job):
            with self.subTest(signing=signing):
                provider = self.provider(replace(PYTHON, signing_job=signing))
                selected = self.verify(provider, distributions=self.dist)
                document = json.loads(selected)
                self.assertEqual(document["files"], self.hashes)
                self.assertEqual(document["run"]["head_sha"], COMMIT)
                self.assertEqual(document["policy"]["package_kind"], "python")
                self.assertEqual(document["policy"]["distributions"]["index_url"], "https://test.pypi.org")
                self.assertIn("expires_at", document["freshness"])
                self.assertEqual(self.verify(provider, expected=selected, distributions=self.dist), selected)
                self.assertEqual(any(args[1] == "attestation" for args in provider.commands), signing is not None)
                self.assertFalse(any("tags" in request or "releases" in request for request in provider.requests))
        self.write_distributions(python_distributions(extra="example_app/changed.py"))
        with self.assertRaisesRegex(ValueError, "publication distribution bytes"):
            self.verify(provider, expected=selected, distributions=self.dist)

    def test_bad_evidence_never_falls_back_or_downloads(self):
        for damage, diagnostic in (
            ("pending", "still pending"),
            ("failed", "missing or failed main-push validation"),
            ("cancelled", "missing or failed main-push validation"),
            ("stale", "stale, expired or has inconsistent timestamps"),
            ("expired", "stale, expired or has inconsistent timestamps"),
            ("ambiguous", "ambiguous evidence artifact"),
            ("wrong-source", "exact commit's trusted main-push"),
            ("artifact-source", "artifact is associated with another repository, ref, run or commit"),
            ("artifact-digest", "authoritative SHA-256 digest"),
            ("fork", "head repository differs"),
            ("dispatch", "trusted main-push"),
            ("pr", "trusted main-push"),
            ("wrong-ref", "trusted main-push"),
            ("partial-rerun", "missing or ambiguous package"),
            ("step", "windows did not validate required step Native checks"),
            ("job-attempt", "windows belongs to another run, attempt"),
            ("untrusted-runner", "windows did not run on the required hosted platform"),
            ("missing-timestamp", "requires provider creation and expiration timestamps"),
            ("future", "stale, expired or has inconsistent timestamps"),
        ):
            with self.subTest(damage=damage):
                provider = self.provider()
                if damage == "pending":
                    provider.run["status"] = "in_progress"
                elif damage in ("failed", "cancelled"):
                    provider.run["conclusion"] = "failure" if damage == "failed" else "cancelled"
                elif damage == "stale":
                    provider.run["created_at"] = (self.now - timedelta(days=2)).isoformat()
                elif damage == "expired":
                    provider.artifact["expires_at"] = self.now.isoformat()
                elif damage == "ambiguous":
                    provider.duplicates = True
                elif damage == "wrong-source":
                    provider.run["head_sha"] = "b" * 40
                elif damage == "artifact-source":
                    provider.artifact["workflow_run"]["head_sha"] = "b" * 40
                elif damage == "artifact-digest":
                    provider.artifact["digest"] = None
                elif damage == "fork":
                    provider.run["head_repository"]["id"] = 8
                elif damage in ("dispatch", "pr"):
                    provider.run["event"] = "workflow_dispatch" if damage == "dispatch" else "pull_request"
                elif damage == "wrong-ref":
                    provider.run["head_branch"] = "other"
                elif damage == "partial-rerun":
                    provider.jobs.pop()
                elif damage == "step":
                    provider.jobs[2]["steps"][0]["conclusion"] = "skipped"
                elif damage == "job-attempt":
                    provider.jobs[2]["run_attempt"] = 1
                elif damage == "untrusted-runner":
                    provider.jobs[2]["labels"].append("self-hosted")
                elif damage == "missing-timestamp":
                    del provider.artifact["created_at"]
                else:
                    provider.artifact["created_at"] = (self.now + timedelta(microseconds=1)).isoformat()
                with self.assertRaisesRegex(ValueError, diagnostic):
                    self.verify(provider)
                self.assertEqual(provider.commands, [])

    def test_freshness_accepts_exact_maximum_run_age_and_rechecks_saved_approval(self):
        """A run ages out one microsecond past its limit, even with an unchanged artifact."""
        from research_repo_tools.release_evidence import _verified_upload_deadline

        provider = self.provider()
        assert PYTHON.distributions is not None
        cutoff = self.now - timedelta(seconds=PYTHON.distributions.max_age_seconds)
        provider.run["created_at"] = cutoff.isoformat()
        provider.artifact["created_at"] = self.now.isoformat()
        selection = self.verify(provider)
        self.assertEqual(json.loads(selection)["freshness"]["run_created_at"], cutoff.isoformat())
        self.assertEqual(_verified_upload_deadline(json.loads(selection)), (self.now - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1))
        provider.commands.clear()
        self.clock.now.return_value = self.now + timedelta(microseconds=1)
        with self.assertRaisesRegex(ValueError, "stale, expired or has inconsistent timestamps"):
            self.verify(provider, expected=selection)
        self.assertEqual(provider.commands, [])

    def test_approval_rechecks_policy_attempt_jobs_artifact_retention_and_manifest(self):
        for damage in ("attempt", "jobs", "artifact", "policy", "retention", "manifest", "wheel", "zip", "missing", "extra"):
            with self.subTest(damage=damage):
                provider = self.provider()
                selected = self.verify(provider)
                if damage == "attempt":
                    provider.run["run_attempt"] = 3
                elif damage == "jobs":
                    provider.jobs[0]["id"] = 99
                elif damage == "artifact":
                    provider.artifact["id"] = 43
                elif damage == "policy":
                    assert PYTHON.distributions is not None
                    provider.policy = replace(PYTHON, distributions=replace(PYTHON.distributions, index_url="https://pypi.org"))
                elif damage == "retention":
                    provider.artifact["expires_at"] = (self.now + timedelta(days=6)).isoformat()
                elif damage == "zip":
                    provider.payload += b"changed"
                else:
                    if damage == "manifest":
                        document = json.loads(provider.files["validation.json"])
                        document["files"][next(iter(self.files))] = "0" * 64
                        provider.files["validation.json"] = encode(document)
                    elif damage == "wheel":
                        provider.files.update(python_distributions(extra="example_app/new.py"))
                    elif damage == "missing":
                        del provider.files[next(iter(self.files))]
                    else:
                        provider.files["extra.txt"] = b"extra"
                    provider.repack()
                with self.assertRaises(ValueError):
                    self.verify(provider, expected=selected)
                # Fresh selection still cannot accept inconsistent retained bytes.
                if damage in ("manifest", "wheel", "zip", "missing", "extra"):
                    with self.assertRaises(ValueError):
                        self.verify(provider)

    def test_consumer_distribution_inventory_metadata_and_unsafe_archives(self):
        names = tuple(self.files)
        self.assertEqual(verify_distributions(self.dist, "v1.2.3", package="example.app", filenames=names), self.hashes)
        with self.assertRaisesRegex(ValueError, "exactly"):
            verify_distributions(self.dist, "v1.2.3")
        for files in (
            python_distributions(package="wrong"),
            python_distributions(version="1.2.4"),
            python_distributions(extra="../escape"),
            python_distributions(extra="example_app/back\\slash"),
            python_distributions(extra="example_app/CON"),
            python_distributions(extra="EXAMPLE_APP/__INIT__.py"),
        ):
            self.write_distributions(files)
            with self.assertRaises(ValueError):
                verify_distributions(self.dist, "v1.2.3", package=PYTHON.package, filenames=names)
        self.write_distributions(self.files)
        (self.dist / names[0]).write_bytes(b"not a wheel")
        with self.assertRaisesRegex(ValueError, "not a readable"):
            verify_distributions(self.dist, "v1.2.3", package=PYTHON.package, filenames=names)

    def test_distribution_paths_match_portable_extraction_in_each_format(self):
        cases: list[tuple[tuple[str, bytes | None], ...]] = [
            ((f"example_app/{name}", b"reserved"),) for name in ("COM¹", "COM².txt", "LPT³", "delete\x7f", "back\\slash")
        ]
        for first, second in (
            (("example_app/café.py", b"one"), ("example_app/cafe\u0301.py", b"two")),
            (("example_app/A/x.py", b"one"), ("example_app/a/y.py", b"two")),
            (("example_app/café/x.py", b"one"), ("example_app/cafe\u0301/y.py", b"two")),
            (("example_app/data", b"file"), ("example_app/data/x.py", b"child")),
            (("example_app/data", b"file"), ("example_app/data", None)),
            (("example_app/A", None), ("example_app/a/x.py", b"child")),
        ):
            cases.extend(((first, second), (second, first)))
        for members in cases:
            for name, payload in python_distributions(members=members).items():
                with self.subTest(members=members, distribution=name):
                    # Corrupt one artifact at a time so every wheel and the sdist
                    # reach validation, rather than failing on the first wheel.
                    self.write_distributions({**self.files, name: payload})
                    with self.assertRaisesRegex(ValueError, "archive (?:path|file)"):
                        verify_distributions(self.dist, "v1.2.3", package=PYTHON.package, filenames=tuple(self.files))
                    destination = self.root / "unpacked"
                    with self.assertRaisesRegex(ValueError, "archive (?:path|file)"):
                        extract_archive(self.dist / name, destination)
                    self.assertFalse(destination.exists())
                    self.assertEqual((self.dist / name).read_bytes(), payload)

    def test_valid_distribution_directories_work_before_and_after_their_children(self):
        members = (("example_app/café", None), ("example_app/café/empty.txt", b""), ("example_app/café/code.py", "# café\r\n".encode("utf-8")))
        for entries in (members, tuple(reversed(members))):
            with self.subTest(entries=entries):
                files = python_distributions(members=entries)
                self.write_distributions(files)
                expected = {name: hashlib.sha256(payload).hexdigest() for name, payload in files.items()}
                self.assertEqual(verify_distributions(self.dist, "v1.2.3", package=PYTHON.package, filenames=tuple(files)), expected)
                for name in files:
                    with tempfile.TemporaryDirectory(dir=self.root) as temporary:
                        destination = Path(temporary) / "unpacked"
                        extract_archive(self.dist / name, destination)
                        prefix = destination if name.endswith(".whl") else destination / "example_app-1.2.3"
                        self.assertEqual((prefix / "example_app/café/code.py").read_bytes(), members[2][1])
                        self.assertEqual((prefix / "example_app/café/empty.txt").read_bytes(), b"")

    def test_install_free_verifier_uses_shared_portability_checks(self):
        invalid = self.root / "invalid"
        invalid.mkdir()
        for name, payload in python_distributions(members=(("example_app/COM¹", b"reserved"),)).items():
            (invalid / name).write_bytes(payload)
        code = (
            "import json, runpy, sys\nfrom pathlib import Path\n"
            "verify = runpy.run_path(sys.argv[1])['verify_distributions']\n"
            "def check(directory):\n"
            " return verify(Path(directory), 'v1.2.3', package='example-app', filenames=tuple(json.loads(sys.argv[4])))\n"
            "hashes = check(sys.argv[2])\n"
            "try:\n check(sys.argv[3])\n"
            "except ValueError as error:\n print(json.dumps({'hashes': hashes, 'error': str(error)}))\n"
            "else:\n raise AssertionError('accepted a Windows device path')\n"
        )
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                "-X",
                "utf8",
                "-c",
                code,
                release_validation.__file__,
                str(self.dist),
                str(invalid),
                json.dumps(tuple(self.files)),
            ],
            cwd=self.root,
            capture_output=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        document = json.loads(result.stdout)
        self.assertEqual(document["hashes"], self.hashes)
        self.assertIn("nonportable archive path", document["error"])

    def registry(self, artifact_host="files.example.org"):
        return {
            "info": {"name": "example-app", "version": "1.2.3"},
            "urls": [
                {
                    "filename": name,
                    "digests": {"sha256": self.hashes[name]},
                    "size": len(payload),
                    "yanked": False,
                    "packagetype": "bdist_wheel" if name.endswith(".whl") else "sdist",
                    "url": f"https://{artifact_host}/{name}",
                }
                for name, payload in self.files.items()
            ],
        }

    def registry_transport(self, document, downloads=None):
        class Response(io.BytesIO):
            def __init__(self, payload, url):
                super().__init__(payload)
                self.status = 200
                self.url = url

        def open_url(request, **kwargs):
            url = request.full_url if hasattr(request, "full_url") else request
            if url == "https://test.pypi.org/pypi/example-app/1.2.3/json":
                self.assertEqual(kwargs["timeout"], 15)
                self.assertEqual(request.get_header("Accept"), "application/json")
                payload = encode(document)
            else:
                self.assertTrue(url.startswith("https://files.example.org/"), url)
                self.assertEqual(kwargs["timeout"], 30)
                payload = (self.files if downloads is None else downloads)[url.rsplit("/", 1)[1]]
            return Response(payload, url)

        return patch("research_repo_tools._registry_requests._OPENER.open", open_url)

    def test_published_bytes_are_distinct_from_version_presence(self):
        for version in ("1.2.3", "1.2.3.0"):
            document = self.registry()
            document["info"]["version"] = version
            with self.subTest(version=version), self.registry_transport(document):
                self.assertTrue(lookup_version("pypi", PYTHON.package, "1.2.3", index_url="https://test.pypi.org").present)
                self.assertEqual(verify_published_distributions(PYTHON.package, "1.2.3", self.hashes, index_url="https://test.pypi.org"), self.hashes)
        for damage in ("missing", "duplicate", "extra", "yanked", "metadata", "digest", "bytes", "size", "http"):
            with self.subTest(damage=damage):
                document = self.registry()
                downloads = dict(self.files)
                if damage == "missing":
                    document["urls"].pop()
                elif damage == "duplicate":
                    document["urls"][1] = document["urls"][0]
                elif damage == "extra":
                    document["urls"].append(document["urls"][0])
                elif damage == "yanked":
                    document["urls"][0]["yanked"] = True
                elif damage == "metadata":
                    document["info"]["version"] = "1.2.4"
                elif damage == "digest":
                    document["urls"][0]["digests"]["sha256"] = "0" * 64
                elif damage == "size":
                    document["urls"][0]["size"] += 1
                elif damage == "http":
                    document["urls"][0]["url"] = "http://files.example.org/unsafe"
                else:
                    name = next(iter(downloads))
                    downloads[name] = b"x" * len(downloads[name])
                with self.registry_transport(document, downloads), self.assertRaises(ValueError):
                    verify_published_distributions(PYTHON.package, "1.2.3", self.hashes, index_url="https://test.pypi.org")

    def test_failed_registry_download_closes_its_error_response(self):
        body = io.BytesIO(b"registry temporarily unavailable")
        error = urllib.error.HTTPError("https://files.example.org/package.whl", 503, "unavailable", Message(), body)
        with (
            patch("research_repo_tools.registry._json", return_value=self.registry()),
            patch("research_repo_tools._registry_requests._OPENER.open", side_effect=error),
            self.assertRaisesRegex(ValueError, "download failed") as caught,
        ):
            verify_published_distributions(PYTHON.package, "1.2.3", self.hashes, index_url="https://test.pypi.org")
        self.assertTrue(body.closed)
        self.assertIs(caught.exception.__cause__, error)

    def test_public_pypi_host_alias_uses_deadline_for_metadata_and_artifacts(self):
        metadata_url = "https://pypi.org/pypi/example-app/1.2.3/json"
        payloads = {metadata_url: encode(self.registry("files.pythonhosted.org"))}
        payloads.update({f"https://files.pythonhosted.org/{name}": payload for name, payload in self.files.items()})

        def request(url, _timeout, _limit, *, remaining):
            self.assertGreater(remaining(), 0)
            return payloads[url]

        with patch("research_repo_tools._registry_requests._request", side_effect=request) as read:
            self.assertEqual(verify_published_distributions(PYTHON.package, "1.2.3", self.hashes, index_url="https://PYPI.ORG:443"), self.hashes)
        self.assertEqual([call.args[0] for call in read.call_args_list], list(payloads))

    def test_registry_redirects_never_request_the_target_or_read_its_body(self):
        class RedirectResponse(urllib.response.addinfourl):
            msg = "Redirect"

        for operation in ("pypi", "crates-io", "download"):
            for code in (301, 302, 303, 307, 308):
                for destination in ("http://127.0.0.1/private", "https://other.invalid/private", "/redirected", "https://[invalid"):
                    with self.subTest(operation=operation, code=code, destination=destination):
                        requests = []
                        body = io.BytesIO(b"redirect body must not be consumed")
                        headers = Message()
                        headers["Location"] = destination

                        def transport(handler, request):
                            requests.append(request.full_url)
                            self.assertEqual(len(requests), 1, "redirect destination was requested")
                            return RedirectResponse(body, headers, request.full_url, code)

                        with (
                            patch.object(urllib.request.HTTPSHandler, "https_open", transport),
                            patch.object(urllib.request.HTTPHandler, "http_open", transport),
                            patch.object(body, "read", wraps=body.read) as read,
                            patch.object(body, "read1", wraps=body.read1) as read_chunk,
                        ):
                            with self.assertRaisesRegex(ValueError, "download failed|registry lookup failed with HTTP"):
                                if operation == "download":
                                    with patch("research_repo_tools.registry._json", return_value=self.registry("files.pythonhosted.org")):
                                        verify_published_distributions(PYTHON.package, "1.2.3", self.hashes)
                                else:
                                    lookup_version(operation, "example-app", "1.2.3")
                            self.assertEqual(len(requests), 1)
                            read.assert_not_called()
                            read_chunk.assert_not_called()
                            self.assertTrue(body.closed)

    def test_installed_cli_create_verify_approval_and_published_in_mixed_workspace(self):
        checkout = self.root / "source café"
        checkout.mkdir()
        (checkout / "pyproject.toml").write_bytes(b'[project]\nname="example-app"\nversion="1.2.3"\n')
        (checkout / "Cargo.toml").write_bytes(b'[workspace]\nmembers=[]\n[workspace.package]\nversion="9.8.7"\n')
        interface_policy(self.root, PYTHON)
        self.assertEqual(load_evidence_policy(self.root / "evidence.toml"), PYTHON)
        provider = self.provider()
        common = ["evidence.toml", "--checkout", str(checkout), "--version", "1.2.3", "--commit", COMMIT, "--distributions", str(self.dist)]
        environment = {
            "GITHUB_REPOSITORY": "example/package",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_SHA": COMMIT,
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "2",
        }
        with (
            patch("research_repo_tools.release_interfaces.api", side_effect=lambda endpoint, **kwargs: provider.read(endpoint)),
            patch("research_repo_tools.release_interfaces.require_release_checkout") as observed,
            patch("research_repo_tools.release_validation.subprocess.run", provider.execute),
            patch.dict(os.environ, environment),
            contextlib.redirect_stdout(io.StringIO()),
        ):

            def invoke(operation, output, *extra):
                return cli.main(["--root", str(self.root), "release", "evidence", operation, *common, "--output", output, *extra])

            self.assertEqual(invoke("create", "manifest.json", "--run-id", "123", "--attempt", "2"), 0)
            self.assertEqual((self.root / "manifest.json").read_bytes(), provider.files["validation.json"])
            self.assertEqual(invoke("verify", "selection.json"), 0)
            self.assertEqual(invoke("verify", "approved.json", "--expected", "selection.json"), 0)
            self.assertEqual((self.root / "approved.json").read_bytes(), (self.root / "selection.json").read_bytes())
            with self.registry_transport(self.registry()):
                self.assertEqual(invoke("published", "published.json", "--expected", "approved.json"), 0)
            observed.assert_called_with(checkout.resolve(), COMMIT)
            provider.run["run_attempt"] = 3
            with contextlib.redirect_stderr(io.StringIO()) as diagnostics:
                self.assertEqual(invoke("verify", "rejected.json", "--expected", "selection.json"), 1)
            self.assertIn("attempt changed", diagnostics.getvalue())
            self.assertFalse((self.root / "rejected.json").exists())


class TestReleaseCheckoutConsumer(unittest.TestCase):
    @override
    def setUp(self):
        if os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1":
            self.skipTest("Git mutations disabled by local policy")
        temporary = tempfile.TemporaryDirectory(prefix="release checkout café ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.git("init", "--template=")
        self.path = self.root / "tracked café.txt"
        self.path.write_bytes(b"original\n")
        self.git("add", "--", self.path.name)
        self.git("commit", "-m", "fixture")
        self.commit = self.git("rev-parse", "HEAD").stdout.decode("ascii").strip()

    def git(self, *args, cwd=None):
        return run_git_bytes(
            [
                "--no-pager",
                "--no-optional-locks",
                "-c",
                "core.autocrlf=false",
                "-c",
                f"core.hooksPath={self.root / 'disabled-hooks'}",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Release fixture",
                "-c",
                "user.email=release@example.invalid",
                *args,
            ],
            cwd=self.root if cwd is None else cwd,
            timeout=30,
        )

    def observe(self, commit=None):
        before = (self.root / ".git/index").read_bytes()
        try:
            require_release_checkout(self.root, self.commit if commit is None else commit)
        finally:
            self.assertEqual((self.root / ".git/index").read_bytes(), before)

    def test_real_checkout_accepts_clean_and_rejects_dirty_and_changed_head(self):
        self.observe()
        self.path.write_bytes(b"changed content\n")
        with self.assertRaisesRegex(ValueError, "observed release checkout"):
            self.observe()
        self.path.write_bytes(b"original\n")
        untracked = self.root / "untracked.txt"
        untracked.write_bytes(b"new\n")
        with self.assertRaisesRegex(ValueError, "observed release checkout"):
            self.observe()
        untracked.unlink()
        self.git("commit", "--allow-empty", "-m", "next commit")
        with self.assertRaisesRegex(ValueError, "observed release checkout"):
            self.observe()
        self.observe(self.git("rev-parse", "HEAD").stdout.decode("ascii").strip())

    def test_checkout_and_submodule_cannot_supply_git_through_path(self):

        child = self.submodule()
        (self.root / "pyproject.toml").write_bytes(b'[project]\nname="research-repo-tools"\nversion="0.2.5"\n')
        name = "git.cmd" if os.name == "nt" else "git"
        for commands in (self.root, self.root / "bin", child, child / "bin"):
            commands.mkdir(exist_ok=True)
            executable = commands / name
            executable.write_bytes(
                b"@echo off\r\necho injected>git-hijacked\r\nexit /b 99\r\n" if os.name == "nt" else b"#!/bin/sh\n: > git-hijacked\nexit 99\n"
            )
            executable.chmod(0o700)
        self.git("add", "bin", name, cwd=child)
        self.git("commit", "-m", "untrusted submodule executable", cwd=child)
        child_commit = self.git("rev-parse", "HEAD", cwd=child).stdout.decode("ascii").strip()
        self.git("update-index", "--cacheinfo", f"160000,{child_commit},child module")
        self.git("add", "bin", name, "pyproject.toml")
        self.git("commit", "-m", "untrusted checkout executable")
        self.commit = self.git("rev-parse", "HEAD").stdout.decode("ascii").strip()
        standalone = runpy.run_path(release_validation.__file__)["_checkout_identity"]
        original_path = os.environ.get("PATH", os.defpath)
        prefixes = ["bin", "", str(self.root / "bin"), str(child / "bin")]
        for basename in (self.root.name.swapcase(), unicodedata.normalize("NFD", self.root.name)):
            alias = self.root.with_name(basename) / "bin"
            if str(alias) != str(self.root / "bin") and alias.is_dir():
                self.assertTrue(alias.samefile(self.root / "bin"))
                prefixes.append(str(alias))
        for prefix in prefixes:
            for directory in (self.root, child):
                (directory / "git-hijacked").unlink(missing_ok=True)
            self.assertEqual(self.git("status", "--porcelain", "--ignore-submodules=none").stdout, b"")
            with self.subTest(prefix=prefix), patch.dict(os.environ, {"PATH": prefix + os.pathsep + original_path}):
                self.observe()
                self.assertEqual(standalone(self.root), ("v0.2.5", self.commit))
                self.assertFalse((self.root / "git-hijacked").exists())
                self.assertFalse((child / "git-hijacked").exists())

    def test_git_environment_cannot_redirect_checkout_observation(self):

        project = b'[project]\nname="research-repo-tools"\nversion="0.2.5"\n'
        (self.root / "pyproject.toml").write_bytes(project)
        self.git("add", "pyproject.toml")
        self.git("commit", "-m", "Python package fixture")
        self.commit = self.git("rev-parse", "HEAD").stdout.decode("ascii").strip()
        standalone = runpy.run_path(release_validation.__file__)["_checkout_identity"]
        with tempfile.TemporaryDirectory(prefix="alternate checkout café ") as temporary:
            alternate = Path(temporary).resolve()
            self.git("init", "--template=", cwd=alternate)
            (alternate / "pyproject.toml").write_bytes(project)
            self.git("add", "pyproject.toml", cwd=alternate)
            self.git("commit", "-m", "alternate repository", cwd=alternate)
            alternate_commit = self.git("rev-parse", "HEAD", cwd=alternate).stdout.decode("ascii").strip()
            self.assertNotEqual(alternate_commit, self.commit)
            self.assertEqual(self.git("status", "--porcelain", cwd=alternate).stdout, b"")
            overrides = {"GIT_DIR": str(alternate / ".git"), "GIT_WORK_TREE": str(alternate), "GIT_INDEX_FILE": str(alternate / ".git/index")}
            with patch.dict(os.environ, overrides):
                # Prove the inherited environment would select the other repository.
                self.assertEqual(self.git("rev-parse", "HEAD").stdout.decode("ascii").strip(), alternate_commit)
                self.observe()
                self.assertEqual(standalone(self.root), ("v0.2.5", self.commit))
                self.path.write_bytes(b"dirty source\n")
                for commit in (self.commit, alternate_commit):
                    with self.subTest(commit=commit), self.assertRaisesRegex(ValueError, "observed release checkout"):
                        self.observe(commit)
                with self.assertRaisesRegex(ValueError, "requires a clean checkout"):
                    standalone(self.root)
                self.assertEqual(self.path.read_bytes(), b"dirty source\n")

    def hidden_change(self, flag, tag):
        self.git("update-index", flag, "--", self.path.name)
        self.assertTrue(self.git("ls-files", "-v", "-z").stdout.startswith(tag + b" "))
        self.path.write_bytes(b"hidden change\n")
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all").stdout, b"")
        with self.assertRaisesRegex(ValueError, "observed release checkout.*index"):
            self.observe()
        self.assertEqual(self.path.read_bytes(), b"hidden change\n")

    def test_assume_unchanged_cannot_hide_modified_source(self):
        self.hidden_change("--assume-unchanged", b"h")

    def test_skip_worktree_cannot_hide_modified_source(self):
        self.hidden_change("--skip-worktree", b"S")

    def submodule(self):
        child = self.root / "child module"
        child.mkdir()
        self.git("init", "--template=", cwd=child)
        (child / "source.txt").write_bytes(b"submodule source\n")
        self.git("add", "source.txt", cwd=child)
        self.git("commit", "-m", "child fixture", cwd=child)
        (self.root / ".gitmodules").write_bytes(b'[submodule "child"]\npath = child module\nurl = ../child\nignore = all\n')
        self.git("add", ".gitmodules", "child module")
        self.git("commit", "-m", "submodule fixture")
        self.commit = self.git("rev-parse", "HEAD").stdout.decode("ascii").strip()
        self.observe()
        return child

    def test_submodule_ignore_configuration_cannot_hide_modified_source(self):
        child = self.submodule()
        (child / "source.txt").write_bytes(b"modified submodule\n")
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all").stdout, b"")
        with self.assertRaisesRegex(ValueError, "observed release checkout"):
            self.observe()
        self.assertEqual((child / "source.txt").read_bytes(), b"modified submodule\n")

    def test_inactive_submodule_index_flags_cannot_hide_modified_source(self):
        child = self.submodule()
        self.git("config", "submodule.child.active", "false")
        self.git("update-index", "--assume-unchanged", "source.txt", cwd=child)
        (child / "source.txt").write_bytes(b"hidden submodule\n")
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none").stdout, b"")
        before = (child / ".git/index").read_bytes()
        with self.assertRaisesRegex(ValueError, "observed release checkout.*index"):
            self.observe()
        self.assertEqual((child / ".git/index").read_bytes(), before)
        self.assertEqual((child / "source.txt").read_bytes(), b"hidden submodule\n")


class TestAuthenticatedDraftWorkflow(unittest.TestCase):
    @override
    def setUp(self):
        self.draft = AuthenticatedDraft(self.enterContext(contextlib.ExitStack()))

    def test_authenticated_creation_and_restored_original_journal_reuse_original_id(self):
        pending = []
        self.draft.provider.on_create = lambda: pending.append({path.name: path.read_bytes() for path in self.draft.state.iterdir()})
        target = self.draft.prepare()
        self.assertEqual(set(pending[0]), {"producer.json", "handoff.json", "draft-receipt.json"})
        self.assertEqual(pending[0]["handoff.json"], self.draft.payload)
        self.assertEqual(json.loads(pending[0]["draft-receipt.json"])["state"], "pending")
        self.assertEqual(target.release_id, 91)
        self.assertEqual(self.draft.provider.posts[0]["name"], "v1.2.3")
        self.assertEqual(self.draft.provider.posts[0]["body"], json.loads(self.draft.payload)["notes"])
        before = {p.name: p.read_bytes() for p in self.draft.state.iterdir()}
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "999"}):
            self.assertEqual(self.draft.prepare(executing_run_id=999), target)
        self.assertEqual({p.name: p.read_bytes() for p in self.draft.state.iterdir()}, before)
        self.assertEqual(len(self.draft.provider.posts), 1)
        self.draft.provider.release = None
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "999"}), self.assertRaises(ValueError):
            self.draft.prepare(executing_run_id=999)
        self.assertEqual(len(self.draft.provider.posts), 1)

    def configure_stage_controller(self, *, registry="pypi"):
        draft = self.draft
        root = draft.root
        (root / "verified-handoff.json").write_bytes(draft.payload)
        accepted = deterministic_json(json.loads(draft.payload)["selection"])
        (root / "accepted.json").write_bytes(accepted)
        with (draft.checkout / "pyproject.toml").open("ab") as project:
            project.write(
                f'\n[tool.research-repo-tools.publishing]\nregistry="{registry}"\npackage="sample"\nrepository="example/package"\nrequired-checks=[{{name="native", app-id=15368}}]\n'.encode()
            )
        tooling = draft.checkout / "tooling"
        tooling.mkdir()
        (tooling / "release-evidence.toml").write_bytes(draft.configuration.read_bytes())
        (tooling / "draft-receipt.toml").write_bytes(b"""schema=1
repository="example/package"
workflow=".github/workflows/prepare.yml"
workflow-name="Prepare draft"
[[jobs]]
name="verify"
steps=["Verify source"]
[[jobs]]
name="prepare"
steps=["Prepare draft","Retain journal"]
""")
        return accepted

    def stage_in_new_controller(self, *, run="101", release_id="91", evidence_mode="supplied", error=None):
        root = self.draft.root
        if not (root / "release.json").exists():
            (root / "release.json").write_bytes(deterministic_json(self.draft.provider.release))
        driver = (
            "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
            "from tests.fixtures.release_evidence import stage_failed_writer; "
            "sys.exit(stage_failed_writer(Path(sys.argv[2]),*sys.argv[3:]))"
        )

        result = run_subprocess(
            [
                sys.executable,
                "-I",
                "-X",
                "utf8",
                "-c",
                driver,
                str(Path(release_evidence.__file__).resolve().parents[2]),
                str(root),
                run,
                release_id,
                evidence_mode,
            ],
            capture_output=True,
            timeout=60,
        )
        diagnostic = result.stderr.decode("utf-8")
        self.assertEqual(result.returncode, int(error is not None), diagnostic)
        if error:
            self.assertIn(error, diagnostic)

    def test_stage_after_lost_creation_response_in_a_new_controller(self):
        draft = self.draft
        root = draft.root
        draft.provider.response = OSError("lost creation response")
        with self.assertRaises(DraftPreparationUnknownError):
            draft.prepare()
        self.assertEqual(len(draft.provider.posts), 1)
        self.assertEqual(json.loads((draft.state / "draft-receipt.json").read_bytes())["state"], "pending")
        accepted = self.configure_stage_controller()
        stage = self.stage_in_new_controller
        (root / "accepted.json").write_bytes(b"{}")
        stage(error="different native evidence selection")
        (root / "accepted.json").write_bytes(accepted)
        stage(run="102", error="unique original")
        (draft.state / "producer.json").rename(root / "held-producer.json")
        stage(error="artifact must contain exactly")
        (root / "held-producer.json").rename(draft.state / "producer.json")
        self.assertFalse((root / "staging/draft").exists())
        stage()
        transfer = (root / "staging/transfer.json").read_bytes()
        self.assertEqual(json.loads(transfer)["assets"]["validation.json"]["id"], 411)
        stage()
        self.assertEqual((root / "staging/transfer.json").read_bytes(), transfer)
        self.assertEqual(len(json.loads((root / "release.json").read_bytes())["assets"]), 1)
        local_receipt = root / "staging/draft/draft-receipt.json"
        valid = local_receipt.read_bytes()
        local_receipt.write_bytes(b"{}")
        stage(error="existing draft receipt conflicts")
        local_receipt.write_bytes(valid)
        with (root / "release.json").open("rb") as stream:
            replaced = json.load(stream)
        (root / "release.json").write_bytes(deterministic_json({**replaced, "tag_name": "v9.0.0"}))
        stage(error="invalid tag or identity")
        replaced.update(id=92, url="https://api.github.com/repos/example/package/releases/92", assets=[])
        (root / "release.json").write_bytes(deterministic_json(replaced))
        stage(error="404")
        self.assertEqual((root / "staging/transfer.json").read_bytes(), transfer)
        self.assertEqual(json.loads((root / "release.json").read_bytes()), replaced)

    def test_stage_replays_original_signed_cargo_handoff_after_lost_response(self):
        from research_repo_tools import config
        from research_repo_tools.draft_workflow import plan_release_draft
        from research_repo_tools.release_backup import accept_native_evidence

        draft = self.draft
        archive = draft.root / "sample-1.2.3.crate"
        archive.write_bytes(crate())
        draft.provider.retain_cargo(archive)
        (draft.checkout / "Cargo.toml").write_bytes(b'[package]\nname="sample"\nversion="1.2.3"\n')
        draft.configuration = interface_policy(draft.checkout, draft.provider.policy)
        self.configure_stage_controller(registry="crates-io")
        draft.settings = config.load(draft.checkout / "pyproject.toml", root=draft.checkout)
        with (
            patch("research_repo_tools.measurement.resolve_revision", return_value=COMMIT),
            patch("research_repo_tools.release_workflow._released_workflow_policy", return_value=None),
        ):
            evidence, selection = accept_native_evidence(draft.settings)
        draft.payload = plan_release_draft(draft.settings, draft.configuration, draft.source, event="push")
        self.assertEqual(deterministic_json(json.loads(draft.payload)["selection"]), selection)
        draft.provider.handoff(draft.payload)
        draft.selected = replace(draft.selected, sha256=draft.provider.handoff_artifact["digest"][7:])
        (draft.root / "verified-handoff.json").write_bytes(draft.payload)
        draft.provider.response = OSError("lost creation response")
        with self.assertRaises(DraftPreparationUnknownError):
            draft.prepare()

        saved = evidence / "42.zip"
        original = saved.read_bytes()
        saved.write_bytes(b"changed signed artifact")
        self.stage_in_new_controller(evidence_mode="accepted", error="size or SHA-256")
        transfer = evidence.parent / "transfer.json"
        self.assertFalse(transfer.exists())
        self.assertEqual(json.loads((draft.root / "release.json").read_bytes())["assets"], [])
        saved.write_bytes(original)
        self.stage_in_new_controller(evidence_mode="accepted")
        staged = transfer.read_bytes()
        asset = json.loads(staged)["assets"][archive.name]
        self.assertEqual((asset["id"], asset["sha256"]), (411, hashlib.sha256(archive.read_bytes()).hexdigest()))
        self.stage_in_new_controller(evidence_mode="accepted")
        self.assertEqual(transfer.read_bytes(), staged)
        self.assertEqual(len(json.loads((draft.root / "release.json").read_bytes())["assets"]), 1)

    def test_stage_after_writer_retained_a_captured_target(self):
        draft = self.draft
        target = draft.prepare()
        self.configure_stage_controller()
        retained_target = draft.state / "target.json"
        captured = retained_target.read_bytes()
        self.assertEqual(parse_release_target(captured), target)
        retained_target.write_bytes(serialize_release_target(replace(target, release_id=target.release_id + 1)))
        self.stage_in_new_controller(error="retained target differs")
        self.assertFalse((draft.root / "staging/draft").exists())
        retained_target.write_bytes(captured)
        self.stage_in_new_controller()
        self.assertEqual((draft.root / "staging/draft/target.json").read_bytes(), captured)

    def test_existing_matching_draft_retains_assets_and_captured_state_without_post(self):
        self.draft.provider.release = self.draft.provider.draft(assets=[{"id": 17, "name": "transfer.json", "size": 5, "state": "uploaded", "digest": None}])
        self.draft.provider.release.update(name="v1.2.3", body=json.loads(self.draft.payload)["notes"])
        original = copy.deepcopy(self.draft.provider.release)
        target = self.draft.prepare()
        self.assertEqual(target.release_id, 91)
        self.assertEqual(self.draft.provider.release, original)
        self.assertEqual(self.draft.provider.posts, [])
        self.assertEqual(json.loads((self.draft.state / "draft-receipt.json").read_bytes())["state"], "captured")
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "999"}):
            self.assertEqual(self.draft.prepare(executing_run_id=999), target)
        self.assertEqual(self.draft.provider.posts, [])

    def test_tag_writer_waits_for_captured_id_in_the_listing_with_one_post(self):
        def temporarily_hidden():
            self.draft.provider.listing = [[]]

        def visible(_seconds):
            receipt = json.loads((self.draft.state / "draft-receipt.json").read_bytes())
            self.assertEqual((receipt["state"], receipt["release_id"]), ("captured", 91))
            self.draft.provider.listing = None

        self.draft.provider.on_create = temporarily_hidden
        with patch("research_repo_tools.release_drafts.time.sleep", side_effect=visible) as wait:
            self.assertEqual(self.draft.prepare().release_id, 91)
        wait.assert_called_once_with(1)
        self.assertEqual(len(self.draft.provider.posts), 1)
        self.assertIn(["api", "repos/example/package/releases/91"], self.draft.provider.calls)
        self.assertEqual((self.draft.state / "handoff.json").read_bytes(), self.draft.payload)
        self.assertEqual(parse_release_target((self.draft.state / "target.json").read_bytes()).release_id, 91)

    def test_tag_writer_fails_closed_when_captured_draft_cannot_be_confirmed(self):
        self.draft.provider.on_create = lambda: setattr(self.draft.provider, "listing", [[]])
        with patch("research_repo_tools.release_drafts.time.sleep") as wait:
            with self.assertRaises(DraftPreparationUnknownError) as failed:
                self.draft.prepare()
            self.assertIn("draft disappeared", str(failed.exception.__cause__))
            self.assertEqual([call.args for call in wait.call_args_list], [(1,), (2,)])
            receipt_path = self.draft.state / "draft-receipt.json"
            before = receipt_path.read_bytes()
            self.assertEqual(json.loads(before)["release_id"], 91)
            for listing in ([[]], [[self.draft.provider.draft(id=92)]], [[self.draft.provider.draft(), self.draft.provider.draft(id=92)]], b"{"):
                with self.subTest(listing=listing):
                    self.draft.provider.listing = listing
                    with self.assertRaises(ValueError):
                        self.draft.prepare()
                    self.assertEqual(receipt_path.read_bytes(), before)
                    self.assertFalse((self.draft.state / "target.json").exists())
                    self.assertEqual(len(self.draft.provider.posts), 1)

    def test_missing_journal_new_run_and_ambiguous_creation_never_create_replacement(self):
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "999"}), self.assertRaisesRegex(ValueError, "original handoff and journal"):
            self.draft.prepare(executing_run_id=999)
        self.assertFalse(self.draft.state.exists())

        def timeout():
            raise TimeoutError("POST outcome unknown")

        self.draft.provider.on_create = timeout
        with self.assertRaises(DraftPreparationUnknownError):
            self.draft.prepare()
        self.assertEqual(json.loads((self.draft.state / "draft-receipt.json").read_bytes())["state"], "pending")
        self.draft.provider.on_create = lambda: None
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "999"}), self.assertRaises(DraftPreparationUnknownError):
            self.draft.prepare(executing_run_id=999)
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "999"}):
            self.assertEqual(self.draft.prepare(executing_run_id=999, recover_release_id=91).release_id, 91)
        (self.draft.state / "draft-receipt.json").unlink()
        with self.assertRaisesRegex(ValueError, "journal is missing"):
            self.draft.prepare()
        self.assertEqual(len(self.draft.provider.posts), 1)

    def test_execution_arguments_cannot_impersonate_original_run_without_journal(self):
        with patch.dict(os.environ, {"GITHUB_RUN_ID": "999"}), self.assertRaisesRegex(ValueError, "executing run.*differs"):
            self.draft.prepare()
        self.assertEqual(self.draft.provider.posts, [])
        self.assertFalse(self.draft.state.exists())

    def test_execution_environment_and_live_identity_must_agree_before_effects(self):
        self.draft.prepare()
        before = {path.name: path.read_bytes() for path in self.draft.state.iterdir()}
        for environment, changes in (
            ({"GITHUB_RUN_ID": ""}, {}),
            ({"GITHUB_RUN_ID": "invalid"}, {}),
            ({"GITHUB_RUN_ATTEMPT": ""}, {}),
            ({"GITHUB_RUN_ATTEMPT": "2"}, {}),
            ({"GITHUB_REPOSITORY": "other/package"}, {}),
            ({}, {"id": 998}),
            ({}, {"run_attempt": 2}),
            ({}, {"run_attempt": True}),
            ({}, {"repository": {"full_name": "other/package", "id": 8}}),
        ):
            with self.subTest(environment=environment, changes=changes):
                original = copy.deepcopy(self.draft.provider.recovery_run)
                self.draft.provider.recovery_run.update(changes)
                try:
                    with patch.dict(os.environ, {"GITHUB_RUN_ID": "999", **environment}), self.assertRaises(ValueError):
                        self.draft.prepare(executing_run_id=999)
                    self.assertEqual(len(self.draft.provider.posts), 1)
                    self.assertEqual({path.name: path.read_bytes() for path in self.draft.state.iterdir()}, before)
                finally:
                    self.draft.provider.recovery_run = original

    def test_handoff_drift_and_failed_checks_reject_before_mutation(self):
        def change():
            self.draft.provider.tag_run["run_attempt"] = 2

        self.draft.provider.after_handoff = change
        with self.assertRaises(ValueError):
            self.draft.prepare()
        self.assertEqual(self.draft.provider.posts, [])
        self.assertFalse(self.draft.state.exists())
        self.draft.provider.after_handoff = lambda: None
        self.draft.provider.tag_run["run_attempt"] = 1
        self.draft.provider.after_handoff = lambda: self.draft.provider.history.append({**self.draft.provider.tag_run, "id": 100})
        with self.assertRaises(ValueError):
            self.draft.prepare()
        self.assertEqual(self.draft.provider.posts, [])
        self.assertFalse(self.draft.state.exists())
        self.draft.provider.history = [self.draft.provider.tag_run]
        self.draft.provider.after_handoff = lambda: None
        self.draft.provider.check_conclusion = "failure"
        with self.assertRaisesRegex(ValueError, "Unmet release checks"):
            self.draft.prepare()
        self.assertEqual(self.draft.provider.posts, [])
        self.assertFalse(self.draft.state.exists())
        self.draft.provider.check_conclusion = "success"
        self.assertEqual(self.draft.prepare().release_id, 91)
        self.assertEqual(len(self.draft.provider.posts), 1)

    def test_final_target_retention_rejects_release_drift_and_preserves_captured_journal(self):
        from research_repo_tools.files import replace_many

        def drift(updates, *, verify):
            assert self.draft.provider.release is not None
            self.draft.provider.release["body"] = "changed after preparation"
            return replace_many(updates, verify=verify)

        with patch("research_repo_tools.draft_workflow.replace_many", side_effect=drift), self.assertRaisesRegex(ValueError, "body"):
            self.draft.prepare()
        self.assertEqual(len(self.draft.provider.posts), 1)
        self.assertEqual(json.loads((self.draft.state / "draft-receipt.json").read_bytes())["release_id"], 91)
        self.assertFalse((self.draft.state / "target.json").exists())

    def test_planner_rejects_notes_exceeding_the_writer_contract(self):
        from research_repo_tools.draft_workflow import plan_release_draft

        (self.draft.checkout / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- " + b"x" * (1024 * 1024) + b"\n")
        with self.assertRaisesRegex(ValueError, "notes.*1 MiB"):
            plan_release_draft(self.draft.settings, self.draft.configuration, self.draft.source, event="push")
        self.assertEqual(self.draft.provider.posts, [])
        self.assertFalse(self.draft.state.exists())

    def test_replanning_preserves_original_selection_and_rejects_changed_notes(self):
        from research_repo_tools.draft_workflow import plan_release_draft

        self.assertEqual(
            plan_release_draft(self.draft.settings, self.draft.configuration, self.draft.source, event="push", expected=self.draft.payload), self.draft.payload
        )
        (self.draft.checkout / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Changed notes.\n")
        with self.assertRaisesRegex(ValueError, "handoff changed"):
            plan_release_draft(self.draft.settings, self.draft.configuration, self.draft.source, event="push", expected=self.draft.payload)
        self.assertEqual(self.draft.provider.posts, [])

    def test_cli_plan_rejects_checkout_alias_before_preparing_a_handoff(self):
        project = self.draft.checkout / "pyproject.toml"
        project.write_bytes(
            project.read_bytes() + b'\n[tool.research-repo-tools.publishing]\nregistry="pypi"\npackage="sample"\nrepository="example/package"\n'
            b'required-checks=[{name="native", app-id=15368}]\n'
        )
        alias = self.draft.root / "OBSERVED"
        before = {path.name: path.read_bytes() for path in self.draft.checkout.iterdir()}
        output = alias / "handoff.json"
        errors = io.StringIO()
        with (
            directory_alias(self.draft.checkout, alias),
            patch("research_repo_tools.draft_workflow.plan_release_draft", side_effect=AssertionError("planning must not begin")),
            contextlib.redirect_stderr(errors),
        ):
            self.assertEqual(
                cli.main(
                    [
                        "--root",
                        str(self.draft.checkout),
                        "release",
                        "assets",
                        "plan",
                        str(self.draft.configuration.relative_to(self.draft.checkout)),
                        "--repository",
                        "example/package",
                        "--tag",
                        "v1.2.3",
                        "--commit",
                        COMMIT,
                        "--event",
                        "push",
                        "--output",
                        str(output),
                    ]
                ),
                1,
            )
        self.assertIn("outside the observed checkout", errors.getvalue())
        self.assertFalse(output.exists())
        self.assertEqual({path.name: path.read_bytes() for path in self.draft.checkout.iterdir()}, before)

    def test_installed_cli_plans_and_authenticates_original_handoff(self):

        project = self.draft.checkout / "pyproject.toml"
        project.write_bytes(
            project.read_bytes() + b'\n[tool.research-repo-tools.publishing]\nregistry="pypi"\npackage="sample"\nrepository="example/package"\n'
            b'required-checks=[{name="native", app-id=15368}]\n'
        )
        handoff, command_file = self.draft.root / "handoff.json", self.draft.root / "github-output"
        command_file.write_bytes(b"")
        configuration = self.draft.writer / "handoff-policy.toml"
        configuration.write_bytes(
            b'schema=1\nrepository="example/package"\nworkflow=".github/workflows/prepare.yml"\nworkflow-name="Prepare draft"\n'
            b'artifact-prefix="draft-handoff"\n[[jobs]]\nname="verify"\nsteps=["Verify source"]\n'
        )
        self.draft.state = self.draft.root / "state \u03c0"
        captured = io.BytesIO()
        terminal = io.TextIOWrapper(captured, encoding="ascii", newline="\n", write_through=True)
        self.addCleanup(terminal.close)
        with contextlib.redirect_stdout(terminal), contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(
                cli.main(
                    [
                        "--root",
                        str(self.draft.checkout),
                        "release",
                        "assets",
                        "plan",
                        str(self.draft.configuration.relative_to(self.draft.checkout)),
                        "--repository",
                        "example/package",
                        "--tag",
                        "v1.2.3",
                        "--commit",
                        COMMIT,
                        "--event",
                        "push",
                        "--output",
                        str(handoff),
                        "--github-output",
                        str(command_file),
                    ]
                ),
                0,
                errors.getvalue(),
            )
            self.assertEqual(handoff.read_bytes(), self.draft.payload)
            self.assertEqual(command_file.read_bytes(), f"commit={COMMIT}\n".encode())
            self.assertEqual(
                cli.main(
                    [
                        "--root",
                        str(self.draft.writer),
                        "release",
                        "assets",
                        "prepare-authenticated",
                        configuration.name,
                        "--repository",
                        "example/package",
                        "--tag",
                        "v1.2.3",
                        "--commit",
                        COMMIT,
                        "--run-id",
                        "101",
                        "--attempt",
                        "1",
                        "--artifact-id",
                        "301",
                        "--artifact-sha256",
                        self.draft.selected.sha256,
                        "--executing-run-id",
                        "101",
                        "--executing-attempt",
                        "1",
                        "--output",
                        str(self.draft.state),
                        "--approve",
                    ]
                ),
                0,
                errors.getvalue(),
            )
        self.assertEqual(parse_release_target((self.draft.state / "target.json").read_bytes()).release_id, 91)
        self.assertEqual(len(self.draft.provider.posts), 1)
        self.assertEqual(self.draft.provider.posts[0]["body"], json.loads(self.draft.payload)["notes"])
        self.assertIn(b"state \\u03c0", captured.getvalue())

    def test_changed_or_expired_producer_and_artifact_reject_without_effect(self):
        for field, changes in (
            ("handoff_artifact", {"id": 999}),
            ("handoff_artifact", {"expired": True}),
            ("handoff_artifact", {"digest": "sha256:" + "f" * 64}),
            ("handoff_artifact", {"workflow_run": {"id": 102, "head_sha": COMMIT}}),
            ("tag_run", {"head_sha": "f" * 40}),
            ("tag_run", {"workflow_id": 8}),
            ("tag_run", {"head_repository": {"full_name": "fork/package", "id": 8}}),
            ("tag_workflow", {"state": "disabled_manually"}),
        ):
            with self.subTest(field=field, changes=changes), patch.dict(getattr(self.draft.provider, field), changes):
                with self.assertRaises(ValueError):
                    self.draft.prepare()
                self.assertEqual(self.draft.provider.posts, [])
                self.assertFalse(self.draft.state.exists())

    def test_authenticated_payload_rejects_wrong_source_and_unknown_fields(self):
        from research_repo_tools.draft_workflow import DraftHandoffArtifact

        for changes in ({"source": {"ref": "refs/tags/v1.2.4", "commit": COMMIT}}, {"event": "workflow_dispatch"}, {"extra": "untrusted"}):
            with self.subTest(changes=changes):
                record = json.loads(self.draft.payload)
                record.update(changes)
                self.draft.provider.handoff(deterministic_json(record))
                self.draft.selected = DraftHandoffArtifact(101, 1, 301, self.draft.provider.handoff_artifact["digest"][7:])
                with self.assertRaises(ValueError):
                    self.draft.prepare()
                self.assertEqual(self.draft.provider.posts, [])
                self.assertFalse(self.draft.state.exists())


class TestDraftPreparation(unittest.TestCase):
    @override
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="draft café ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.receipt = self.root / "receipt.json"
        self.provider = DraftProvider()
        self.enterContext(patch("research_repo_tools.release_validation.subprocess.run", self.provider.execute))
        self.enterContext(patch("research_repo_tools.release_drafts.api", side_effect=lambda endpoint, **kw: self.provider.read(endpoint)))
        self.enterContext(patch("research_repo_tools.release_assets.run_command_bytes", self.provider.gh))
        self.selection = verify_release_evidence(SOURCE, "1.2.3", COMMIT, self.provider.read)
        self.notes = self.provider.draft()["body"].encode("utf-8")

    def prepare(self, **changes):
        options: dict[str, Any] = dict(policy=SOURCE, expected=self.selection, title="Release 1.2.3", notes=self.notes, receipt=self.receipt, approve=True)
        options.update(changes)
        return prepare_release_draft(self.root, "example/package", "v1.2.3", COMMIT, **options)

    def test_create_retains_pending_intent_before_post_and_captured_id_after(self):
        pending = []
        self.provider.on_create = lambda: pending.append(json.loads(self.receipt.read_bytes()))
        target = self.prepare()
        self.assertEqual(
            (target.repository, target.tag, target.commit, target.release_id, target.expected_title), ("example/package", "v1.2.3", COMMIT, 91, "Release 1.2.3")
        )
        self.assertEqual((pending[0]["state"], pending[0]["release_id"]), ("pending", None))
        retained = json.loads(self.receipt.read_bytes())
        self.assertEqual((retained["state"], retained["release_id"]), ("captured", 91))
        self.assertEqual(retained["selection_sha256"], hashlib.sha256(self.selection).hexdigest())
        self.assertEqual(retained["notes_sha256"], hashlib.sha256(self.notes).hexdigest())
        self.assertEqual(
            self.provider.posts,
            [
                {
                    "tag_name": "v1.2.3",
                    "target_commitish": COMMIT,
                    "name": "Release 1.2.3",
                    "body": self.notes.decode("utf-8"),
                    "draft": True,
                    "prerelease": False,
                }
            ],
        )
        before = self.receipt.read_bytes()
        self.assertEqual(self.prepare(), target)
        self.assertEqual(self.receipt.read_bytes(), before)
        self.assertEqual(len(self.provider.posts), 1)

    def test_matching_draft_is_unchanged_including_existing_assets(self):
        self.provider.release = self.provider.draft(assets=[{"id": 17, "name": "transfer.json", "size": 5, "state": "uploaded", "digest": None}])
        original = copy.deepcopy(self.provider.release)
        self.assertEqual(self.prepare().release_id, 91)
        self.assertEqual(self.provider.release, original)
        self.assertEqual(self.provider.posts, [])

    def test_provider_failure_malformed_or_incomplete_pagination_never_means_absence(self):
        for listing in (
            [],
            {},
            [None],
            [[False]],
            [[{}]],
            [[{"id": True, "tag_name": "other"}]],
            b"[[]",
            b'[[{"id":1,"id":2}]]',
            subprocess.CalledProcessError(1, ["gh"], stderr=b"authentication/network/pagination failure"),
        ):
            with self.subTest(listing=listing):
                self.provider.listing = listing
                with self.assertRaises((ValueError, subprocess.SubprocessError)):
                    self.prepare()
                self.assertEqual(self.provider.posts, [])
                self.assertFalse(self.receipt.exists())

    def test_complete_lookup_can_prove_absence_among_other_tags(self):
        # Model separate successful provider pages, then the created release.
        self.provider.listing = [[self.provider.draft(id=90, tag_name="v0.1.0")], []]
        self.provider.on_create = lambda: setattr(self.provider, "listing", None)
        self.assertEqual(self.prepare().release_id, 91)

    def test_duplicate_and_drifted_existing_releases_reject_without_mutation(self):
        for field, value in (
            ("name", "changed"),
            ("body", "changed\n"),
            ("body", None),
            ("draft", False),
            ("prerelease", True),
            ("immutable", True),
            ("immutable", 0),
            ("url", "https://api.github.com/repos/other/repo/releases/91"),
        ):
            with self.subTest(field=field, value=value):
                self.provider.release = self.provider.draft(**{field: value})
                with self.assertRaises(ValueError):
                    self.prepare()
                self.assertEqual(self.provider.posts, [])
                self.assertFalse(self.receipt.exists())
        self.provider.release = self.provider.draft()
        self.provider.listing = [[self.provider.release], [self.provider.draft(id=92)]]
        with self.assertRaisesRegex(ValueError, "duplicate releases"):
            self.prepare()
        self.assertEqual(self.provider.posts, [])

    def test_annotated_tag_and_same_named_branch_use_only_tags_namespace(self):
        self.provider.annotated = True
        self.prepare()
        self.assertTrue(any("git/ref/tags/v1.2.3" in call[-1] for call in self.provider.calls))
        self.assertFalse(any("commits/v1.2.3" in call[-1] or "heads/v1.2.3" in call[-1] for call in self.provider.calls))

    def test_wrong_ref_moved_tag_and_racing_release_stop_before_post(self):
        for change in ("wrong-ref", "moved", "moved-while-verifying", "appeared"):
            with self.subTest(change=change):
                self.provider.ref = "refs/heads/v1.2.3" if change == "wrong-ref" else "refs/tags/v1.2.3"
                self.provider.tag_commit = "c" * 40 if change == "moved" else COMMIT
                tags = []
                listings = []

                def tag():
                    tags.append(1)
                    if change == "moved-while-verifying" and len(tags) == 2:
                        self.provider.tag_commit = "c" * 40

                def listing():
                    listings.append(1)
                    if change == "appeared" and len(listings) == 2:
                        self.provider.release = self.provider.draft()

                self.provider.on_tag, self.provider.on_list = tag, listing
                with self.assertRaises(ValueError):
                    self.prepare()
                self.assertEqual(self.provider.posts, [])
                self.assertFalse(self.receipt.exists())

    def test_changed_attempt_artifact_jobs_signature_or_expiration_cannot_reselect(self):
        cases = (
            ("attempt", lambda p: p.run.update(run_attempt=3)),
            ("expired", lambda p: p.artifact.update(expired=True)),
            ("artifact", lambda p: p.artifact.update(id=43)),
            ("jobs", lambda p: p.jobs[0].update(conclusion="failure")),
            ("signature", lambda p: p.certificate.update(buildTrigger="workflow_dispatch")),
            ("missing", lambda p: p.files.pop("validation.sigstore.json")),
            ("source", lambda p: p.run.update(head_sha="f" * 40)),
        )
        for name, change in cases:
            with self.subTest(name=name):
                provider = DraftProvider()
                change(provider)
                if name == "missing":
                    provider.repack()
                with (
                    patch("research_repo_tools.release_drafts.api", side_effect=lambda endpoint, **kw: provider.read(endpoint)),
                    patch("research_repo_tools.release_validation.subprocess.run", provider.execute),
                ):
                    with self.assertRaises(ValueError):
                        self.prepare()
                self.assertEqual(self.provider.posts, [])
                self.assertFalse(self.receipt.exists())

    def test_changed_evidence_between_checks_prevents_creation(self):
        self.provider.on_list = lambda: self.provider.run.update(run_attempt=3)
        with self.assertRaisesRegex(ValueError, "attempt changed"):
            self.prepare()
        self.assertEqual(self.provider.posts, [])

    def test_captured_identity_survives_deleted_or_replaced_draft(self):
        self.prepare()
        original = self.receipt.read_bytes()
        for replacement in (None, self.provider.draft(id=92)):
            with self.subTest(replacement=replacement):
                self.provider.release = replacement
                with self.assertRaisesRegex(ValueError, "disappeared|replaced"):
                    self.prepare()
                self.assertEqual(self.receipt.read_bytes(), original)
                self.assertEqual(len(self.provider.posts), 1)

    def test_ambiguous_response_requires_original_receipt_and_explicit_reviewed_id(self):
        self.provider.response = subprocess.TimeoutExpired("gh", 120)
        with self.assertRaises(DraftPreparationUnknownError):
            self.prepare()
        pending = self.receipt.read_bytes()
        self.assertEqual(json.loads(pending)["state"], "pending")
        with self.assertRaisesRegex(DraftPreparationUnknownError, "pending draft creation"):
            self.prepare()
        with self.assertRaises(ValueError):
            self.prepare(recover_release_id=92)
        self.assertEqual(self.receipt.read_bytes(), pending)
        self.assertEqual(self.prepare(recover_release_id=91).release_id, 91)
        self.assertEqual(len(self.provider.posts), 1)
        self.assertEqual(json.loads(self.receipt.read_bytes())["release_id"], 91)

    def test_malformed_post_response_and_post_create_drift_keep_retry_guard(self):
        for response in (b"invalid", b"{}", b'{"id":91,"id":92}', b'{"id":true}'):
            with self.subTest(response=response):
                receipt = self.root / ("receipt-" + hashlib.sha256(response).hexdigest())
                self.provider.release, self.provider.response = None, response
                with self.assertRaises(DraftPreparationUnknownError):
                    self.prepare(receipt=receipt)
                with self.assertRaises(DraftPreparationUnknownError):
                    self.prepare(receipt=receipt)
                self.assertEqual(json.loads(receipt.read_bytes())["state"], "pending")
        self.provider.release, self.provider.response = None, None
        self.provider.on_create = lambda: self.provider.run.update(run_attempt=3)
        with self.assertRaises(DraftPreparationUnknownError):
            self.prepare()
        self.assertEqual(json.loads(self.receipt.read_bytes())["release_id"], 91)
        count = len(self.provider.posts)
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(len(self.provider.posts), count)

    def test_post_create_lifecycle_body_title_and_tag_drift_retain_captured_id(self):
        changes = (("draft", False), ("prerelease", True), ("immutable", True), ("body", "edited"), ("name", "edited"), ("tag", "c" * 40))
        for field, value in changes:
            with self.subTest(field=field):
                self.provider.release = None
                self.provider.tag_commit = COMMIT
                receipt = self.root / f"{field}-receipt.json"

                def drift():
                    if field == "tag":
                        assert isinstance(value, str)
                        self.provider.tag_commit = value
                    else:
                        assert self.provider.release is not None
                        self.provider.release[field] = value

                self.provider.on_create = drift
                with self.assertRaises(DraftPreparationUnknownError):
                    self.prepare(receipt=receipt)
                self.assertEqual(json.loads(receipt.read_bytes())["release_id"], 91)
                count = len(self.provider.posts)
                with self.assertRaises(ValueError):
                    self.prepare(receipt=receipt)
                self.assertEqual(len(self.provider.posts), count)

    def test_failed_id_capture_preserves_pending_receipt_and_never_reposts(self):
        with patch("research_repo_tools.release_drafts.replace_many", side_effect=OSError("receipt replacement failed")):
            with self.assertRaises(DraftPreparationUnknownError):
                self.prepare()
        self.assertEqual(json.loads(self.receipt.read_bytes())["state"], "pending")
        with self.assertRaises(DraftPreparationUnknownError):
            self.prepare()
        self.assertEqual(len(self.provider.posts), 1)
        self.provider.release = None
        with self.assertRaises(ValueError):
            self.prepare(recover_release_id=91)
        self.assertEqual(json.loads(self.receipt.read_bytes())["state"], "pending")
        self.assertEqual(len(self.provider.posts), 1)

    def test_known_creation_identity_survives_malformed_response_details(self):
        self.provider.response = self.provider.draft(body=123)
        with self.assertRaises(DraftPreparationUnknownError):
            self.prepare()
        self.assertEqual(json.loads(self.receipt.read_bytes())["release_id"], 91)
        self.provider.release = self.provider.draft(id=92)
        with self.assertRaisesRegex(ValueError, "cannot replace"):
            self.prepare(recover_release_id=92)
        self.assertEqual(len(self.provider.posts), 1)

    def test_tag_move_during_final_absence_lookup_prevents_post(self):
        calls = []

        def move():
            calls.append(1)
            if len(calls) == 2:
                self.provider.tag_commit = "c" * 40

        self.provider.on_list = move
        with self.assertRaisesRegex(ValueError, "remote release tag"):
            self.prepare()
        self.assertEqual(self.provider.posts, [])
        self.assertFalse(self.receipt.exists())

    def test_invalid_repository_tag_and_commit_stop_at_input_boundary(self):
        for repository, tag, commit in (
            ("../repo", "v1.2.3", COMMIT),
            ("example/package", "1.2.3", COMMIT),
            ("example/package", "v1.2.3-rc.1", COMMIT),
            ("example/package", "v1.2.3", "a" * 39),
        ):
            with self.subTest(repository=repository, tag=tag, commit=commit), self.assertRaises(ValueError):
                prepare_release_draft(
                    self.root,
                    repository,
                    tag,
                    commit,
                    policy=SOURCE,
                    expected=self.selection,
                    title="Release 1.2.3",
                    notes=self.notes,
                    receipt=self.receipt,
                    approve=True,
                )
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.provider.posts, [])

    def test_invalid_assertions_and_receipts_reject_before_provider_access(self):
        for changes in (
            {"approve": False},
            {"approve": 1},
            {"title": "bad\n"},
            {"notes": b"\xff"},
            {"notes": b""},
            {"notes": b"a\0b"},
            {"expected": b""},
            {"policy": CARGO},
            {"recover_release_id": True},
            {"recover_release_id": 91},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.prepare(**changes)
        self.assertEqual(self.provider.calls, [])
        self.assertEqual(self.provider.posts, [])
        self.prepare()
        before = json.loads(self.receipt.read_bytes())
        for field, value in (("state", "pending"), ("release_id", True), ("release_id", None), ("notes_sha256", "f" * 64), ("extra", "unknown")):
            with self.subTest(field=field):
                self.receipt.write_bytes(encode({**before, field: value}))
                with self.assertRaises(ValueError):
                    self.prepare()
        self.receipt.write_bytes(encode(before))
        for changes in ({"title": "changed"}, {"notes": b"different\n"}, {"expected": self.selection + b"\n"}, {"recover_release_id": 92}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.prepare(**changes)
        self.assertEqual(len(self.provider.posts), 1)

    def test_journal_sync_failure_prevents_post_and_partial_receipt_blocks_retry(self):
        from research_repo_tools.release_drafts import _reserve

        def fail_receipt_sync(path, payload):
            # Evidence extraction also fsyncs files. Inject only at the journal
            # boundary so the fixture reaches the intended failure precondition.
            with patch("research_repo_tools.release_drafts.os.fsync", side_effect=OSError("sync failed")):
                _reserve(path, payload)

        with patch("research_repo_tools.release_drafts._reserve", side_effect=fail_receipt_sync):
            with self.assertRaises(OSError):
                self.prepare()
        self.assertEqual(self.provider.posts, [])
        with self.assertRaises(DraftPreparationUnknownError):
            self.prepare()

    def test_cli_prepares_without_checkout_and_retains_target_for_attachment(self):
        interface_policy(self.root)
        (self.root / "selection.json").write_bytes(self.selection)
        (self.root / "notes.md").write_bytes(self.notes)
        args = [
            "--root",
            str(self.root),
            "release",
            "assets",
            "prepare",
            "evidence.toml",
            "--repository",
            "example/package",
            "--tag",
            "v1.2.3",
            "--commit",
            COMMIT,
            "--expected-title",
            "Release 1.2.3",
            "--expected",
            "selection.json",
            "--notes",
            "notes.md",
            "--receipt",
            "receipt.json",
            "--output",
            "target.json",
            "--approve",
        ]
        caller = self.root / "caller"
        caller.mkdir()
        with contextlib.chdir(caller), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(cli.main(args), 0)
        target = json.loads((self.root / "target.json").read_bytes())
        self.assertEqual((target["release_id"], target["expected_title"]), (91, "Release 1.2.3"))
        self.assertEqual(list(caller.iterdir()), [])
        self.assertEqual(len(self.provider.posts), 1)


class TestDraftWorkflowShell(unittest.TestCase):
    def test_shipped_shell_blocks_preserve_handoff_and_original_recovery(self):
        source = template("prepare-draft.yml", owner="example", repository="package")
        workflow = yaml.safe_load(source)
        jobs = workflow["jobs"]
        self.assertEqual(workflow["permissions"], {"actions": "read", "contents": "read", "checks": "read"})
        self.assertEqual(jobs["prepare"]["permissions"], {"actions": "read", "contents": "write", "checks": "read"})
        verify = next(step["run"] for step in jobs["verify"]["steps"] if step.get("id") == "source")
        writer = next(step["run"] for step in jobs["prepare"]["steps"] if step.get("name") == "Authenticate inert handoff and prepare unpublished draft")
        self.assertFalse(any("checkout@" in step.get("uses", "") for step in jobs["prepare"]["steps"]))
        with tempfile.TemporaryDirectory(prefix="workflow shell café ") as directory:
            root = Path(directory).resolve()
            checkout, temporary = root / "observed checkout", root / "runner temp"
            checkout.mkdir()
            temporary.mkdir()
            (root / "guide.yml").write_text(source, encoding="utf-8", newline="\n")
            (checkout / "pyproject.toml").write_bytes(
                b'[project]\nname="sample"\nversion="1.2.3"\n'
                b'[tool.research-repo-tools.publishing]\nregistry="pypi"\npackage="sample"\nrepository="example/package"\n'
                b'required-checks=[{name="native", app-id=15368}]\n'
                b'[tool.research-repo-tools.toolchain.cargo]\ntectonic="0.15.0"\ngit-cliff="2.14.1"\n'
            )
            (checkout / "CHANGELOG.md").write_bytes(b"# Changelog\r\n\r\n## [1.2.3] - 2026-09-01\r\n\r\n- Verified notes.\r\n")
            (checkout / "tooling").mkdir()
            interface_policy(checkout / "tooling").rename(checkout / "tooling/release-evidence.toml")
            (checkout / "sitecustomize.py").write_bytes(b'raise AssertionError("checkout code must not execute")\n')
            (root / "command output").write_bytes(b"")
            env = dict(
                os.environ,
                FIXTURE_ROOT=str(root),
                FIXTURE_PYTHON=Path(sys.executable).as_posix(),
                FIXTURE_SCRIPT=Path(release_evidence.__file__).resolve().as_posix(),
                GITHUB_WORKSPACE=str(checkout),
                RUNNER_TEMP=str(temporary),
                GITHUB_REPOSITORY="example/package",
                GITHUB_EVENT_NAME="push",
                GITHUB_REF="refs/tags/v1.2.3",
                RELEASE_TAG="v1.2.3",
                GITHUB_SHA=COMMIT,
                GITHUB_RUN_ID="101",
                GITHUB_RUN_ATTEMPT="1",
                GITHUB_OUTPUT=str(root / "command output"),
                PYTHONPATH=str(checkout),
                MSYS2_ARG_CONV_EXCL="*",
            )
            # Substitute the same installed fixture interpreter for both verified runtime paths.
            verify = verify.replace('"$RUNNER_TEMP/test-runtime/bin/python"', "python")
            prefix = """python() { "$FIXTURE_PYTHON" -I -X utf8 "$FIXTURE_SCRIPT" "$@"; }
git() {
  test "$1 $2" = "--no-pager rev-parse" || return 99
  case "$3" in
    "$GITHUB_SHA^{commit}") printf '%s\\n' "$GITHUB_SHA" ;;
    'refs/tags/v1.2.3^{commit}') printf '%s\\n' "$FIXTURE_TAG_COMMIT" ;;
    *) return 99 ;;
  esac
}
"""
            env["FIXTURE_TAG_COMMIT"] = COMMIT
            shell = workflow_bash()

            def execute(block, *, cwd, environment=env):
                return subprocess.run(
                    [shell, "-euo", "pipefail"],
                    input=(prefix + block).encode("utf-8"),
                    cwd=cwd,
                    env=environment,
                    capture_output=True,
                    timeout=120,
                )

            moved = execute(verify, cwd=checkout, environment={**env, "FIXTURE_TAG_COMMIT": "b" * 40})
            self.assertEqual(moved.returncode, 1)
            self.assertIn(b"fetched tag differs from the original push", moved.stderr)
            self.assertFalse((temporary / "handoff").exists())
            result = execute(verify, cwd=checkout)
            self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode("utf-8"))
            payload = (temporary / "handoff/handoff.json").read_bytes()
            tooling = checkout / "tooling"
            (tooling / "release-evidence.toml").rename(tooling / "custom native.toml")
            (tooling / "release-workflow.toml").write_bytes(b'schema=1\nnative-policy="tooling/custom native.toml"\n')
            custom_runner = root / "custom runner temp"
            custom_runner.mkdir()
            result = execute(verify, cwd=checkout, environment={**env, "RUNNER_TEMP": str(custom_runner)})
            self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode("utf-8"))
            self.assertEqual((custom_runner / "handoff/handoff.json").read_bytes(), payload)
            provider = WorkflowProvider()
            provider.handoff(payload)
            env.update(RELEASE_COMMIT=COMMIT, HANDOFF_ID="301", HANDOFF_SHA256=provider.handoff_artifact["digest"][7:])
            self.assertIn(f"commit={COMMIT}\n".encode(), (root / "command output").read_bytes())
            self.assertNotIn(b"\r", (root / "command output").read_bytes())
            bad = execute(writer, cwd=temporary, environment={**env, "FIXTURE_DOWNLOAD_DRIFT": "1"})
            self.assertEqual(bad.returncode, 1, (bad.stdout + bad.stderr).decode("utf-8"))
            self.assertIn("digest", bad.stderr.decode("utf-8"))
            self.assertEqual(json.loads((root / "provider.json").read_bytes())["posts"], [])
            result = execute(writer, cwd=temporary)
            self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode("utf-8"))
            state = temporary / "draft-state"
            retained = {p.name: p.read_bytes() for p in state.iterdir()}
            self.assertEqual(retained["handoff.json"], payload)
            self.assertEqual(json.loads(retained["target.json"])["release_id"], 91)
            # The guide requires original producer assertions and current
            # execution assertions for recovery; pass both through the shell.
            recovery = writer.replace('--run-id "$GITHUB_RUN_ID"', '--run-id "101"')
            result = execute(recovery, cwd=temporary, environment={**env, "GITHUB_RUN_ID": "999"})
            self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode("utf-8"))
            self.assertEqual({p.name: p.read_bytes() for p in state.iterdir()}, retained)
            self.assertEqual(len(json.loads((root / "provider.json").read_bytes())["posts"]), 1)
            (state / "draft-receipt.json").unlink()
            result = execute(writer, cwd=temporary)
            self.assertEqual(result.returncode, 1, (result.stdout + result.stderr).decode("utf-8"))
            self.assertIn("journal is missing", result.stderr.decode("utf-8"))
            self.assertEqual(len(json.loads((root / "provider.json").read_bytes())["posts"]), 1)
            self.assertEqual((state / "handoff.json").read_bytes(), payload)


if __name__ == "__main__":
    unittest.main()
