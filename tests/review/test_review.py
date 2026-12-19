"""Synthetic review contracts; no remote Git or CodeRabbit service access."""

import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest
from packaging.version import Version

from research_repo_tools import cli, process, review
from research_repo_tools._review_identity import ReviewIdentity
from research_repo_tools._review_stream import stream_review
from research_repo_tools.review_protocol import CompletedReview, FailedReview, ProviderResult
from tests.doubles import Recorder, raises, returns, scripted

SHA = "a" * 40
REAL_PROVIDER = review._provider


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "AGENTS.md").write_text("Consumer instructions\n", newline="\n")
    (tmp_path / ".coderabbit.yaml").write_text("reviews: {}\n", newline="\n")
    return tmp_path


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> tuple[Recorder, Recorder]:
    git = Recorder(lambda args, **kwargs: subprocess.CompletedProcess(args, 0, SHA + ("\trefs/heads/main\n" if "ls-remote" in args else "\n")))
    rabbit = Recorder(returns(CompletedReview(0, ())))
    monkeypatch.setattr(review, "get_safe_executable", lambda name: "/tools/coderabbit")
    monkeypatch.setattr(review, "run_git_command", git)
    monkeypatch.setattr(review, "_provider", lambda: review._Provider(Path("/tools/coderabbit"), Version("0.9.5"), "0" * 64))
    monkeypatch.setattr(review, "_observe", lambda root, base, provider, env: ReviewIdentity(root, "0" * 64, SHA, SHA if base else None, 2))
    monkeypatch.setattr(review, "stream_review", rabbit)
    return git, rabbit


def test_default_branch_verifies_remote_and_streams(root: Path, commands: tuple[Recorder, Recorder]) -> None:
    git, rabbit = commands
    assert cli.main(["--root", str(root), "review", "branch"]) == 0
    assert [call.args[0] for call in git.calls] == [
        ["--no-pager", "rev-parse", "--verify", "--end-of-options", "refs/remotes/origin/main^{commit}"],
        ["--no-pager", "ls-remote", "--exit-code", "origin", "refs/heads/main"],
    ]
    assert all(call.kwargs["cwd"] == root for call in git.calls)
    assert len(rabbit.calls) == 1
    assert rabbit.calls[-1].args == (
        Path("/tools/coderabbit"),
        ["review", "--agent", "--include-untracked", "--base=origin/main", "--config", str(root / "AGENTS.md"), str(root / ".coderabbit.yaml")],
    )
    assert rabbit.calls[-1].kwargs["cwd"] == root
    assert rabbit.calls[-1].kwargs["timeout"] is None
    assert callable(rabbit.calls[-1].kwargs["output"])


@pytest.mark.parametrize("base", ["main", "feature/$(touch-pwned);literal", "a" * 40])
def test_explicit_base_is_one_argument_and_never_queries_remote(root: Path, commands: tuple[Recorder, Recorder], base: str) -> None:
    git, rabbit = commands
    assert cli.main(["--root", str(root), "review", "branch", f"--base={base}"]) == 0
    assert len(git.calls) == 1
    assert git.calls[-1].args[0][-1] == base + "^{commit}"
    assert f"--base={base}" in rabbit.calls[-1].args[1]


def test_uncommitted_skips_base_lookup_and_accepts_yml(root: Path, commands: tuple[Recorder, Recorder]) -> None:
    (root / ".coderabbit.yaml").rename(root / ".coderabbit.yml")
    git, rabbit = commands
    assert cli.main(["--root", str(root), "review", "uncommitted"]) == 0
    assert not git.calls
    args = rabbit.calls[-1].args[1]
    assert "--uncommitted" in args and not any(arg.startswith("--base") for arg in args)
    assert str(root / ".coderabbit.yml") in args


@pytest.mark.parametrize("state", ["stale", "missing", "partial-failure", "remote-timeout", "empty", "wrong-ref", "multiple", "bad-hash"])
def test_bad_freshness_never_starts_review(root: Path, commands: tuple[Recorder, Recorder], capsys: pytest.CaptureFixture[str], state: str) -> None:
    git, rabbit = commands
    remote = SHA + "\trefs/heads/main\n"
    results: list[object] = [subprocess.CompletedProcess([], 0, SHA + "\n")]
    if state == "missing":
        results = [subprocess.CalledProcessError(128, "git")]
    else:
        remote_results: dict[str, object] = {
            "stale": subprocess.CompletedProcess([], 0, "b" * 40 + "\trefs/heads/main\n"),
            "partial-failure": subprocess.CalledProcessError(1, "git", output=remote),
            "remote-timeout": subprocess.TimeoutExpired("git", 300, output=remote),
            "empty": subprocess.CompletedProcess([], 0, ""),
            "wrong-ref": subprocess.CompletedProcess([], 0, SHA + "\trefs/heads/other\n"),
            "multiple": subprocess.CompletedProcess([], 0, remote * 2),
            "bad-hash": subprocess.CompletedProcess([], 0, "abc\trefs/heads/main\n"),
        }
        results.append(remote_results[state])
    git.action = scripted(results)
    assert cli.main(["--root", str(root), "review", "branch"]) == 1
    assert not rabbit.calls
    diagnostic = capsys.readouterr().err
    assert "git fetch origin" in diagnostic if state in {"stale", "missing"} else "Cannot verify" in diagnostic


@pytest.mark.parametrize("base", ["", "--help", "main\nother", "main branch", "main\0"])
def test_invalid_base_rejected(root: Path, commands: tuple[Recorder, Recorder], base: str) -> None:
    git, rabbit = commands
    assert cli.main(["--root", str(root), "review", "branch", f"--base={base}"]) == 1
    assert not git.calls
    assert not rabbit.calls


