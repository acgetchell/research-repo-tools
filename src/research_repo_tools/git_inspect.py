"""Fixed Git inspection queries that leave the selected index bytes unchanged.

Git attributes and clean filters still apply. This is an inspection contract for
trusted repositories and executables, not a sandbox for arbitrary Git execution.
"""

import hashlib
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path

from research_repo_tools.process import DEFAULT_COMMAND_TIMEOUT_SECONDS, run_git_bytes

__all__ = ["git_diff_paths_bytes", "git_status_bytes"]

_PATHSPEC_ENVIRONMENT = frozenset({"GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"})
_GIT_REPOSITORY_ENV = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_DIR",
        "GIT_GRAFT_FILE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_NAMESPACE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_PREFIX",
        "GIT_QUARANTINE_PATH",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_WORK_TREE",
    }
)
_OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _paths(paths: Sequence[str]) -> list[str]:
    if not isinstance(paths, Sequence) or isinstance(paths, (str, bytes)) or any(not isinstance(path, str) for path in paths):  # ty: ignore[redundant-condition-strict]  Protect untyped callers before launching Git.
        raise TypeError("paths must be a sequence of strings")
    if any(not path or "\0" in path for path in paths):
        raise ValueError("paths must be nonempty and contain no NUL; use '.' for the current directory")
    return ["--", *paths]


