"""Source and installed review contracts using synthetic providers, never billing."""

import contextlib
import errno
import io
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

import pytest
from packaging.version import Version

from research_repo_tools import _review_identity, _review_pending, cli, process, review
from research_repo_tools._review_stream import stream_review
from research_repo_tools.evidence import deterministic_json
from research_repo_tools.path_identity import MissingPath, NativePathPolicy, RegularFile
from research_repo_tools.review_protocol import (
    AgentEvents,
    CompletedReview,
    ConsentRequired,
    FailedReview,
    IncompleteReview,
    ProviderResult,
    ReviewApproval,
    ReviewDenied,
    ReviewQuote,
    UncertainReview,
)
from tests.doubles import Recorder, attribute, raises, returns, scripted, substitute, temporary_mapping

SHA = "a" * 40
QUOTE = {
    "type": "action_required",
    "status": "awaiting_confirmation",
    "action": "rerun_with_use_credits",
    "command": "DO NOT EXECUTE; $(touch compromised)",
    "billableFilesCount": 1,
    "maximumCostCents": 25,
    "confirmationHeadCommitId": "b" * 40,
    "promotionTerms": "synthetic fixture only",
}
COMPLETE = {"type": "complete", "status": "review_completed", "findings": 0, "reviewedFiles": ["café.py"], "outcome": "completed", "unreviewedFileCount": 0}


def event(value: Mapping[str, object]) -> bytes:
    return json.dumps(dict(value), ensure_ascii=False).encode("utf-8") + b"\r\n"


def fixture_git_environment() -> dict[str, str]:
    environment = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    environment.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Fixture",
        GIT_AUTHOR_EMAIL="fixture@example.invalid",
        GIT_COMMITTER_NAME="Fixture",
        GIT_COMMITTER_EMAIL="fixture@example.invalid",
    )
    return environment


