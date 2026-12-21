"""Tracked and nonignored input selection and bounded argument-vector batches."""

import os
import stat
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath

from research_repo_tools.files import _entry_stat, _validate_distinct_paths
from research_repo_tools.process import _positive_timeout, resolve_executable, run_command_live, run_git_bytes
from research_repo_tools.publication import _path

__all__ = ["argument_batches", "run_selected", "select_files"]


def _patterns(values: Iterable[str]) -> tuple[str, ...]:
    """Capture a pattern input once so validation and selection use the same values."""
    if isinstance(values, (str, bytes)):
        raise ValueError("file patterns must be nonempty strings without NUL")
    patterns = tuple(values)
    if any(not isinstance(item, str) or not item or "\0" in item for item in patterns):  # ty: ignore[redundant-condition-strict]  Check untyped callers.
        raise ValueError("file patterns must be nonempty strings without NUL")
    return patterns


def select_files(root: Path, *, include: Iterable[str] = (), exclude: Iterable[str] = (), env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Select existing regular tracked and nonignored untracked files, sorted.

    Includes use Git pathspec syntax; exclusions use case-sensitive POSIX globs.
    Deleted files are omitted. Links (including parent links), special files,
    unsafe portable names, and aliases fail. Git failures never become an empty
    selection. env optionally replaces the Git subprocess environment. NUL transport preserves whitespace and newlines in Git output,
    although control characters in portable input names are rejected.
    """
    root = root.resolve(strict=True)
    include, exclude = _patterns(include), _patterns(exclude)
    result = run_git_bytes(["--no-pager", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", *include], cwd=root, env=env)
    if result.stdout and not result.stdout.endswith(b"\0"):
        raise ValueError("Git file inventory is not NUL terminated")
    selected = []
    for name in sorted({os.fsdecode(value) for value in result.stdout.split(b"\0") if value}):
        if any(PurePosixPath(name).full_match(pattern) for pattern in exclude):
            continue
        path = _path(root, name)
        try:
            entry = _entry_stat(path)
        except NotADirectoryError:
            # Git can still list a deleted child after a file replaces its parent.
            continue
        if entry is None:
            continue
        if not stat.S_ISREG(entry.st_mode):
            raise ValueError(f"selected input is not a regular file: {name}")
        selected.append(name)
    _validate_distinct_paths(tuple(root / name for name in selected))
    return tuple(selected)


def _argument_sizes(args: Sequence[str]) -> tuple[int, int]:
    # Bound both Windows' UTF-16 command line (including quoting) and POSIX's
    # encoded argument bytes. Leave room for the environment and launcher.
    windows = len(subprocess.list2cmdline(args).encode("utf-16-le")) // 2 + 1
    return windows, sum(len(os.fsencode(arg)) + 1 for arg in args)


def _command_vector(command: Iterable[str]) -> tuple[str, ...]:
    """Capture an argument vector without treating a scalar command name as its arguments."""
    if isinstance(command, (str, bytes)):
        raise ValueError("command must be a nonempty argument vector without NUL")
    return tuple(command)


def argument_batches(command: Iterable[str], files: Iterable[str], *, batch_size: int = 100, argument_limit: int = 24000) -> tuple[tuple[str, ...], ...]:
    """Append whole file arguments without shell quoting or splitting names.

    Validate all batches before execution. Empty input produces no invocation;
    an individual oversized argument fails instead of relying on platform limits.
    """
    command = _command_vector(command)
    if not command or any(not isinstance(arg, str) or "\0" in arg for arg in command):  # ty: ignore[redundant-condition-strict]  Check untyped callers.
        raise ValueError("command must be a nonempty argument vector without NUL")
    if isinstance(files, (str, bytes)):
        raise ValueError("file arguments must be an iterable of filenames, not a single string")
    if type(batch_size) is not int or batch_size < 1 or type(argument_limit) is not int or argument_limit < 1:
        raise ValueError("batch size and argument limit must be positive integers")
    base_windows, base_posix = _argument_sizes(command)
    if max(base_windows, base_posix) > argument_limit:
        raise ValueError("command exceeds the argument limit")
    batches = []
    batch: list[str] = []
    windows, posix = base_windows, base_posix
    for name in files:
        if not isinstance(name, str) or not name or "\0" in name:
            raise ValueError("file arguments must be nonempty strings without NUL")
        # ./ prevents a leading dash from being interpreted as a tool option.
        argument = name if Path(name).is_absolute() else "./" + name
        arg_windows, arg_posix = _argument_sizes((argument,))
        if max(base_windows + arg_windows, base_posix + arg_posix) > argument_limit:
            raise ValueError(f"file argument exceeds the argument limit: {name!r}")
        if batch and (len(batch) >= batch_size or max(windows + arg_windows, posix + arg_posix) > argument_limit):
            batches.append(tuple([*command, *batch]))
            batch = []
            windows, posix = base_windows, base_posix
        batch.append(argument)
        windows += arg_windows
        posix += arg_posix
    if batch:
        batches.append(tuple([*command, *batch]))
    return tuple(batches)


def run_selected(
    root: Path,
    command: Iterable[str],
    *,
    include: Iterable[str] = (),
    exclude: Iterable[str] = (),
    batch_size: int = 100,
    env: Mapping[str, str] | None = None,
    timeout: float | None = 300,
) -> int:
    """Return the selected file count after successful bounded batch execution.

    env replaces the environment for both Git selection and command execution.
    An empty selection returns zero. A failed batch raises the process error
    and prevents later batches from running.
    """
    command = _command_vector(command)
    if not command:
        raise ValueError("files run requires a command after --")
    if timeout is not None:
        timeout = _positive_timeout(timeout, "files run timeout")
    argument_batches(command, (), batch_size=batch_size)
    files = select_files(root, include=include, exclude=exclude, env=env)
    if not files:
        return 0
    executable = resolve_executable(command[0], cwd=root, env=env)
    batches = argument_batches([str(executable), *command[1:]], files, batch_size=batch_size)
    for batch in batches:
        run_command_live(batch[0], batch[1:], cwd=root, env=env, timeout=timeout)
    return len(files)
