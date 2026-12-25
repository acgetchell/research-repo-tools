"""Reclaim sealed review proof trees under the shared RRT home.

A producer publishes finished.json last and holds the per-run lease while
writing, reusing evidence or handing it off. See docs/INSTALLING.md.
"""

import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from research_repo_tools._console import console_text
from research_repo_tools._diagnostics import redact_credentials
from research_repo_tools._git_checkout import READ_ONLY_OPTIONS, _in_checkout, git_context
from research_repo_tools.evidence import _load_json, _object
from research_repo_tools.process import ExecutableNotFoundError, run_command_bytes
from research_repo_tools.toolchain_clean import _plain

_ERRORS = (OSError, ValueError, ExecutableNotFoundError, subprocess.SubprocessError, RecursionError)
_SCHEMA = "research-repo-tools/finished-review/v1"


def _commit(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", value) or not value.strip("0"):
        raise ValueError("invalid review commit")
    return value


def _head(checkout: Path) -> str:
    git, env = git_context(checkout)
    result = run_command_bytes(git, [*READ_ONLY_OPTIONS, "rev-parse", "--show-toplevel", "--verify", "HEAD^{commit}"], cwd=checkout, env=env, timeout=15)
    root, commit = result.stdout.splitlines()
    if not checkout.samefile(os.fsdecode(root)):
        raise ValueError("review checkout is not the repository root")
    return _commit(commit.decode("ascii"))


def _binding(payload: bytes, run: Path) -> tuple[Path, str]:
    record = _object(_load_json(payload, "review completion"), "review", {"schema", "run", "checkout", "commit", "handoff"})
    if record["schema"] != _SCHEMA or record["run"] != run.name:
        raise ValueError("unrecognized review ownership")
    source = record["checkout"]
    if not isinstance(source, str) or not Path(source).is_absolute():
        raise ValueError("expected an absolute checkout")
    checkout = Path(source)
    _plain(checkout)
    if str(checkout.resolve(strict=True)) != source or not checkout.is_dir() or _in_checkout(checkout, run.parent.resolve(strict=True)):
        raise ValueError("unsafe or aliased review checkout")
    commit = _commit(record["commit"])
    if record["handoff"] is not None:
        handoff = _object(record["handoff"], "commit handoff", {"from", "to", "verified"})
        successor = _commit(handoff["to"])
        if handoff["from"] != commit or handoff["verified"] is not True or len(successor) != len(commit):
            raise ValueError("unverified commit handoff")
        commit = successor
    return checkout, commit


@dataclass(frozen=True)
class _Entry:
    path: Path
    device: int
    inode: int
    mode: int
    size: int
    modified: int
    changed: int


def _entry(path: Path, device: int) -> _Entry:
    info = path.lstat()
    if path.is_junction() or info.st_dev != device or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        raise ValueError(f"unsafe review entry {path}")
    return _Entry(path, info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _inventory(path: Path, device: int) -> tuple[_Entry, ...]:
    directory = _entry(path, device)
    if not stat.S_ISDIR(directory.mode):
        raise ValueError("expected a review evidence directory")
    entries = []
    for child in sorted(path.iterdir()):
        entry = _entry(child, device)
        if stat.S_ISDIR(entry.mode):
            entries.extend(_inventory(child, device))
        else:
            entries.append(entry)
    return (*entries, directory)


@dataclass(frozen=True)
class _Removal:
    path: Path
    identity: tuple[int, int]
    marker: _Entry
    payload: bytes
    head: str
    entries: tuple[_Entry, ...]


def _inspect(run: Path, *, leased: bool = False) -> _Removal:
    _plain(run)
    if not re.fullmatch("[0-9a-f]{32}", run.name) or not run.is_dir():
        raise ValueError("unknown review owner")
    info = run.stat()
    if info.st_dev != run.parent.stat().st_dev:
        raise ValueError("review crosses filesystems")
    expected = {"finished.json", "proof"}
    if leased:
        expected.add("lease")
    if {p.name for p in run.iterdir()} != expected:
        raise ValueError("active, referenced or unrecognized review")
    marker = _entry(run / "finished.json", info.st_dev)
    if not stat.S_ISREG(marker.mode) or marker.size > 16384:
        raise ValueError("invalid completion marker")
    payload = marker.path.read_bytes()
    checkout, bound = _binding(payload, run)
    # Under the lease, finish walking a potentially large tree before the
    # final HEAD check. During preview avoid walking current proof trees.
    entries = _inventory(run / "proof", info.st_dev) if leased else None
    head = _head(checkout)
    if len(head) != len(bound) or head == bound:
        raise ValueError("current or inconsistent review commit")
    if entries is None:
        entries = _inventory(run / "proof", info.st_dev)
    return _Removal(run, (info.st_dev, info.st_ino), marker, payload, head, entries)


def _skip(path: Path, reason: Exception) -> None:
    print(console_text(redact_credentials(f"Skip review {path}: {reason}"), sys.stdout))


def plan_clean(home: Path) -> tuple[_Removal, ...]:
    """Inspect only the dedicated store, never system temporary directories."""
    store = home / "review-runs"
    try:
        _plain(store)
        runs = sorted(store.iterdir())
    except FileNotFoundError:
        return ()
    except _ERRORS as error:
        _skip(store, error)
        return ()
    selected = []
    for run in runs:
        try:
            selected.append(_inspect(run))
        except _ERRORS as error:
            _skip(run, error)
    return tuple(selected)


def _unlink(entry: _Entry) -> None:
    if _entry(entry.path, entry.device) != entry:
        raise ValueError("review file changed during cleanup")
    if entry.mode & stat.S_IWRITE:
        entry.path.unlink()
        return
    # Windows requires a writable file. An interrupt can arrive as soon as
    # chmod takes effect, before the call returns to Python.
    mode = stat.S_IMODE(entry.mode)
    try:
        entry.path.chmod(mode | stat.S_IWRITE, follow_symlinks=False)
        entry.path.unlink()
    except BaseException as error:
        try:
            current = _entry(entry.path, entry.device)
            if current.inode == entry.inode and stat.S_ISREG(current.mode) and current.mode & stat.S_IWRITE:
                entry.path.chmod(mode, follow_symlinks=False)
        except (OSError, ValueError) as recovery:
            error.add_note(f"Could not restore review file permissions for {entry.path}: {recovery}")
        raise


def _remove(removal: _Removal) -> None:
    # Once any proof can disappear, the run must no longer advertise completion.
    _unlink(removal.marker)
    for entry in removal.entries:
        if stat.S_ISDIR(entry.mode):
            entry.path.rmdir()
        else:
            _unlink(entry)


def apply_clean(plan: tuple[_Removal, ...]) -> None:
    """Claim each run exclusively, compare its entire plan and delete only listed entries."""
    for removal in plan:
        run = removal.path
        lease = run / "lease"
        try:
            _plain(run)
            info = run.lstat()
            if (info.st_dev, info.st_ino) != removal.identity:
                raise ValueError("review directory changed during cleanup")
            lease.mkdir()
        except _ERRORS as error:
            _skip(run, error)
            continue
        failure = None
        try:
            try:
                if _inspect(run, leased=True) != removal:
                    raise ValueError("review changed during cleanup")
            except _ERRORS as error:
                _skip(run, error)
                continue
            _remove(removal)
        except BaseException as error:
            failure = error
            raise
        finally:
            try:
                lease.rmdir()
            except OSError as recovery:
                if failure is None:
                    raise
                failure.add_note(f"Could not release review lease {lease}: {recovery}")
        run.rmdir()
        print(console_text(f"Removed review: {run}", sys.stdout))