class GitFixture:
    """Documented read-only byte responses; every other command is rejected."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.head, self.base, self.index_hash = SHA.encode(), b"c" * 40, b"d" * 40
        self.branch = b"refs/heads/topic\n"
        self.config = b"local\0file:.git/config\0remote.origin.url\nhttps://example.invalid/repository\0"
        self.tracked = [b"AGENTS.md", b".coderabbit.yaml", b"cafe.py"]
        self.tree_paths = [*self.tracked, b"deleted.py"]
        self.stage, self.mode = b"0", b"100644"
        self.calls: list[list[str]] = []

    def run(self, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(args)
        prefix = list(_review_identity.READ_ONLY_OPTIONS)
        if args[: len(prefix)] != prefix:
            raise AssertionError(f"Git optional-write safeguards missing: {args}")
        command = args[len(prefix) :]
        match command:
            case ["rev-parse", "--show-toplevel"]:
                value = os.fsencode(self.root) + b"\n"
            case ["rev-parse", "--verify", "HEAD^{commit}"]:
                value = self.head + b"\n"
            case ["rev-parse", "--verify", "--end-of-options", _]:
                value = self.base + b"\n"
            case ["rev-parse", "--symbolic-full-name", "HEAD"]:
                value = self.branch
            case ["merge-base", "--all", "HEAD", _]:
                value = self.base + b"\n"
            case ["rev-parse", "--absolute-git-dir"]:
                value = os.fsencode(self.root / ".git") + b"\n"
            case ["ls-files", "--stage", "-z"]:
                value = b"".join(self.mode + b" " + self.index_hash + b" " + self.stage + b"\t" + name + b"\0" for name in self.tracked)
            case ["ls-tree", "-r", "-z", "HEAD"]:
                value = b"".join(b"100644 blob " + b"e" * 40 + b"\t" + name + b"\0" for name in self.tree_paths)
            case ["ls-files", "--others", "--exclude-standard", "-z"]:
                names = sorted(os.fsencode(path.relative_to(self.root).as_posix()) for path in self.root.rglob("*") if path.is_file())
                value = b"".join(name + b"\0" for name in names if name not in self.tracked)
            case ["config", "--null", "--list", "--show-origin", "--show-scope"]:
                value = self.config
            case _:
                raise AssertionError(f"unexpected or mutating Git command: {command}")
        return subprocess.CompletedProcess(args, 0, value, b"")


class TestReviewConsumer:
    @pytest.fixture(autouse=True)
    def prepare_review_consumer(self, resources) -> None:
        self.stack = contextlib.ExitStack()
        resources.callback(self.stack.close)
        self.area = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix="review café "))).resolve()
        self.root = self.area / "consumer"
        self.root.mkdir()
        for name, content in (("AGENTS.md", b"review instructions\n"), (".coderabbit.yaml", b"reviews: {}\n"), ("cafe.py", b"print('original')\r\n")):
            (self.root / name).write_bytes(content)
        self.pending = self.area / "pending.json"
        self.git = GitFixture(self.root)
        self.stack.enter_context(attribute(_review_identity, "run_git_bytes", self.git.run))
        self.provider = review._Provider(Path(sys.executable), Version("0.9.5"), "f" * 64)
        self.stack.enter_context(attribute(review, "_provider", lambda: self.provider))
        self.base_checks: list[str] = []
        self.stack.enter_context(attribute(review, "_verify_base", lambda root, base: self.base_checks.append(base)))
        self.calls: list[list[str]] = []
        self.results: list[Mapping[str, object] | int] = [QUOTE]
        self.findings: list[dict[str, str]] = []
        self.exit_code = 0
        self.output: list[bytes] = []
        self.final_newline = True
        self.script = self.area / "synthetic provider.py"
        self.stack.enter_context(attribute(review, "stream_review", self.invoke))

    def invoke(
        self, command: Path, args: list[str], *, cwd: Path, env: Mapping[str, str], output: Callable[[bytes], None], timeout: float | None
    ) -> ProviderResult:
        self.calls.append(args)
        selected = self.results.pop(0)
        if isinstance(selected, int):
            source = f"raise SystemExit({selected})\n"
        else:
            payload = event({"type": "status", "message": "café progress"}) + b"".join(event(finding) for finding in self.findings) + event(selected)
            if not self.final_newline:
                payload = payload.removesuffix(b"\r\n")
            source = f"import os, sys\npayload = {payload!r}\nfor byte in payload:\n    os.write(sys.stdout.fileno(), bytes([byte]))\nraise SystemExit({self.exit_code})\n"
        self.script.write_text(source, encoding="utf-8", newline="\n")
        return stream_review(Path(sys.executable), [str(self.script), *args], cwd=cwd, env=env, output=output, timeout=timeout)

    def start(self, *, base: str | None = None) -> ConsentRequired:
        result = review.start(self.root, base=base, pending_path=self.pending, output=self.output.append)
        assert isinstance(result, ConsentRequired)
        return result

    def approval(self, result: ConsentRequired) -> ReviewApproval:
        assert result.pending_identity is not None
        return ReviewApproval(result.pending_identity, "USD", "incremental", "synthetic provider contract, not a real quote", True)

    def test_free_first_scoped_paid_resume_and_one_use(self) -> None:
        result = self.start(base="main")
        assert (result.repository, result.head, result.base_commit) == (str(self.root), SHA, self.git.base.decode())
        assert result.quote.terms() == (1, 25, "b" * 40)
        assert "--use-credits" not in self.calls[0]
        self.results = [QUOTE, COMPLETE]
        approval = self.approval(result)
        assert review.resume(self.pending, approval, output=self.output.append) == CompletedReview(0, ("café.py",))
        assert len(self.calls) == 3
        assert self.calls[1] == self.calls[0]
        assert self.calls[2] == [*self.calls[0], "--use-credits"]
        assert not any(arg in self.calls[2] for arg in ("--fresh", "--gate", QUOTE["command"]))
        assert event(COMPLETE) in b"".join(self.output)
        with pytest.raises(ValueError, match="already used"):
            review.resume(self.pending, approval, output=self.output.append)
        assert len(self.calls) == 3
        assert not (self.root / "compromised").exists()

    def test_dirty_and_git_context_changes_reject_approval(self, subtests) -> None:
        for change in ("bytes", "untracked", "instructions", "configuration", "index", "head", "base", "branch", "git-config", "provider"):
            with subtests.test(change=change), contextlib.ExitStack() as scope:
                self.pending = self.area / f"{change}.json"
                self.results = [QUOTE]
                result = self.start(base="main")
                if change in {"bytes", "instructions", "configuration"}:
                    path = self.root / {"bytes": "cafe.py", "instructions": "AGENTS.md", "configuration": ".coderabbit.yaml"}[change]
                    previous = path.read_bytes()
                    scope.callback(path.write_bytes, previous)
                    path.write_bytes(previous + b"changed\n")
                elif change == "untracked":
                    path = self.root / "new file café.txt"
                    path.write_bytes(b"new\0bytes\r\n")
                    scope.callback(path.unlink)
                elif change == "provider":
                    scope.enter_context(attribute(self, "provider", replace(self.provider, identity="0" * 64)))
                else:
                    name = {"index": "index_hash", "git-config": "config"}.get(change, change)
                    changed = self.git.config + b"local\0file:.git/config\0core.autocrlf\ntrue\0" if change == "git-config" else b"1" * 40
                    scope.enter_context(attribute(self.git, name, changed))
                count = len(self.calls)
                with pytest.raises(ValueError, match="inputs changed"):
                    review.resume(self.pending, self.approval(result), output=self.output.append)
                assert len(self.calls) == count

    def test_changed_price_returns_new_pending_without_payment(self, resources) -> None:
        result = self.start()
        self.results = [{**QUOTE, "maximumCostCents": 50}]
        changed = review.resume(self.pending, self.approval(result), output=self.output.append)
        assert isinstance(changed, ConsentRequired)
        assert isinstance(changed, ConsentRequired) and changed.pending_path is not None
        path = Path(changed.pending_path)
        resources.callback(path.parent.rmdir)
        resources.callback(path.unlink)
        assert result.pending_identity != changed.pending_identity
        assert changed.quote.terms()[1] == 50
        assert not any("--use-credits" in args for args in self.calls)

    def test_refresh_can_complete_using_included_capacity(self) -> None:
        result = self.start()
        self.results = [COMPLETE]
        assert isinstance(review.resume(self.pending, self.approval(result), output=self.output.append), CompletedReview)
        assert not any("--use-credits" in args for args in self.calls)

    def test_changes_during_refresh_stop_before_paid_effect(self) -> None:
        result = self.start()
        self.results = [QUOTE]

        def edited(chunk: bytes) -> None:
            (self.root / "cafe.py").write_bytes(b"edited during refresh\n")

        assert isinstance(review.resume(self.pending, self.approval(result), output=edited), FailedReview)
        assert len(self.calls) == 2
        assert "--use-credits" not in self.calls[-1]

    def test_uncertain_paid_outcome_never_retries(self) -> None:
        result = self.start()
        self.results = [QUOTE, 9]
        assert isinstance(review.resume(self.pending, self.approval(result), output=self.output.append), UncertainReview)
        assert len(self.calls) == 3
        with pytest.raises(ValueError, match="already used"):
            review.resume(self.pending, self.approval(result), output=self.output.append)
        assert len(self.calls) == 3

    def test_uncertain_paid_timeout_interruption_and_callback_failure(self, subtests) -> None:
        for failure in (
            FailedReview(124, "timed out"),
            FailedReview(130, "interrupted"),
            FailedReview(1, "incomplete"),
            RuntimeError("output callback failed"),
        ):
            with subtests.test(failure=failure):
                self.pending = self.area / f"uncertain-{len(self.calls)}.json"
                self.results = [QUOTE]
                selected = self.start()
                refreshed = ReviewQuote(deterministic_json(QUOTE))
                with attribute(review, "stream_review", Recorder(scripted([refreshed, failure]))) as invoke:
                    assert isinstance(review.resume(self.pending, self.approval(selected), output=self.output.append), UncertainReview)
                assert len(invoke.calls) == 2
                assert self.pending.with_name(self.pending.name + ".used").is_file()

    def test_environment_changes_and_missing_acknowledgment_cannot_spend(self) -> None:
        # Installed fixtures already set a config entry for hook isolation.
        # Capture a distinct starting value before testing the original edit.
        with temporary_mapping(os.environ, {"GIT_CONFIG_COUNT": "0"}):
            result = self.start()
            with temporary_mapping(os.environ, {"GIT_CONFIG_COUNT": "1"}), pytest.raises(ValueError, match="inputs changed"):
                review.resume(self.pending, self.approval(result), output=self.output.append)
            with contextlib.redirect_stderr(io.StringIO()), pytest.raises(SystemExit):
                cli.main(["--root", str(self.root), "review", "resume", str(self.pending), "--approve", result.pending_identity or ""])
        assert len(self.calls) == 1

    def test_large_included_scope_has_no_consumer_file_limit(self) -> None:
        self.results = [{**COMPLETE, "reviewedFiles": [f"file-{index}.py" for index in range(150)]}]
        result = review.start(self.root, base=None, output=self.output.append)
        assert isinstance(result, CompletedReview)
        assert "--use-credits" not in self.calls[0]

    def test_denial_without_provider_and_copied_record_rejected(self) -> None:
        result = self.start()
        copied = self.area / "copied.json"
        copied.write_bytes(self.pending.read_bytes())
        with pytest.raises(ValueError, match="moved"):
            review.resume(copied, self.approval(result), output=self.output.append)
        with attribute(review, "_provider", raises(AssertionError("denial must not launch provider"))):
            assert result.pending_identity is not None
            assert review.deny(self.pending) == ReviewDenied(result.pending_identity)
        with pytest.raises(ValueError, match="already used"):
            review.resume(self.pending, self.approval(result), output=self.output.append)
        assert len(self.calls) == 1

    def test_unknown_price_remains_quote_but_cannot_resume(self, subtests) -> None:
        for key in ("billableFilesCount", "maximumCostCents", "confirmationHeadCommitId"):
            with subtests.test(key=key):
                self.pending = self.area / f"missing-{key}.json"
                self.results = [{name: value for name, value in QUOTE.items() if name != key}]
                result = self.start()
                count = len(self.calls)
                with pytest.raises(ValueError, match="quote lacks"):
                    review.resume(self.pending, self.approval(result), output=self.output.append)
                assert len(self.calls) == count

    def test_cap_required_wrong_approval_and_record_tampering(self, subtests) -> None:
        result = self.start()
        approval = self.approval(result)
        for changes in ({"accept_unenforced_quote": False}, {"currency": "$"}, {"review_kind": "unknown"}, {"terms_source": ""}):
            with subtests.test(changes=changes), pytest.raises(ValueError):
                replace(approval, **changes)
        with pytest.raises(ValueError, match="does not match"):
            review.resume(self.pending, replace(approval, pending_identity="1" * 64), output=self.output.append)
        data = json.loads(self.pending.read_bytes())
        data["base"] = "main"
        self.pending.write_bytes(deterministic_json(data))
        with pytest.raises(ValueError, match="does not match"):
            review.resume(self.pending, approval, output=self.output.append)
        assert len(self.calls) == 1

    def test_atomic_one_use_reservation(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        result = self.start()
        pending = _review_pending.load(self.pending)

        def attempt(_: int) -> bool:
            try:
                _review_pending.consume(pending, self.approval(result))
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(attempt, range(2))) == [False, True]

    def test_selection_rejects_submodules_unmerged_and_inside_state(self, subtests) -> None:
        for field_name, value in (("stage", b"2"), ("mode", b"160000")):
            with subtests.test(attribute=field_name), attribute(self.git, field_name, value), pytest.raises(ValueError, match="merged index"):
                self.start()
        with pytest.raises(ValueError, match="outside the Git worktree"):
            review.start(self.root, base=None, pending_path=self.root / "pending.json", output=self.output.append)
        assert self.calls == []

    def test_old_provider_completion_is_not_clean(self) -> None:
        self.provider = replace(self.provider, version=Version("0.7.6"))
        self.results = [COMPLETE]
        assert isinstance(review.start(self.root, base=None, output=self.output.append), FailedReview)

    def test_cli_quote_and_denial_terminal_contract(self) -> None:
        buffer = io.BytesIO()
        with contextlib.redirect_stdout(io.TextIOWrapper(buffer, encoding="utf-8", newline="\n")) as output:
            assert cli.main(["--root", str(self.root), "review", "uncommitted", "--pending", str(self.pending)]) == 3
            output.flush()
            body = buffer.getvalue()
        terminal = json.loads(body.splitlines()[-1])
        assert terminal["status"] == "consent_required"
        assert terminal["currency"] is None
        assert terminal["review_kind"] is None
        assert not terminal["server_enforced_cap"]
        with contextlib.redirect_stdout(io.StringIO()) as denied:
            assert cli.main(["--root", str(self.root), "review", "deny", str(self.pending)]) == 4
        assert json.loads(denied.getvalue())["status"] == "denied"

    def test_cli_explicit_scoped_resume(self) -> None:
        result = self.start()
        self.results = [QUOTE, COMPLETE]
        buffer = io.BytesIO()
        with contextlib.redirect_stdout(io.TextIOWrapper(buffer, encoding="utf-8", newline="\n")) as output:
            status = cli.main(
                [
                    "--root",
                    str(self.root),
                    "review",
                    "resume",
                    str(self.pending),
                    "--approve",
                    result.pending_identity or "",
                    "--currency",
                    "USD",
                    "--review-kind",
                    "incremental",
                    "--terms-source",
                    "synthetic confirmed terms",
                    "--accept-unenforced-quote",
                ]
            )
            output.flush()
            body = buffer.getvalue()
        assert status == 0
        assert json.loads(body.splitlines()[-1])["status"] == "completed"
        assert self.calls[-1] == [*self.calls[0], "--use-credits"]

    def test_cli_relative_pending_paths_use_root_for_start_deny_and_resume(self) -> None:
        caller = self.area / "caller" / "nested"
        caller.mkdir(parents=True)
        unexpected = caller.parent / self.pending.name
        with contextlib.chdir(caller), io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="\n") as output, contextlib.redirect_stdout(output):
            arguments = ["--root", str(self.root), "review"]
            pending = "../pending.json"
            assert cli.main([*arguments, "uncommitted", "--pending", pending]) == 3
            assert self.pending.is_file()
            assert not unexpected.exists()
            assert cli.main([*arguments, "deny", pending]) == 4
            assert json.loads(self.pending.with_name("pending.json.used").read_bytes())["action"] == "denied"
            self.pending = self.area / "resume.json"
            self.results = [QUOTE]
            assert cli.main([*arguments, "uncommitted", "--pending", "../resume.json"]) == 3
            selected = _review_pending.load(self.pending)
            self.results = [QUOTE, COMPLETE]
            assert (
                cli.main(
                    [
                        *arguments,
                        "resume",
                        "../resume.json",
                        "--approve",
                        selected.identity,
                        "--currency",
                        "USD",
                        "--review-kind",
                        "incremental",
                        "--terms-source",
                        "synthetic confirmed terms",
                        "--accept-unenforced-quote",
                    ]
                )
                == 0
            )
            assert not (caller.parent / "resume.json").exists()

    def test_text_only_cli_capture_preserves_split_multibyte_provider_records(self) -> None:
        message = '{"type":"status","message":"café"}\n'.encode()

        def stream(*args, output, **kwargs):
            for value in message:
                output(bytes([value]))
            return CompletedReview(findings=0, reviewed_files=())

        with attribute(review, "stream_review", stream), contextlib.redirect_stdout(io.StringIO()) as output:
            assert cli.main(["--root", str(self.root), "review", "uncommitted"]) == 0
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        assert records[0]["message"] == "café"
        assert records[1]["status"] == "completed"

    def test_exit_one_preserves_findings_and_oversized_file(self) -> None:
        path = "docs/history/runs/initial/run.json"
        self.findings = [{"type": "finding", "title": name, "fileName": "code.py"} for name in ("first finding", "second finding")]
        self.results = [
            {
                **COMPLETE,
                "findings": 2,
                "outcome": "completed_with_warnings",
                "unreviewedFileCount": 1,
                "unreviewedFiles": [{"fileName": path, "reason": "diff_too_large"}],
            }
        ]
        self.exit_code = 1
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as errors:
            assert cli.main(["--root", str(self.root), "review", "branch", "--base", "main"]) == 1
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        assert [record for record in records if record["type"] == "finding"] == self.findings
        result = records[-1]
        assert (result["type"], result["status"], result["findings"], result["unreviewed_file_count"]) == ("rrt_review_result", "incomplete", 2, 1)
        assert result["unreviewed_files"] == [{"path": path, "reason": "diff_too_large"}]
        for detail in (path, "diff_too_large", "2 findings", "skipped 1 file", "Reduce the oversized file diff"):
            assert detail in errors.getvalue()
        assert len(self.calls) == 1

    def test_paid_partial_review_retains_coverage_and_requires_reconciliation(self) -> None:
        selected = self.start()
        self.results = [QUOTE, {**COMPLETE, "unreviewedFileCount": 2, "unreviewedFiles": [{"fileName": "large.py", "reason": "diff_too_large"}]}]
        self.exit_code = 1
        result = review.resume(self.pending, self.approval(selected), output=self.output.append)
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as errors:
            assert review.report(result) == 5
        record = json.loads(output.getvalue())
        assert (record["status"], record["findings"], record["unreviewed_file_count"]) == ("uncertain", 0, 2)
        assert record["unreviewed_files"] == [{"path": "large.py", "reason": "diff_too_large"}]
        assert "large.py" in errors.getvalue()
        assert "reconcile CodeRabbit usage" in errors.getvalue()
        assert len(self.calls) == 3

    def test_lowercase_filename_in_provider_warning(self) -> None:
        path = "docs/performance/runs/runs/d07027f4d34144015cbb9d2b5f9f97e82469e6ee9220755737dd6198b9bf05fa/run.json"
        self.findings = [{"type": "finding", "title": "Check the interpretation", "fileName": "report.md"}]
        self.results = [
            {
                "type": "complete",
                "status": "review_completed",
                "findings": 1,
                "outcome": "completed_with_warnings",
                "message": "Review completed with warnings",
                "unreviewedFileCount": 1,
                "unreviewedFiles": [{"filename": path, "reason": "diff_too_large"}],
            }
        ]
        self.exit_code = 1
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as errors:
            assert cli.main(["--root", str(self.root), "review", "branch", "--base", "main"]) == 1
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        assert self.findings[0] in records
        details = records[-1]
        assert (details["status"], details["findings"], details["unreviewed_file_count"]) == ("incomplete", 1, 1)
        assert details["unreviewed_files"] == [{"path": path, "reason": "diff_too_large"}]
        for detail in ("1 finding and skipped 1 file", path, "diff_too_large"):
            assert detail in errors.getvalue()

    def test_unterminated_provider_records_remain_separate_during_resume(self) -> None:
        selected = self.start()
        self.final_newline = False
        self.results = [QUOTE, COMPLETE]
        buffer = io.BytesIO()
        with contextlib.redirect_stdout(io.TextIOWrapper(buffer, encoding="utf-16", newline="\r\n")) as output:
            result = review.resume(self.pending, self.approval(selected))
            assert review.report(result) == 0
            output.flush()
            records = [json.loads(line) for line in buffer.getvalue().splitlines()]
        assert [record["type"] for record in records] == ["status", "action_required", "status", "complete", "rrt_review_result"]
        assert records[-1]["status"] == "completed"

    @pytest.mark.skipif(os.name == "nt", reason="Windows names exclude line breaks")
    def test_checkout_with_trailing_newline_preserves_native_path(self) -> None:
        moved = self.root.with_name("consumer\n")
        self.root.rename(moved)
        self.root = moved
        self.git.root = moved
        result = self.start()
        assert result.repository == str(moved)

    def test_explicit_base_tolerates_provider_saved_preference(self) -> None:
        def remember_base(chunk: bytes) -> None:
            self.git.config = b"local\0file:.git/config\0coderabbit.basebranch\nmain\0"

        self.git.config = b"local\0file:.git/config\0coderabbit.basebranch\nold-base\0"
        result = review.start(self.root, base="main", pending_path=self.pending, output=remember_base)
        assert isinstance(result, ConsentRequired)
        self.results = [QUOTE, COMPLETE]
        assert isinstance(review.resume(self.pending, self.approval(result), output=self.output.append), CompletedReview)
        assert len(self.calls) == 3

    def test_implicit_base_preference_remains_bound(self) -> None:
        result = self.start()
        self.git.config += b"local\0file:.git/config\0coderabbit.basebranch\nchanged\0"
        with pytest.raises(ValueError, match="inputs changed"):
            review.resume(self.pending, self.approval(result), output=self.output.append)
        assert len(self.calls) == 1

    def test_failed_pending_write_releases_default_directory_and_allows_retry(self) -> None:
        with attribute(tempfile, "gettempdir", returns(str(self.area))), attribute(os, "fsync", raises(OSError("pending sync failed"))):
            with pytest.raises(OSError, match="pending sync failed"):
                review.start(self.root, base=None, output=self.output.append)
        assert list(self.area.glob("rrt-pending-review-*")) == []
        self.results = [QUOTE]
        pending = self.start()
        assert _review_pending.load(self.pending).identity == pending.pending_identity

    def test_default_pending_rejects_checkout_temp_without_creating_state(self) -> None:
        with attribute(tempfile, "gettempdir", returns(str(self.root))), attribute(tempfile, "mkdtemp", Recorder(tempfile.mkdtemp)) as create:
            with pytest.raises(ValueError, match="outside the Git worktree"):
                _review_pending.destination(None, self.root)
        assert not create.calls

    def test_checkout_temp_stops_before_provider_even_with_explicit_pending(self) -> None:
        # The provider stdout spool must also remain outside its input inventory.
        with attribute(tempfile, "gettempdir", returns(str(self.root))), pytest.raises(ValueError, match="outside the Git worktree"):
            self.start()
        assert self.calls == []

    def test_pending_record_round_trips_native_path_surrogates(self) -> None:
        # Exercise the on-disk format even when the host cannot create this name.
        native_name = "native-\udcff"
        path, root = self.area / native_name / "pending.json", self.root / native_name
        identity = _review_identity.ReviewIdentity(root, "f" * 64, SHA, None, 1)
        with attribute(_review_pending, "_create", Recorder()) as create:
            saved = _review_pending.save(path, root=root, base=None, observed=identity, quote=ReviewQuote(deterministic_json(QUOTE)))
        payload = create.calls[-1].args[1]
        restored = _review_pending._parse_record(payload, path)
        assert (restored.path, restored.root, restored.worktree) == (path, root, identity.worktree)
        assert restored.identity == saved.pending_identity
        assert restored.quote == saved.quote
        assert saved.repository == str(root)

    def test_pending_record_rejects_malformed_provider_terms(self, subtests) -> None:
        self.start()
        original = self.pending.read_bytes()
        term = b'"promotionTerms": "synthetic fixture only"'
        assert term in original
        for replacement in (rb'"promotionTerms": "\udcff"', b'"promotionTerms": NaN', term + b", " + term):
            with subtests.test(replacement=replacement):
                self.pending.write_bytes(original.replace(term, replacement))
                with pytest.raises(ValueError):
                    _review_pending.load(self.pending)

    def test_pending_serialized_size_is_checked_before_publication(self) -> None:
        identity = _review_identity.ReviewIdentity(self.root, "f" * 64, SHA, None, 1)
        quote = ReviewQuote(deterministic_json(QUOTE | {"promotionTerms": "é" * 400_000}))
        with pytest.raises(ValueError, match="pending review.*byte limit"):
            _review_pending.save(self.pending, root=self.root, base=None, observed=identity, quote=quote)
        assert not self.pending.exists()
        quote = ReviewQuote(deterministic_json(QUOTE | {"promotionTerms": "é" * 300_000}))
        saved = _review_pending.save(self.pending, root=self.root, base=None, observed=identity, quote=quote)
        assert _review_pending.load(self.pending).quote == quote
        assert saved.pending_identity is not None
        assert review.deny(self.pending) == ReviewDenied(saved.pending_identity)

    def test_pending_and_temporary_storage_reject_filesystem_aliases(self) -> None:
        alias = self.area / "alias"
        parent = alias / "nested"
        parent.mkdir(parents=True)
        original = Path.samefile

        def samefile(path: Path, other: Path) -> bool:
            return (path == alias and other == self.root) or original(path, other)

        # An identity model exercises the guard even on case-sensitive hosts.
        with attribute(Path, "samefile", samefile):
            with pytest.raises(ValueError, match="outside the Git worktree"):
                _review_pending.destination(parent / "pending.json", self.root)
            with attribute(tempfile, "gettempdir", returns(str(parent))), pytest.raises(ValueError, match="outside the Git worktree"):
                self.start()
        assert self.calls == []
        assert not (parent / "pending.json").exists()

    def test_native_case_alias_cannot_store_review_state(self) -> None:
        alias = self.root.with_name(self.root.name.upper())
        if not alias.exists() or not alias.samefile(self.root):
            pytest.skip("native filesystem is case-sensitive")
        with pytest.raises(ValueError, match="outside the Git worktree"):
            _review_pending.destination(alias / "pending.json", self.root)
        with attribute(tempfile, "gettempdir", returns(str(alias))), pytest.raises(ValueError, match="outside the Git worktree"):
            self.start()
        assert self.calls == []

    def test_windows_case_only_staged_rename(self) -> None:
        self.git.tree_paths.append(b"Name.py")
        self.git.tracked.append(b"name.py")
        (self.root / "name.py").write_bytes(b"renamed\r\n")
        observe = _review_identity.observe_paths

        def windows_inventory(root, paths):
            return replace(observe(root, paths), policy=NativePathPolicy.WINDOWS)

        with attribute(_review_identity, "observe_paths", windows_inventory):
            selected = self.start()
            self.results = [QUOTE, COMPLETE]
            assert isinstance(review.resume(self.pending, self.approval(selected), output=self.output.append), CompletedReview)
            self.git.tree_paths.remove(b"Name.py")
            self.git.tree_paths.append(b"name.py")
            self.results = [QUOTE]
            self.pending = self.area / "changed-head-spelling.json"
            assert selected.content_identity != self.start().content_identity

    @pytest.mark.skipif(os.name == "nt", reason="Windows path policy requires UTF-8")
    def test_non_utf8_checkout_quote_and_resume_when_supported(self) -> None:
        moved = self.root.with_name(os.fsdecode(b"consumer-\xff"))
        try:
            self.root.rename(moved)
        except OSError as error:
            if sys.platform == "darwin" and error.errno in {errno.EILSEQ, errno.ENOTSUP}:
                pytest.skip("native filesystem rejects non-UTF-8 names")
            raise
        self.root = self.git.root = moved
        result = self.start()
        assert result.repository == str(moved)
        self.results = [QUOTE, COMPLETE]
        assert isinstance(review.resume(self.pending, self.approval(result), output=self.output.append), CompletedReview)

    def test_staged_file_directory_replacements_preserve_deleted_identity(self, subtests) -> None:
        for old, new in ((b"file-to-directory", b"file-to-directory/child"), (b"directory-to-file/child", b"directory-to-file")):
            with subtests.test(old=old), contextlib.ExitStack() as scope:
                scope.enter_context(attribute(self.git, "tree_paths", [*self.git.tree_paths, old]))
                scope.enter_context(attribute(self.git, "tracked", [*self.git.tracked, new]))
                leaf = self.root / os.fsdecode(new)
                leaf.parent.mkdir(parents=True, exist_ok=True)
                leaf.write_bytes(b"replacement\r\n")
                self.pending = self.area / (os.fsdecode(old).replace("/", "-") + ".json")
                self.results = [QUOTE]
                with attribute(_review_identity, "fingerprint_paths", Recorder(_review_identity.fingerprint_paths)) as fingerprint:
                    result = self.start()
                inventory = fingerprint.calls[-1].args[0]
                values = {item.name: item.value for item in inventory.observations}
                assert values[old] == MissingPath()
                assert values[new] == RegularFile(b"replacement\r\n", False)
                self.results = [QUOTE, COMPLETE]
                assert isinstance(review.resume(self.pending, self.approval(result), output=self.output.append), CompletedReview)

    def test_native_fixture_discards_inherited_git_overrides(self) -> None:
        overrides = {
            name: "outside-fixture"
            for name in (
                "GIT_DIR",
                "GIT_WORK_TREE",
                "GIT_COMMON_DIR",
                "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_CONFIG",
                "GIT_CONFIG_SYSTEM",
                "GIT_CONFIG_PARAMETERS",
                "GIT_CONFIG_COUNT",
                "GIT_CONFIG_KEY_0",
                "GIT_CONFIG_VALUE_0",
                "GIT_TEMPLATE_DIR",
            )
        }
        with temporary_mapping(os.environ, overrides):
            environment = fixture_git_environment()
        assert not set(overrides) & environment.keys()
        assert environment["GIT_CONFIG_NOSYSTEM"] == "1"
        assert environment["GIT_CONFIG_GLOBAL"] == os.devnull
        assert environment.get("PATH") == os.environ.get("PATH")


class TestAgentEvents:
    def test_oversized_blank_line_is_bounded(self) -> None:
        with pytest.raises(ValueError, match="byte limit"):
            AgentEvents().feed(b" " * (1024 * 1024 + 1) + b"\n")

    def test_quote_does_not_mask_abnormal_process_exit(self, subtests) -> None:
        for code, expected in ((9, 9), (-15, 143)):
            with subtests.test(code=code):
                parser = AgentEvents()
                parser.feed(event(QUOTE))
                result = parser.finish(code)
                assert isinstance(result, FailedReview)
                assert result.exit_code == expected
        for code in (0, 1):
            parser = AgentEvents()
            parser.feed(event(QUOTE))
            assert isinstance(parser.finish(code), ReviewQuote)

    def test_split_unicode_crlf_and_final_fragment(self) -> None:
        parser = AgentEvents()
        payload = event({"type": "finding", "comment": "café", "codegenInstructions": "untrusted commands"}) + event(COMPLETE).rstrip(b"\r\n")
        for byte in payload:
            parser.feed(bytes([byte]))
        assert parser.finish(0) == CompletedReview(0, ("café.py",))

    def test_incomplete_error_missing_and_malformed_are_not_clean(self, subtests) -> None:
        for value in (
            {**COMPLETE, "outcome": "failed"},
            {**COMPLETE, "outcome": []},
            {**COMPLETE, "status": {}},
            {**COMPLETE, "unreviewedFileCount": 1},
            {**COMPLETE, "unreviewedFiles": [{"fileName": "uncovered.py", "reason": "diff_too_large"}]},
            {**COMPLETE, "unreviewedFileCount": 1, "unreviewedFiles": [42]},
            {**COMPLETE, "findings": True},
            {"type": "error"},
            {"type": "status"},
        ):
            with subtests.test(value=value):
                parser = AgentEvents()
                parser.feed(event(value))
                assert isinstance(parser.finish(0), FailedReview)
        for payload in (b"not JSON\n", b'{"type":"complete","type":"error"}\n', b"x" * (1024 * 1024 + 1)):
            with subtests.test(prefix=payload[:30]), pytest.raises(ValueError):
                AgentEvents().feed(payload)

    def test_reused_skipped_warning_and_nonzero_outcomes(self, subtests) -> None:
        for changes in (
            {"reused": True},
            {"status": "review_skipped", "reviewedFiles": []},
            {"outcome": "completed_with_warnings"},
            {"persistence": {"status": "failed"}},
        ):
            with subtests.test(changes=changes):
                parser = AgentEvents()
                parser.feed(event({**COMPLETE, **changes}))
                assert isinstance(parser.finish(0), CompletedReview)
        for status, expected in ((9, 9), (-15, 143)):
            parser = AgentEvents()
            parser.feed(event(COMPLETE))
            failed = parser.finish(status)
            assert isinstance(failed, FailedReview)
            assert failed.exit_code == expected

    def test_malformed_completion_is_not_reported_as_valid_partial_coverage(self, subtests) -> None:
        for invalid in ({"reviewedFiles": "source.py"}, {"reused": "false"}):
            parser = AgentEvents()
            parser.feed(event({**COMPLETE, "unreviewedFileCount": 1, **invalid}))
            result = parser.finish(1)
            with subtests.test(invalid=invalid):
                assert isinstance(result, FailedReview)
                assert not isinstance(result, IncompleteReview)

    def test_conflicting_terminal_events_and_invalid_quote(self, subtests) -> None:
        parser = AgentEvents()
        parser.feed(event(QUOTE))
        with pytest.raises(ValueError, match="conflicting"):
            parser.feed(event(COMPLETE))
        for key, value in (("billableFilesCount", True), ("maximumCostCents", -1), ("confirmationHeadCommitId", "unknown"), ("action", "execute_shell")):
            with subtests.test(key=key), pytest.raises(ValueError):
                ReviewQuote(deterministic_json({**QUOTE, key: value})).terms()

    def test_descendant_stdout_handle_preserves_review_result_and_eventual_cleanup(self, subtests) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            spools = root / "spools"
            spools.mkdir()
            ready, release, closed = (root / name for name in ("ready", "release", "closed"))
            heartbeat = event({"type": "heartbeat"})
            descendant = (
                "import os,pathlib,time\n"
                f"pathlib.Path({str(ready)!r}).touch()\n"
                "deadline=time.monotonic()+20\n"
                f"while not pathlib.Path({str(release)!r}).exists() and time.monotonic()<deadline: time.sleep(0.01)\n"
                "os.close(1)\n"
                f"pathlib.Path({str(closed)!r}).touch()\n"
            )
            for mode in ("completed", "timeout", "interrupted"):
                with subtests.test(mode=mode):
                    for signal in (ready, release, closed):
                        signal.unlink(missing_ok=True)
                    expected_output = heartbeat + (event(COMPLETE) if mode == "completed" else b"")
                    child = (
                        "import pathlib,subprocess,sys,tempfile,time\n"
                        f"subprocess.Popen([sys.executable,'-I','-c',{descendant!r}],cwd=tempfile.gettempdir(),stdin=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n"
                        f"while not pathlib.Path({str(ready)!r}).exists(): time.sleep(0.01)\n"
                        f"sys.stdout.buffer.write({expected_output!r}); sys.stdout.buffer.flush()\n" + ("" if mode == "completed" else "time.sleep(30)\n")
                    )
                    body = (
                        "import os,pathlib,sys,tempfile,time\n"
                        "from research_repo_tools._review_stream import stream_review\n"
                        "from research_repo_tools.review_protocol import CompletedReview,FailedReview\n"
                        f"tempfile.tempdir={str(spools)!r}\n"
                        "chunks=[]\n"
                        "def output(chunk):\n"
                        " chunks.append(chunk)\n"
                        f" if {mode == 'interrupted'!r}: raise KeyboardInterrupt\n"
                        "try:\n"
                        " python=pathlib.Path(getattr(sys,'_base_executable',sys.executable))\n"
                        f" result=stream_review(python,['-I','-c',{child!r}],cwd=pathlib.Path({str(root)!r}),env=dict(os.environ),output=output,timeout=2)\n"
                        + (
                            " assert isinstance(result,CompletedReview), result\n"
                            if mode == "completed"
                            else f" assert isinstance(result,FailedReview) and result.exit_code=={124 if mode == 'timeout' else 130}, result\n"
                        )
                        + f" assert pathlib.Path({str(ready)!r}).exists()\n"
                        f" assert not pathlib.Path({str(closed)!r}).exists()\n"
                        " sys.stdout.buffer.write(b''.join(chunks))\n"
                        "finally:\n"
                        f" pathlib.Path({str(release)!r}).touch()\n"
                        " deadline=time.monotonic()+8\n"
                        f" while not pathlib.Path({str(closed)!r}).exists() and time.monotonic()<deadline: time.sleep(0.01)\n"
                        f" assert pathlib.Path({str(closed)!r}).exists(), 'descendant did not close stdout'\n"
                        f" while any(pathlib.Path({str(spools)!r}).iterdir()) and time.monotonic()<deadline: time.sleep(0.01)\n"
                    )
                    result = subprocess.run([sys.executable, "-I", "-c", body], capture_output=True, timeout=15)
                    assert result.returncode == 0, result.stderr
                    assert result.stdout == expected_output
                    assert list(spools.iterdir()) == []

    def test_timeout_and_interrupt_cleanup_real_child(self, resources) -> None:
        children: list[subprocess.Popen[bytes] | subprocess.Popen[str]] = []
        popen = subprocess.Popen

        def launch(*args, **kwargs):
            child = popen(*args, **kwargs)
            children.append(child)
            return child

        resources.enter_context(substitute("research_repo_tools._review_stream.subprocess.Popen", launch))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "child.py"
            script.write_text('import os,time\nprint(\'{"type":"heartbeat","pid":%d}\' % os.getpid(), flush=True)\ntime.sleep(60)\n', newline="\n")
            # Windows venv Python is a launcher with a second process. This
            # contract limits the direct child; run the stdlib-only workload
            # in the base interpreter, as the command-timing consumers do.
            python = Path(getattr(sys, "_base_executable", sys.executable))
            output: list[bytes] = []
            result = stream_review(python, [str(script)], cwd=root, env=dict(os.environ), output=output.append, timeout=1)
            assert result == FailedReview(124, "CodeRabbit timed out; review is unavailable")
            assert b'"heartbeat"' in b"".join(output)
            assert json.loads(b"".join(output))["pid"] == children[-1].pid
            assert children[-1].poll() is not None

            interrupted_output = bytearray()

            def interrupt(chunk: bytes) -> None:
                interrupted_output.extend(chunk)
                if b"\n" in interrupted_output:
                    assert json.loads(interrupted_output)["pid"] == children[-1].pid
                    raise KeyboardInterrupt

            result = stream_review(python, [str(script)], cwd=root, env=dict(os.environ), output=interrupt, timeout=10)
            assert result == FailedReview(130, "CodeRabbit review interrupted")
            assert children[-1].poll() is not None


@pytest.mark.skipif(os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1", reason="disposable Git fixture mutations disabled")
class TestNativeGitReviewIdentity:
    def test_release_review_worktree_excludes_only_the_verified_payload(self, resources) -> None:
        area = Path(resources.enter_context(tempfile.TemporaryDirectory())).resolve()
        root, scoped = area / "release", area / "review"
        root.mkdir()
        environment = fixture_git_environment()

        def git(cwd: Path, *args: str) -> bytes:
            return process.run_git_bytes(["-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args], cwd=cwd, env=environment).stdout

        git(root, "init", "--template=", "-b", "main")
        git(root, "commit", "--allow-empty", "-m", "Base")
        git(root, "switch", "-c", "release/fixture")
        archive = "docs/performance/runs"
        raw = f"{archive}/runs/{'a' * 64}/run.json"
        sibling = f"{archive}/runs/{'a' * 64}/report.md"
        (root / raw).parent.mkdir(parents=True)
        payload = b'{"samples":[' + b"1.0, " * 490_000 + b"2.0]}\n"
        (root / raw).write_bytes(payload)
        (root / sibling).write_bytes(b"# Absolute timings\n")
        git(root, "add", ".")
        git(root, "commit", "-m", "Add raw samples and their interpretation")
        prepared = git(root, "rev-parse", "HEAD").decode("ascii").strip()
        git(root, "worktree", "add", "--detach", str(scoped), "main")
        git(scoped, "restore", f"--source={prepared}", "--staged", "--worktree", "--", ":/")
        git(scoped, "--literal-pathspecs", "restore", "--source=HEAD", "--staged", "--worktree", "--", raw)
        git(scoped, "diff", "--cached", "--quiet", prepared, "--", ".", f":(top,exclude,literal){raw}")
        git(scoped, "--literal-pathspecs", "diff", "--cached", "--quiet", "main", "--", raw)
        assert git(scoped, "diff", "--name-only", "-z", "main") == sibling.encode() + b"\0"
        assert not (scoped / raw).exists()
        assert (root / raw).read_bytes() == payload
        parser = AgentEvents()
        parser.feed(event({**COMPLETE, "reviewedFiles": [], "unreviewedFileCount": 1, "unreviewedFiles": [{"filename": sibling, "reason": "diff_too_large"}]}))
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            incomplete = parser.finish(1)
            assert isinstance(incomplete, IncompleteReview)
            assert review.report(incomplete) == 1
        assert json.loads(output.getvalue())["unreviewed_files"] == [{"path": sibling, "reason": "diff_too_large"}]

    def test_staged_file_directory_replacements(self) -> None:
        with tempfile.TemporaryDirectory(prefix="native replacements café ") as directory:
            root = Path(directory).resolve()
            environment = fixture_git_environment()
            for name in ("AGENTS.md", ".coderabbit.yaml", "file-to-directory", "directory-to-file/child"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"original\n")
            for args in (
                ["init", "--initial-branch=main"],
                ["-c", "core.autocrlf=false", "add", "."],
                ["-c", "commit.gpgsign=false", "commit", "-m", "fixture"],
            ):
                process.run_git_bytes(args, cwd=root, env=environment)
            (root / "file-to-directory").unlink()
            (root / "file-to-directory").mkdir()
            first = root / "file-to-directory/child"
            first.write_bytes(b"first replacement\r\n")
            (root / "directory-to-file/child").unlink()
            (root / "directory-to-file").rmdir()
            second = root / "directory-to-file"
            second.write_bytes(b"second replacement\r\n")
            process.run_git_bytes(["-c", "core.autocrlf=false", "add", "-A"], cwd=root, env=environment)
            instructions = [str(root / "AGENTS.md"), str(root / ".coderabbit.yaml")]
            index = root / ".git/index"
            staged_index = index.read_bytes()
            observed = _review_identity.capture(root, "main", instructions, provider="fixture", env=environment)
            assert observed.selected_paths == 6  # Four current paths plus two HEAD-only deletions.
            first.write_bytes(b"changed first replacement\n")
            changed = _review_identity.capture(root, "main", instructions, provider="fixture", env=environment)
            assert observed.digest != changed.digest
            second.write_bytes(b"changed second replacement\n")
            assert changed.digest != _review_identity.capture(root, "main", instructions, provider="fixture", env=environment).digest
            assert index.read_bytes() == staged_index

    def test_real_git_selection_index_and_worktree_bytes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="native review café ") as directory:
            root = Path(directory).resolve()
            environment = fixture_git_environment()
            for name, payload in (("AGENTS.md", b"instructions\n"), (".coderabbit.yaml", b"reviews: {}\n"), ("café file.txt", b"original\r\n")):
                (root / name).write_bytes(payload)
            for args in (
                ["init", "--initial-branch=main"],
                ["-c", "core.autocrlf=false", "add", "."],
                ["-c", "commit.gpgsign=false", "commit", "-m", "fixture"],
            ):
                process.run_git_bytes(args, cwd=root, env=environment)
            instructions = [str(root / "AGENTS.md"), str(root / ".coderabbit.yaml")]
            index = root / ".git" / "index"
            original_index = index.read_bytes()
            first = _review_identity.capture(root, "main", instructions, provider="fixture", env=environment)
            assert index.read_bytes() == original_index
            (root / "café file.txt").write_bytes(b"changed unstaged\r\n")
            dirty = _review_identity.capture(root, "main", instructions, provider="fixture", env=environment)
            assert first.digest != dirty.digest
            assert index.read_bytes() == original_index
            process.run_git_bytes(["-c", "core.autocrlf=false", "add", "."], cwd=root, env=environment)
            staged_index = index.read_bytes()
            staged = _review_identity.capture(root, "main", instructions, provider="fixture", env=environment)
            assert staged.digest != dirty.digest
            assert index.read_bytes() == staged_index
            (root / "untracked café.txt").write_bytes(b"new\0bytes\n")
            untracked = _review_identity.capture(root, "main", instructions, provider="fixture", env=environment)
            assert untracked.digest != staged.digest
            assert index.read_bytes() == staged_index