def _inspect(
    arguments: Sequence[str], *, cwd: Path | None, env: Mapping[str, str] | None, timeout: float, allow_one: bool = False, input: bytes = b""
) -> subprocess.CompletedProcess[bytes]:
    # A replacement mapping stays a replacement. Never modify the caller's
    # mapping or os.environ. Git's pathspec environment switches can conflict
    # with --literal-pathspecs, so remove them even when explicitly supplied.
    environment = dict(os.environ if env is None else env)
    for key in tuple(environment):
        if (key.upper() if os.name == "nt" else key) in _PATHSPEC_ENVIRONMENT:
            del environment[key]
    if timeout is None:
        raise ValueError("inspection timeout must be positive and finite")
    result = run_git_bytes(
        [
            "--no-pager",
            "--no-optional-locks",
            "--literal-pathspecs",
            "-c",
            "diff.autoRefreshIndex=false",
            "-c",
            "core.fsmonitor=false",
            *arguments,
        ],
        cwd=cwd,
        env=environment,
        input=input,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0 and not (allow_one and result.returncode == 1):
        result.check_returncode()
    return result


def _resolve_commit(reference: str, read: Callable[[list[str]], bytes], *, require_annotated: bool = False) -> str:
    """Resolve a qualified tag, HEAD or object ID using the caller's local Git reader."""

    def object_id(args: list[str]) -> str:
        revision = read(args).decode("ascii").strip()
        if _OBJECT_ID.fullmatch(revision) is None:
            raise ValueError(f"invalid resolved revision for {reference}")
        return revision

    # rev-parse alone can fall back to a branch literally named refs/tags/<tag>.
    lookup = ["show-ref", "--verify", "--hash", reference]
    selected = object_id(lookup) if reference.startswith("refs/tags/") else reference
    # Check and peel the same object, even if the ref moves between queries.
    if require_annotated and read(["cat-file", "-t", selected]).strip() != b"tag":
        raise ValueError(f"{reference} is not an annotated tag")
    commit = object_id(["rev-parse", "--verify", f"{selected}^{{commit}}"])
    if require_annotated and object_id(lookup) != selected:
        raise ValueError(f"{reference} changed during verification")
    return commit


def _local_environment() -> dict[str, str]:
    """Bind local object and ref lookups to the requested repository."""
    env = {key: value for key, value in os.environ.items() if key.upper() not in _GIT_REPOSITORY_ENV}
    env["GIT_NO_LAZY_FETCH"] = "1"
    return env


def _local_tag_exists(root: Path, tag: str) -> bool:
    """Only a confirmed missing ref may bypass prospective tag checks."""
    result = _inspect(
        ["show-ref", "--verify", "--quiet", f"refs/tags/{tag}"],
        cwd=root,
        env=_local_environment(),
        timeout=DEFAULT_COMMAND_TIMEOUT_SECONDS,
        allow_one=True,
    )
    return result.returncode == 0


def _local_git(root: Path, *args: str, input: bytes = b"") -> bytes:
    """Read local objects without replacements, pathspec expansion or lazy fetches."""
    return _inspect(["--no-replace-objects", *args], cwd=root, env=_local_environment(), timeout=DEFAULT_COMMAND_TIMEOUT_SECONDS, input=input).stdout


def _resolve_local_commit(root: Path, reference: str) -> str:
    """Inspect a local commit without replacements or lazy fetches."""
    return _resolve_commit(reference, lambda args: _local_git(root, *args))


def _read_blobs(root: Path, oids: Iterable[bytes], read: Callable[..., bytes]) -> dict[bytes, bytes]:
    """Read each full object ID once and verify the batch framing and stored bytes."""
    objects = tuple(dict.fromkeys(oids))
    if any(_OBJECT_ID.fullmatch(oid.decode("ascii")) is None for oid in objects):
        raise ValueError("invalid Git blob object ID")
    payload = read(root, "cat-file", "--batch", input=b"".join(oid + b"\n" for oid in objects)) if objects else b""
    blobs = {}
    offset = 0
    for oid in objects:
        end = payload.index(b"\n", offset)
        actual, kind, size = payload[offset:end].split(b" ")
        length = int(size)
        start = end + 1
        data = payload[start : start + length]
        if actual != oid or kind != b"blob" or length < 0 or len(data) != length or payload[start + length : start + length + 1] != b"\n":
            raise ValueError("invalid Git blob batch response")
        digest = hashlib.new("sha1" if len(oid) == 40 else "sha256", b"blob " + str(length).encode("ascii") + b"\0" + data).hexdigest()
        if digest.encode("ascii") != oid:
            raise ValueError("source blob identity differs from resolved tree")
        blobs[oid] = data
        offset = start + length + 1
    if offset != len(payload):
        raise ValueError("unexpected Git blob batch data")
    return blobs


def git_status_bytes(
    cwd: Path | None = None, *, paths: Sequence[str] = (), env: Mapping[str, str] | None = None, timeout: float = 30
) -> subprocess.CompletedProcess[bytes]:
    """Return porcelain-v1 NUL status, including individual untracked files.

    Renames are reported as deletion/addition; paths are literal, relative to
    cwd, and output paths are repository-relative. Empty paths selects all.
    Optional index writes and filesystem-monitor hooks are disabled. env replaces
    the environment, apart from the documented inspection overrides. Nonzero
    exits raise CalledProcessError with raw diagnostics; timeout is bounded.
    See docs/process-api.md for the index guarantee and configuration limits.
    """
    return _inspect(
        ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", "--ignore-submodules=none", *_paths(paths)],
        cwd=cwd,
        env=env,
        timeout=timeout,
    )


def git_diff_paths_bytes(
    cwd: Path | None = None,
    *,
    base: str | None = None,
    cached: bool = False,
    paths: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    timeout: float = 30,
) -> subprocess.CompletedProcess[bytes]:
    """Return NUL-separated changed paths using Git's content comparison.

    Default compares index to worktree. base compares that tree to worktree;
    cached=True compares HEAD (or base) to index, including an unborn index.
    Untracked files are excluded. Renames report both paths. Output is relative
    to the repository root, including when cwd is nested. Literal paths use cwd.
    Return code is normalized to 1 for selected paths, 0 for none; fatal Git
    exits raise with raw diagnostics. External diff, textconv, automatic index
    refresh and optional index writes are disabled. Clean filters and normal Git stat-cache rules
    still apply; this is not a raw-byte hash of every worktree file.
    """
    boundary = _paths(paths)
    if base is not None and (not isinstance(base, str) or not base or "\0" in base):
        raise ValueError("base must be a nonempty revision without NUL, or None")
    if not isinstance(cached, bool):
        raise TypeError("cached must be bool")
    result = _inspect(
        [
            "diff",
            "--numstat",
            "-z",
            "--exit-code",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-relative",
            "--ignore-submodules=none",
            *(["--cached"] if cached else []),
            "--end-of-options",
            *([] if base is None else [base]),
            *boundary,
        ],
        cwd=cwd,
        env=env,
        timeout=timeout,
        allow_one=True,
    )
    # --name-only --exit-code checks contents only while external diffs are
    # enabled in Git 2.56. Disabling them loses that pass. --numstat compares
    # contents internally, omitting stat-only candidates even with --no-ext-diff.
    # With renames disabled every record is added<TAB>deleted<TAB>literal path.
    paths_out = []
    for record in result.stdout.split(b"\0"):
        if record:
            fields = record.split(b"\t", 2)
            if len(fields) != 3 or not fields[2]:
                raise ValueError("unexpected Git numstat record")
            paths_out.append(fields[2] + b"\0")
    # Git's native exit code can still be 1 for an eliminated stat-only
    # candidate. Report the content-based selection through this narrow API.
    return subprocess.CompletedProcess(result.args, int(bool(paths_out)), b"".join(paths_out), result.stderr)