@pytest.mark.parametrize("state", ["agents-missing", "config-missing", "ambiguous", "directory"])
def test_instruction_errors_stop_before_commands(root: Path, commands: tuple[Recorder, Recorder], state: str) -> None:
    git, rabbit = commands
    if state == "agents-missing":
        (root / "AGENTS.md").unlink()
    elif state == "ambiguous":
        (root / ".coderabbit.yml").write_text("reviews: {}\n", newline="\n")
    else:
        (root / ".coderabbit.yaml").unlink()
        if state == "directory":
            (root / ".coderabbit.yaml").mkdir()
    assert cli.main(["--root", str(root), "review", "uncommitted"]) == 1
    assert not git.calls
    assert not rabbit.calls


def test_missing_cli_is_actionable(
    root: Path, commands: tuple[Recorder, Recorder], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = Recorder(raises(process.ExecutableNotFoundError("missing")))
    monkeypatch.setattr(review, "get_safe_executable", missing)
    monkeypatch.setattr(review, "_provider", REAL_PROVIDER)
    assert cli.main(["--root", str(root), "review", "branch"]) == 1
    assert "Install and authenticate it explicitly" in capsys.readouterr().err
    assert not commands[0].calls
    assert not commands[1].calls


@pytest.mark.parametrize("status,expected", [(0, 0), (7, 7), (-15, 143)])
def test_exit_status(root: Path, commands: tuple[Recorder, Recorder], status: int, expected: int) -> None:
    commands[1].action = returns(CompletedReview(0, ()) if status == 0 else FailedReview(status, "provider failure"))
    assert cli.main(["--root", str(root), "review", "uncommitted"]) == expected


def test_interruption(root: Path, commands: tuple[Recorder, Recorder], capsys: pytest.CaptureFixture[str]) -> None:
    commands[1].action = raises(KeyboardInterrupt())
    assert cli.main(["--root", str(root), "review", "uncommitted"]) == 130
    assert "interrupted" in capsys.readouterr().err


def test_real_child_inherits_streams_and_has_no_default_timeout(
    root: Path, commands: tuple[Recorder, Recorder], monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    script = root / "fake_coderabbit.py"
    script.write_text(
        'import sys\nprint(\'{"type":"status","message":"progress"}\', flush=True)\nprint(\'service unavailable\', file=sys.stderr)\nsys.exit(9)\n',
        newline="\n",
    )

    def child(command: Path, args: list[str], *, cwd: Path, env: Mapping[str, str], output: Callable[[bytes], None], timeout: float | None) -> ProviderResult:
        assert timeout is None
        return stream_review(Path(sys.executable), [str(script), *args], cwd=cwd, env=env, output=output, timeout=timeout)

    monkeypatch.setattr(review, "stream_review", child)
    assert cli.main(["--root", str(root), "review", "uncommitted"]) == 9
    output = capfd.readouterr()
    assert "progress" in output.out
    assert "progress" not in output.err
    assert "service unavailable" in output.err
    assert "service unavailable" not in output.out


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable stub; CLI behavior is tested on all platforms")
@pytest.mark.parametrize("template", [False, True])
@pytest.mark.parametrize(
    "recipe,expected",
    [
        (["review"], ["branch", "--base=origin/main"]),
        (["review", "topic/$(touch SHOULD_NOT_EXIST);literal"], ["branch", "--base=topic/$(touch SHOULD_NOT_EXIST);literal"]),
        (["review-uncommitted"], ["uncommitted"]),
        (["review-deny", "pending $(touch SHOULD_NOT_EXIST).json"], ["deny", "pending $(touch SHOULD_NOT_EXIST).json"]),
        (
            ["review-resume", "pending.json", "--terms-source", "confirmed $(touch SHOULD_NOT_EXIST)"],
            ["resume", "pending.json", "--terms-source", "confirmed $(touch SHOULD_NOT_EXIST)"],
        ),
    ],
)
def test_just_recipe_forwards_arguments_without_shell_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: bool, recipe: list[str], expected: list[str]
) -> None:
    import json
    import os
    import shlex

    source_root = Path(__file__).resolve().parents[2]
    source = source_root / ("src/research_repo_tools/templates/justfile" if template else "justfile")
    (tmp_path / "justfile").write_text(source.read_text(), newline="\n")
    uv = tmp_path / "uv"
    uv.write_text(
        f"""#!/bin/sh\nexec {shlex.quote(sys.executable)} -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@"\n""", encoding="utf-8", newline="\n"
    )
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    result = process.run_safe_command("just", ["--justfile", str(tmp_path / "justfile"), *recipe], cwd=tmp_path)
    args = json.loads(result.stdout)
    prefix = ["run", "--locked", *(["--group", "dev"] if template else []), "research-repo-tools", "review"]
    assert args == [*prefix, *expected]
    assert not (tmp_path / "SHOULD_NOT_EXIST").exists()


@pytest.mark.parametrize("status", [0, 1, 3, 7])
@pytest.mark.parametrize("base", [None, "main"])
def test_reviews_never_authorize_credits_or_retry(root: Path, commands: tuple[Recorder, Recorder], status: int, base: str | None) -> None:
    """Provider failures/consent exits must not become an automatic paid retry."""
    rabbit = commands[1]
    rabbit.action = returns(CompletedReview(0, ()) if status == 0 else FailedReview(status, "provider failure"))
    assert review.run(root, base=base) == status
    assert len(rabbit.calls) == 1
    assert "--use-credits" not in rabbit.calls[-1].args[1]
    assert "--fresh" not in rabbit.calls[-1].args[1]
    assert "--gate" not in rabbit.calls[-1].args[1]
