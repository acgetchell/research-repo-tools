"""Original tag-push receipt contracts, also executed from wheel/sdist installs."""

import contextlib
import copy
import hashlib
import io
import json
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from research_repo_tools import cli, config, release_interfaces
from research_repo_tools.published_event import PublishedEventPolicy, PublishedEventSelection, verify_published_event
from research_repo_tools.release_assets import serialize_release_target
from research_repo_tools.release_receipts import DiscoverOriginal, FrozenReceipt, OriginalRun, TagSource, retrieve_draft_receipt
from research_repo_tools.release_validation import ValidationPolicy
from tests.doubles import attribute, raises, substitute, temporary_mapping
from tests.fixtures import directory_alias
from tests.fixtures.receipts import COMMIT, POLICY, SOURCE, Provider


class TestDraftReceipts:
    @pytest.fixture(autouse=True)
    def prepare_draft_receipts(self):
        self.provider = Provider()

    def retrieve(self, *, selection=DiscoverOriginal(), policy=POLICY):
        with substitute("research_repo_tools.release_validation.subprocess.run", self.provider.execute):
            return retrieve_draft_receipt(policy, SOURCE, self.provider.read, selection=selection)

    def test_original_dotted_tag_annotated_source_and_frozen_retry(self):
        self.provider.annotated = True
        result = self.retrieve()
        assert result.target == self.provider.target
        record = json.loads(result.selection)
        assert (record["run"]["id"], record["run"]["run_attempt"], record["artifact"]["id"]) == (101, 1, 201)
        assert record["source"] == {"ref": SOURCE.ref, "commit": COMMIT}
        assert record["target_sha256"] == hashlib.sha256(result.target_bytes).hexdigest()
        assert record["receipt_sha256"] == hashlib.sha256(result.receipt_bytes).hexdigest()
        assert f"git/tags/{'d' * 40}" in self.provider.calls
        self.provider.calls.clear()
        # A new run does not replace the frozen run, even if discovery would fail.
        self.provider.history = [dict(self.provider.run, id=102)]
        assert self.retrieve(selection=FrozenReceipt(result.selection)) == result
        assert not any("/runs?" in call or "/artifacts?" in call for call in self.provider.calls)

    def published(self):
        policy = PublishedEventPolicy(
            ValidationPolicy(
                POLICY.repository,
                POLICY.workflow,
                POLICY.workflow_name,
                POLICY.required_steps,
                runner_labels=tuple((name, ("ubuntu-24.04",)) for name, _ in POLICY.required_steps),
            )
        )
        provider = Provider()
        receipt = provider.retain_published()
        selection = PublishedEventSelection(101, 1, 201, provider.artifact["digest"])
        return provider, policy, selection, receipt

    def test_published_event_confirms_the_original_artifact_and_hosted_steps(self, resources, subtests):
        provider, policy, selection, receipt = self.published()
        resources.enter_context(substitute("research_repo_tools.release_validation.subprocess.run", provider.execute))
        assert verify_published_event(policy, provider.target, selection, provider.read) == receipt
        for field, change in (("workflow_id", 17), ("event", "workflow_dispatch"), ("run_attempt", 2), ("display_title", POLICY.workflow_name)):
            with subtests.test(field=field), temporary_mapping(provider.run, {field: change}), pytest.raises(ValueError, match="published event run"):
                verify_published_event(policy, provider.target, selection, provider.read)
        failures = [
            (provider.workflow, {"name": "Other publisher"}, "workflow identity"),
            (provider.artifact, {"expired": True}, "expired"),
            (provider.artifact, {"id": 301}, "selected ID or digest"),
            (provider.artifact, {"digest": "sha256:" + "a" * 64}, "selected ID or digest"),
            (provider.jobs[0], {"labels": ["self-hosted", "ubuntu-24.04"]}, "hosted platform"),
            (provider.jobs[1], {"steps": []}, "required step"),
        ]
        for record, change, diagnostic in failures:
            with subtests.test(change=change), temporary_mapping(record, change), pytest.raises(ValueError, match=diagnostic):
                verify_published_event(policy, provider.target, selection, provider.read)
        provider.workflow_text = b"on: {release: {types: [edited, published]}}\n"
        with pytest.raises(ValueError, match="published release event"):
            verify_published_event(policy, provider.target, selection, provider.read)
        assert len(provider.downloads) == 1
        with pytest.raises(ValueError, match="original release event attempt"):
            replace(selection, attempt=2)

    @pytest.mark.parametrize(
        ("change", "diagnostic"),
        [
            ("workflow", "published event identity changed"),
            ("rerun", "published event run differs"),
            ("job", "published event identity changed"),
            ("receipt", "published event receipt does not identify"),
            ("digest", "receipt artifact differs from the selected ID or digest"),
        ],
    )
    def test_published_event_rechecks_provider_identity_after_receipt_download(self, change, diagnostic):
        provider, policy, selection, receipt = self.published()
        if change == "workflow":

            def change_ids():
                provider.workflow["id"] += 5
                provider.run["workflow_id"] = provider.workflow["id"]

            provider.after_download = change_ids
        elif change == "rerun":
            provider.after_download = lambda: provider.run.update(run_attempt=2)
        elif change == "job":
            provider.after_download = lambda: provider.jobs[0].update(id=99)
        elif change == "digest":
            provider.after_download = lambda: provider.artifact.update(digest="sha256:" + "a" * 64)
        else:
            provider.retain({"published-release.json": json.dumps(dict(receipt, release_id=True)).encode()})
            selection = replace(selection, digest=provider.artifact["digest"])
        with substitute("research_repo_tools.release_validation.subprocess.run", provider.execute), pytest.raises(ValueError, match=diagnostic):
            verify_published_event(policy, provider.target, selection, provider.read)
        assert len(provider.downloads) == 1

    def test_published_event_rejects_rerun_during_final_artifact_read(self):
        provider, policy, selection, _ = self.published()

        def read(endpoint):
            result = provider.read(endpoint)
            if provider.downloads and endpoint == f"actions/artifacts/{selection.artifact}":
                provider.run["run_attempt"] = 2
            return result

        with (
            substitute("research_repo_tools.release_validation.subprocess.run", provider.execute),
            pytest.raises(ValueError, match="published event run"),
        ):
            verify_published_event(policy, provider.target, selection, read)
        assert len(provider.downloads) == 1

    def test_branch_tag_collisions_require_source_workflow_with_tag_only_push(self, subtests):
        for trigger in ("on: push", "on: [push]", "on: {push: {}}", 'on: {push: {branches: ["v1.2.3"]}}', 'on: {push: {tags: ["v*"], branches: ["*"]}}'):
            with subtests.test(trigger=trigger):
                self.provider = Provider()
                self.provider.workflow_text = (trigger + "\njobs: {}\n").encode()
                with pytest.raises(ValueError):
                    self.retrieve()
                assert self.provider.downloads == []

    def test_source_workflow_rejects_duplicate_keys_merges_and_recursive_aliases(self, subtests):
        for text in (
            'on: {push: {tags: ["v*"]}}\non: push\n',
            'on: {push: {tags: ["v*"], tags: ["*"]}}\n',
            'on: {push: {<<: {tags: ["v*"]}}}\n',
            "on: &loop {push: *loop}\n",
        ):
            with subtests.test(text=text):
                self.provider.workflow_text = text.encode()
                with pytest.raises(ValueError):
                    self.retrieve()
        assert self.provider.downloads == []

    def test_run_identity_rejections_precede_download(self, subtests):
        for field, value in (
            ("id", 102),
            ("id", True),
            ("run_attempt", 2),
            ("run_attempt", True),
            ("workflow_id", 8),
            ("path", ".github/workflows/other.yml"),
            ("path", POLICY.workflow + "@refs/heads/v1.2.3"),
            ("head_sha", "b" * 40),
            ("head_branch", "main"),
            ("event", "pull_request"),
            ("event", "workflow_dispatch"),
            ("pull_requests", [{}]),
            ("status", "in_progress"),
            ("conclusion", "failure"),
            ("conclusion", "skipped"),
            ("repository", {"id": 4, "full_name": "other/package"}),
            ("head_repository", {"id": 5, "full_name": POLICY.repository}),
            ("head_repository", {"id": 4, "full_name": "fork/package"}),
        ):
            with subtests.test(field=field, value=value):
                self.provider = Provider()
                self.provider.run[field] = value
                with pytest.raises(ValueError):
                    self.retrieve(selection=OriginalRun(101))
                assert self.provider.downloads == []

    def test_custom_run_name_is_distinct_from_the_static_workflow(self):
        self.provider.run.update(name="Prepare original v1.2.3 draft", display_title="Prepare original v1.2.3 draft")
        assert self.retrieve().target == self.provider.target
        self.provider.workflow["name"] = "Unexpected workflow"
        with pytest.raises(ValueError, match="workflow identity"):
            self.retrieve()

    def test_missing_ambiguous_and_paginated_history_never_selects_latest(self, subtests):
        for history in ([], [101, 101], [101, 102]):
            with subtests.test(history=history):
                self.provider = Provider()
                self.provider.history = [dict(self.provider.run, id=identifier) for identifier in history]
                with pytest.raises(ValueError):
                    self.retrieve()
        self.provider = Provider()
        self.provider.history = [dict(self.provider.run, id=index, head_branch="unrelated") for index in range(1000, 1100)] + [self.provider.run]
        assert self.retrieve().target.release_id == 91
        assert "actions/workflows/7/runs?per_page=100&page=2" in self.provider.calls
        self.provider.history.append(dict(self.provider.run, id=102, head_sha="b" * 40, conclusion="failure"))
        with pytest.raises(ValueError):
            self.retrieve()
        # Explicit manual recovery still verifies the complete selected identity.
        assert self.retrieve(selection=OriginalRun(101)).target.release_id == 91

    def test_job_and_required_step_failures(self, subtests):
        for mutation in (
            "missing-job",
            "failed-job",
            "skipped-job",
            "wrong-attempt",
            "missing-step",
            "failed-step",
            "skipped-step",
            "duplicate-job",
            "duplicate-step",
        ):
            with subtests.test(mutation=mutation):
                self.provider = Provider()
                job = self.provider.jobs[-1]
                if mutation == "missing-job":
                    self.provider.jobs.pop()
                elif mutation == "duplicate-job":
                    self.provider.jobs.append(copy.deepcopy(job))
                elif mutation == "wrong-attempt":
                    job["run_attempt"] = 2
                elif mutation in {"failed-job", "skipped-job"}:
                    job["conclusion"] = "failure" if mutation == "failed-job" else "skipped"
                elif mutation == "missing-step":
                    job["steps"].pop()
                elif mutation == "duplicate-step":
                    job["steps"].append(copy.deepcopy(job["steps"][-1]))
                else:
                    job["steps"][-1]["conclusion"] = "failure" if mutation == "failed-step" else "skipped"
                with pytest.raises(ValueError):
                    self.retrieve()
                assert self.provider.downloads == []

    def test_artifact_identity_missing_expired_replaced_and_unbound_digest(self, subtests):
        for field, value in (("expired", True), ("name", "draft-receipt-101-2"), ("digest", None), ("size_in_bytes", 0), ("workflow_run", {"id": 102})):
            with subtests.test(field=field):
                self.provider = Provider()
                self.provider.artifact[field] = value
                with pytest.raises(ValueError):
                    self.retrieve()
                assert self.provider.downloads == []
        self.provider = Provider()
        frozen = FrozenReceipt(self.retrieve().selection)
        self.provider.artifact["id"] = 202
        with pytest.raises(ValueError, match="identity changed"):
            self.retrieve(selection=frozen)

    def test_zip_digest_and_exact_inert_inventory_are_verified(self, subtests):
        self.provider.zip += b"changed"
        with pytest.raises(ValueError, match="ZIP size or SHA-256"):
            self.retrieve()
        for name in ("extra.py", "../target.json", "target.json/", "TARGET.json"):
            with subtests.test(name=name):
                self.provider = Provider()
                self.provider.retain(
                    {
                        "target.json": serialize_release_target(self.provider.target),
                        "draft-receipt.json": json.dumps(self.provider.receipt).encode(),
                        name: b"inert",
                    }
                )
                with pytest.raises(ValueError, match="artifact must contain exactly"):
                    self.retrieve()
                assert len(self.provider.downloads) == 1

    def test_authenticated_bytes_still_require_captured_target_consistency(self, subtests):
        for field, value, diagnostic in (
            ("state", "pending", "receipt and target differ"),
            ("release_id", True, "captured release ID must be a positive integer"),
            ("release_id", 92, "receipt and target differ"),
            ("commit", "b" * 40, "receipt and target differ"),
            ("tag", "v1.2.4", "receipt and target differ"),
            ("title", "changed", "receipt and target differ"),
            ("notes_sha256", "bad", "draft notes SHA-256 must be a lowercase SHA-256 digest"),
        ):
            with subtests.test(field=field):
                self.provider = Provider()
                self.provider.receipt[field] = value
                self.provider.retain()
                with pytest.raises(ValueError, match=diagnostic):
                    self.retrieve()
                assert len(self.provider.downloads) == 1

    def test_retry_rejects_changed_attempt_jobs_workflow_and_source(self, subtests):
        for mutation in ("attempt", "job", "workflow", "tag", "bytes"):
            with subtests.test(mutation=mutation):
                self.provider = Provider()
                frozen = FrozenReceipt(self.retrieve().selection)
                if mutation == "attempt":
                    self.provider.run["run_attempt"] = 2
                elif mutation == "job":
                    self.provider.jobs[0]["id"] = 99
                elif mutation == "workflow":
                    self.provider.workflow_text += b"# changed provider source\n"
                elif mutation == "tag":
                    self.provider.tag_commit = "b" * 40
                else:
                    self.provider.receipt["notes_sha256"] = "e" * 64
                    self.provider.retain()
                with pytest.raises(ValueError):
                    self.retrieve(selection=frozen)
                assert len(self.provider.downloads) == 1

    @pytest.mark.parametrize(
        ("mutation", "diagnostic"),
        [
            ("attempt", "original tag-push run, attempt 1"),
            ("tag", "remote tag differs from independent source commit"),
            ("artifact", "missing, expired or mismatched draft-receipt"),
            ("history", "missing or ambiguous original tag-push run"),
            ("inventory", "receipt inventory changed during retrieval"),
        ],
    )
    def test_provider_changes_during_download_do_not_publish_a_selection(self, mutation, diagnostic):
        def change():
            if mutation == "attempt":
                self.provider.run["run_attempt"] = 2
            elif mutation == "tag":
                self.provider.tag_commit = "b" * 40
            elif mutation == "artifact":
                self.provider.artifact["expired"] = True
            elif mutation == "history":
                self.provider.history.append(dict(self.provider.run, id=102))
            else:
                self.provider.artifacts.append(dict(self.provider.artifact, id=202))

        self.provider.after_download = change
        with pytest.raises(ValueError, match=diagnostic):
            self.retrieve()
        assert len(self.provider.downloads) == 1

    def test_invalid_inputs_and_provider_errors_do_not_fall_back(self, subtests):
        for ref, commit in (("refs/heads/v1.2.3", COMMIT), ("refs/tags/v1.2.3-rc.1", COMMIT), (SOURCE.ref, "abc")):
            with subtests.test(ref=ref), pytest.raises(ValueError):
                TagSource(ref, commit)
        for identifier in (True, 0, -1):
            with subtests.test(identifier=identifier), pytest.raises(ValueError):
                OriginalRun(identifier)
        with pytest.raises(ValueError):
            FrozenReceipt(b"{}")
        with pytest.raises(ValueError):
            replace(POLICY, required_steps=())
        with attribute(self.provider, "read", raises(OSError("provider unavailable"))), pytest.raises(OSError, match="provider unavailable"):
            self.retrieve()
        assert self.provider.downloads == []

    def test_cli_rejects_checkout_alias_before_receipt_retrieval(self):
        with tempfile.TemporaryDirectory(prefix="receipt alias café ") as temporary:
            directory = Path(temporary).resolve()
            root = directory / "consumer"
            root.mkdir()
            policy = root / "receipt.toml"
            policy.write_bytes(
                f'schema=1\nrepository="{POLICY.repository}"\nworkflow="{POLICY.workflow}"\nworkflow-name="{POLICY.workflow_name}"\n'
                '[[jobs]]\nname="verify"\nsteps=["Verify source"]\n[[jobs]]\nname="prepare"\nsteps=["Prepare", "Retain"]\n'.encode()
            )
            original = policy.read_bytes()
            alias = directory / "CONSUMER"
            output = alias / "saved receipt"
            errors = io.StringIO()
            with (
                directory_alias(root, alias),
                substitute("research_repo_tools.release_interfaces.api", raises(AssertionError("unexpected provider request"))),
                contextlib.redirect_stderr(errors),
            ):
                assert (
                    cli.main(
                        ["--root", str(root), "release", "assets", "retrieve", "receipt.toml", "--tag", SOURCE.tag, "--commit", COMMIT, "--output", str(output)]
                    )
                    == 1
                )
            assert "outside the consumer checkout" in errors.getvalue()
            assert not output.exists()
            assert policy.read_bytes() == original

    def test_cli_automatically_freezes_and_restores_original_receipt(self):
        with tempfile.TemporaryDirectory(prefix="receipt café ") as temporary:
            directory = Path(temporary).resolve()
            root = directory / "consumer"
            root.mkdir()
            policy = root / "receipt.toml"
            policy.write_text(
                f'schema=1\nrepository="{POLICY.repository}"\nworkflow="{POLICY.workflow}"\nworkflow-name="{POLICY.workflow_name}"\n'
                '[[jobs]]\nname="verify"\nsteps=["Verify source"]\n[[jobs]]\nname="prepare"\nsteps=["Prepare", "Retain"]\n',
                encoding="utf-8",
                newline="\n",
            )
            output = directory / "saved receipt"
            relative_output = str(Path("..") / output.name)
            arguments = ["--root", str(root), "release", "assets", "retrieve", "receipt.toml", "--tag", SOURCE.tag, "--commit", COMMIT]
            competing = directory / "competing"

            def retrieve(*args, **kwargs):
                receipt = retrieve_draft_receipt(*args, **kwargs)
                competing.mkdir()
                (competing / "selection.json").write_bytes(b"other selection")
                return receipt

            with (
                substitute("research_repo_tools.release_interfaces.api", lambda endpoint, **kwargs: self.provider.read(endpoint)),
                substitute("research_repo_tools.release_validation.subprocess.run", self.provider.execute),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()) as errors,
            ):
                assert cli.main([*arguments, "--output", relative_output]) == 0
                before = {path.name: path.read_bytes() for path in output.iterdir()}
                assert set(before) == {"selection.json", "target.json", "draft-receipt.json"}
                with substitute("research_repo_tools.release_receipts.retrieve_draft_receipt", retrieve):
                    assert cli.main([*arguments, "--output", str(competing)]) == 1
                assert "receipt output changed during retrieval" in errors.getvalue()
                assert {path.name: path.read_bytes() for path in competing.iterdir()} == {"selection.json": b"other selection"}
                self.provider.history = []
                assert cli.main([*arguments, "--output", relative_output]) == 0
                assert cli.main([*arguments, "--output", str(output)]) == 0
                restored = directory / "restored"
                assert cli.main([*arguments, "--output", str(restored), "--expected", str(output / "selection.json")]) == 0
                assert {path.name: path.read_bytes() for path in restored.iterdir()} == before
                with contextlib.chdir(directory):
                    direct = cli.parser().parse_args([*arguments[2:], "--output", "../handoff", "--expected", str(Path(relative_output) / "selection.json")])
                    assert release_interfaces.run(direct, config.Config(root=Path("consumer"))) == 0
                assert {path.name: path.read_bytes() for path in (directory / "handoff").iterdir()} == before
                assert cli.main([*arguments, "--output", str(output), "--run-id", "102"]) == 1
                assert cli.main([*arguments, "--output", str(root / "unsafe")]) == 1
                assert cli.main([*arguments, "--output", str(Path("..") / root.name / "unsafe")]) == 1
                self.provider.run["run_attempt"] = 2
                assert cli.main([*arguments, "--output", str(output)]) == 1
                assert {path.name: path.read_bytes() for path in output.iterdir()} == before
                assert not (root / "unsafe").exists()
