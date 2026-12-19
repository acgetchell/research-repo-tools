"""Shared staged publication and recoverable rollback for files."""

import difflib
import glob
import io
import logging
import os
import secrets
import shutil
import stat
import tempfile
import unicodedata
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Never

LOGGER = logging.getLogger(__name__)

__all__ = ["RecoveryError", "publish_directory", "replace_many"]


def portable_spelling(name: str) -> str:
    """Compare path spellings across case- and normalization-insensitive filesystems."""
    return unicodedata.normalize("NFC", name).casefold()


def _entry_stat(path: Path) -> os.stat_result | None:
    """Return entry metadata, reserving None for a confirmed missing path."""
    try:
        return path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None


def _read_if_present(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _confirmed_absent(path: Path) -> bool:
    """An interrupted rename or unlink may have completed. Require proof before discarding recovery state."""
    try:
        return _entry_stat(path) is None
    except OSError:
        return False


def _walk_error(error: OSError) -> Never:
    """Propagate traversal failures so callers cannot accept partial inventories."""
    raise error


def _glob_paths(root: Path, pattern: str, *, case_sensitive: bool = os.name != "nt") -> Iterable[Path]:
    """Expand a validated relative pattern without suppressing directory read errors."""
    pending = [(root, pattern)]
    while pending:
        directory, remaining = pending.pop()
        component, _, tail = remaining.partition("/")
        if component == "**":
            # From here every subtree is in scope. Walk once even for multiple ** components.
            if not tail:
                yield directory
            for parent, directories, files in directory.walk(on_error=_walk_error):
                for name in (*directories, *files):
                    child = parent / name
                    if child.relative_to(directory).full_match(remaining, case_sensitive=case_sensitive):
                        yield child
                directories[:] = [name for name in directories if not (parent / name).is_junction()]
            continue
        # Only inspect subdirectories selected by the nonrecursive prefix.
        for child in directory.iterdir():
            if not Path(child.name).full_match(component, case_sensitive=case_sensitive):
                continue
            if not tail:
                yield child
            elif child.is_symlink() or child.is_junction():
                raise ValueError(f"input path must not contain a symlink or junction: {child}")
            elif stat.S_ISDIR(child.lstat().st_mode):
                pending.append((child, tail))


def _markdown_files(directory: Path) -> list[Path]:
    """An absent archive is empty. A directory we cannot read is an error."""
    try:
        return sorted(path for path in directory.iterdir() if path.match("*.md"))
    except FileNotFoundError:
        return []


def require_distinct_paths(paths: Sequence[str], context: str) -> None:
    """Reject aliases and file/directory overlaps among normalized relative POSIX names without filesystem access."""
    keys = {tuple(portable_spelling(part) for part in path.split("/")) for path in paths}
    if len(keys) != len(paths):
        raise ValueError(f"{context} must not contain duplicate paths (including case/Unicode aliases)")
    if any(key[:end] in keys for key in keys for end in range(1, len(key))):
        raise ValueError(f"{context} must not contain overlapping paths")


def _workspace_matches(root: Path, relative: Path) -> list[Path]:
    """Match Cargo and uv workspace wildcards case-sensitively and look up literal components natively."""
    matches = [root]
    for component in relative.parts:
        if glob.has_magic(component):
            matches = [path for parent in matches for path in parent.glob(component, case_sensitive=True)]
        else:
            matches = [parent / component for parent in matches]
    return sorted(path for path in matches if path.exists(follow_symlinks=False))


def _text_diff(before: bytes | None, after: bytes, *, fromfile: str, tofile: str) -> str:
    """Preview a UTF-8 file change, including an empty creation or a missing final LF."""
    if before == after:
        return ""
    if before is None and not after:
        return f"--- /dev/null\n+++ {tofile}\n"
    old = io.StringIO(before.decode("utf-8") if before is not None else "").readlines()
    new = io.StringIO(after.decode("utf-8")).readlines()
    lines = difflib.unified_diff(old, new, fromfile=fromfile, tofile=tofile)
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)


class RecoveryError(OSError):
    """A failed rollback, with the target and any retained original backup.

    In an incomplete-rollback exception group, the first exception is the
    original failure; subsequent exceptions are RecoveryError instances.
    ``backup`` is None when rollback failed to remove a newly created target.
    ``__cause__`` retains the underlying recovery error.
    """

    def __init__(self, target: Path, backup: Path | None, error: BaseException):
        super().__init__(f"failed to restore {target}: {error}")
        self.target = target
        self.backup = backup
        self.__cause__ = error


@dataclass(frozen=True, slots=True)
class _StagedWrite:
    """One fully staged target and its optional pre-publication backup."""

    target: Path
    staged: Path
    backup: Path | None


def _sibling_temporary_stem(filename: str) -> str:
    """Bound the target portion of a transaction filename, leaving room for its random suffix."""
    return filename[:24]


def _open_sibling_temporary(path: Path, suffix: str) -> tuple[int, Path]:
    """Create an owner-only collision-resistant temporary file beside *path*."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    for _attempt in range(100):
        candidate = path.with_name(f".{_sibling_temporary_stem(path.name)}.{secrets.token_hex(12)}{suffix}")
        try:
            return os.open(candidate, flags, 0o600), candidate
        except FileExistsError:
            continue

    msg = f"Could not reserve a temporary file beside {path}"
    raise FileExistsError(msg)


def _stage_bytes(path: Path, payload: bytes, *, preserve_mode: bool = True) -> Path:
    """Write and sync *payload* to an unpublished sibling of *path*."""
    existing = _entry_stat(path) if preserve_mode else None
    descriptor, staged_path = _open_sibling_temporary(path, ".tmp")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if existing is not None:
            staged_path.chmod(stat.S_IMODE(existing.st_mode))
    except BaseException:
        _cleanup_temporary_paths((staged_path,))
        raise
    return staged_path


def _stage_backup(path: Path) -> Path | None:
    """Copy and sync an existing file, reserving None for a new target."""
    if _entry_stat(path) is None:
        return None
    descriptor, backup_path = _open_sibling_temporary(path, ".bak")
    try:
        os.close(descriptor)
        shutil.copyfile(path, backup_path)
        with backup_path.open("rb+") as handle:
            os.fsync(handle.fileno())
        shutil.copystat(path, backup_path)
    except BaseException:
        _cleanup_temporary_paths((backup_path,))
        raise
    return backup_path


def _replace_path(source: Path, destination: Path) -> None:
    """Replace *destination* with *source* through a testable seam."""
    source.replace(destination)


def _cleanup_temporary_paths(paths: Sequence[Path], preserved: set[Path] | None = None) -> None:
    """Best-effort cleanup for unpublished transaction files."""
    preserved = preserved or set()
    for path in paths:
        if path in preserved:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError as err:
            LOGGER.warning("Could not remove transaction temporary file %s: %s", path, err)


def _remove_created_directories(directories: Sequence[Path]) -> None:
    """Remove transaction-created directories that are still empty."""
    for directory in sorted(set(directories), key=lambda path: len(path.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            # A concurrent writer or an incomplete rollback may have populated it.
            continue


def _ensure_parent_directory(path: Path) -> list[Path]:
    """Create *path* and return the directories created by this call."""
    missing: list[Path] = []
    for candidate in (path, *path.parents):
        if _entry_stat(candidate) is not None:
            break
        missing.append(candidate)
    else:
        raise FileNotFoundError(f"no accessible parent directory for {path}")
    created: list[Path] = []
    try:
        for directory in reversed(missing):
            try:
                directory.mkdir()
            except FileExistsError:
                if not directory.is_dir():
                    raise
            else:
                created.append(directory)
    except BaseException:
        _remove_created_directories(created)
        raise
    return created


def _transaction_temporary_paths(staged_writes: Sequence[_StagedWrite]) -> list[Path]:
    """Return every temporary path owned by *staged_writes*."""
    return [path for item in staged_writes for path in (item.staged, item.backup) if path is not None]


@contextmanager
def _staged_new_file(path: Path, payload: bytes) -> Generator[Callable[[], None]]:
    """Exclusively create the target and roll it back on failure.

    Creators may compete for an absent target. Once published, the entry must
    remain under the winning caller's control until the transaction exits.
    """
    if _entry_stat(path) is not None:
        raise FileExistsError(f"output already exists: {path}")
    staged = _stage_bytes(path, payload, preserve_mode=False)
    cleanup_pending = True
    try:
        identity = staged.stat()

        def publish() -> None:
            nonlocal cleanup_pending
            if os.name == "nt":
                os.rename(staged, path)  # Windows rename fails if the destination exists.
            else:
                os.link(staged, path)
            # Finish cleanup while every creation can still roll back and
            # before a caller commits any accompanying replacements.
            _cleanup_temporary_paths((staged,))
            cleanup_pending = False

        try:
            yield publish
        except BaseException as error:
            # A signal can arrive after link/rename succeeds. Distinguish our
            # publication from a competing creator that claimed the path first.
            try:
                current = _entry_stat(path)
            except OSError as recovery:
                raise BaseExceptionGroup("Could not check newly published file during rollback", [error, RecoveryError(path, None, recovery)]) from None
            else:
                if current is not None and os.path.samestat(identity, current):
                    errors, preserved = _restore_backups([(path, None)])
                    if errors:
                        _raise_incomplete_rollback(error, errors, [(path, None)], preserved)
            raise
    finally:
        if cleanup_pending:
            _cleanup_temporary_paths((staged,))


@contextmanager
def _staged_new_files(writes: Mapping[Path, bytes], *, verify: Callable[[], None] | None = None) -> Generator[Callable[[], None]]:
    """Stage exclusive creations and roll them back together if publication fails."""
    created: list[Path] = []
    try:
        with ExitStack() as stack:
            publishers = []
            for path, payload in writes.items():
                created.extend(_ensure_parent_directory(path.parent))
                publishers.append(stack.enter_context(_staged_new_file(path, payload)))

            def publish() -> None:
                if verify is not None:
                    verify()
                try:
                    for create in publishers:
                        create()
                except BaseException as error:
                    # Unwind creations before the caller cleans up its staged
                    # replacements. The outer exit then has no callbacks left.
                    stack.__exit__(type(error), error, error.__traceback__)
                    raise

            yield publish
    except BaseException:
        _remove_created_directories(created)
        raise


def _publish_new_file(path: Path, payload: bytes, *, verify: Callable[[], None] | None = None) -> None:
    """Publish complete bytes at an absent path, preserving a competing directory entry."""
    with _staged_new_files({path: payload}, verify=verify) as publish:
        publish()


def _stage_writes(writes: Sequence[tuple[Path, bytes]]) -> tuple[list[_StagedWrite], list[Path]]:
    """Prepare replacement files and rollback backups without publishing."""
    created_directories: list[Path] = []
    staged_writes: list[_StagedWrite] = []
    try:
        for target, payload in writes:
            created_directories.extend(_ensure_parent_directory(target.parent))
            staged_path = _stage_bytes(target, payload)
            try:
                backup_path = _stage_backup(target)
            except BaseException:
                _cleanup_temporary_paths((staged_path,))
                raise
            staged_writes.append(_StagedWrite(target, staged_path, backup_path))
    except BaseException:
        _cleanup_temporary_paths(_transaction_temporary_paths(staged_writes))
        _remove_created_directories(created_directories)
        raise
    return staged_writes, created_directories


def _restore_backups(backups: Sequence[tuple[Path, Path | None]], *, restore_if: Callable[[Path], bool] | None = None) -> tuple[list[RecoveryError], set[Path]]:
    """Restore committed targets, returning rollback failures and saved backups."""
    rollback_errors: list[RecoveryError] = []
    preserved_backups: set[Path] = set()
    for target, backup in reversed(backups):
        try:
            if restore_if is not None and not restore_if(target):
                continue
            if backup is None:
                target.unlink(missing_ok=True)
            else:
                _replace_path(backup, target)
        except BaseException as rollback_error:
            # Recovery can also be interrupted after its rename or unlink
            # completed. Continue restoring other targets, retaining a backup
            # and a structured failure only while recovery is still needed.
            if _confirmed_absent(target if backup is None else backup):
                continue
            rollback_errors.append(RecoveryError(target, backup, rollback_error))
            if backup is not None:
                preserved_backups.add(backup)
    return rollback_errors, preserved_backups


def _raise_incomplete_rollback(
    error: BaseException, rollback_errors: list[RecoveryError], backups: Sequence[tuple[Path, Path | None]], preserved: set[Path]
) -> Never:
    message = "File update failed and rollback was incomplete"
    if preserved:
        recovery = "; ".join(f"{target} -> {backup}" for target, backup in backups if backup in preserved)
        message += f"; original content retained at {recovery}"
    raise BaseExceptionGroup(message, [error, *rollback_errors]) from None


type _PathKey = tuple[str, ...] | tuple[int, int, tuple[str, ...]]


def _path_keys(path: Path) -> frozenset[_PathKey]:
    """Identify directory entries, including portable aliases of absent names.

    Case/Unicode collisions are rejected even on case-sensitive filesystems.
    Anchor missing components at an existing parent directory's identity too.
    Leaf inodes are deliberately excluded: replacing separate hard links writes
    separate directory entries and leaves the other links unchanged.
    """
    return _PathIdentities().keys(path.resolve())


class _PathIdentities:
    """Reuse resolved ancestry within one preflight, never across operations.

    String keys preserve spelling on Windows, where Path equality folds case.
    Recheck directory identities before accepting the preflight. Publication's
    later source/snapshot validation always creates a fresh inventory.
    """

    def __init__(self) -> None:
        self.entries: dict[str, frozenset[_PathKey]] = {}
        self.directories: dict[str, os.stat_result | None] = {}

    def directory(self, path: Path) -> os.stat_result | None:
        name = str(path)
        if name not in self.directories:
            try:
                self.directories[name] = path.stat()
            except FileNotFoundError, NotADirectoryError:
                self.directories[name] = None
        return self.directories[name]

    def keys(self, resolved: Path) -> frozenset[_PathKey]:
        name = str(resolved)
        if name not in self.entries:
            self.entries[name] = self._keys(resolved)
        return self.entries[name]

    def _keys(self, resolved: Path) -> frozenset[_PathKey]:
        spelling = tuple(portable_spelling(part) for part in resolved.parts)
        parent = resolved.parent
        suffix = [spelling[-1]]
        while (metadata := self.directory(parent)) is None:
            if parent == parent.parent:
                return frozenset((spelling,))
            suffix.append(portable_spelling(parent.name))
            parent = parent.parent
        return frozenset((spelling, (metadata.st_dev, metadata.st_ino, tuple(reversed(suffix)))))

    def verify(self) -> None:
        def identity(value: os.stat_result | None) -> tuple[int, int, int] | None:
            return None if value is None else (value.st_dev, value.st_ino, value.st_mode)

        for name, original in self.directories.items():
            path = Path(name)
            try:
                current = path.stat()
            except FileNotFoundError, NotADirectoryError:
                current = None
            if identity(current) != identity(original) or path.resolve() != path:
                raise ValueError(f"path changed while checking directory identities: {path}")


def _paths_alias(first: Path, second: Path) -> bool:
    """Return whether the two paths identify the same entry under the portable publication rules."""
    return not _path_keys(first).isdisjoint(_path_keys(second))


def _validate_distinct_paths(targets: Sequence[Path]) -> tuple[Path, ...]:
    """Resolve transaction targets in input order and reject aliases or ancestor/descendant pairs."""
    if any(not isinstance(path, Path) for path in targets):  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
        raise TypeError("Transaction targets must be pathlib.Path instances")
    resolved = tuple(path.resolve() for path in targets)
    identities = _PathIdentities()
    selected: set[_PathKey] = set()
    for path in resolved:
        keys = identities.keys(path)
        if not selected.isdisjoint(keys):
            raise ValueError("A publication transaction cannot contain duplicate target paths (including case/Unicode aliases)")
        selected.update(keys)
    parents = dict.fromkeys(str(parent) for path in resolved for parent in path.parents)
    if any(not selected.isdisjoint(identities.keys(Path(parent))) for parent in parents):
        raise ValueError("A publication transaction cannot contain overlapping target paths")
    identities.verify()
    return resolved


def _validate_targets(targets: Sequence[Path]) -> tuple[Path, ...]:
    resolved = _validate_distinct_paths(targets)
    for path in targets:
        entry = _entry_stat(path)
        if entry is None:
            continue
        if stat.S_ISLNK(entry.st_mode):
            raise ValueError(f"Transaction output must not be a symlink: {path}")
        if not stat.S_ISREG(entry.st_mode):
            raise IsADirectoryError(f"output path exists but is not a file: {path}")
    return resolved


@contextmanager
def preserve_files(paths: Iterable[Path], *, restore_if: Callable[[Path], bool] | None = None) -> Generator[Mapping[Path, bytes | None]]:
    """Back up files before external mutation and restore them on caught failures.

    Yield the original bytes (None for absent files). Backups are fully written
    before the caller can mutate files. Incomplete rollback retains and reports
    the original recovery files; successful updates or rollback remove backups.
    An optional restore_if predicate releases targets the caller no longer owns.
    """
    paths = tuple(paths)
    _validate_targets(paths)
    backups: list[tuple[Path, Path | None]] = []
    try:
        for path in paths:
            backups.append((path, _stage_backup(path)))
        originals = {target: backup.read_bytes() if backup is not None else None for target, backup in backups}
    except BaseException:
        _cleanup_temporary_paths([backup for _, backup in backups if backup is not None])
        raise

    backup_paths = [backup for _, backup in backups if backup is not None]
    try:
        yield originals
    except BaseException as error:
        rollback_errors, preserved = _restore_backups(backups, restore_if=restore_if)
        _cleanup_temporary_paths(backup_paths, preserved)
        if rollback_errors:
            _raise_incomplete_rollback(error, rollback_errors, backups, preserved)
        raise
    else:
        _cleanup_temporary_paths(backup_paths)


def _write_targets(writes: Sequence[tuple[Path, bytes]]) -> tuple[Path, ...]:
    """Validate the whole batch before separating creations from replacements."""
    targets = _validate_targets([path for path, _payload in writes])
    if any(not isinstance(payload, bytes) for _path, payload in writes):  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
        raise TypeError("Transaction payloads must be bytes")
    return targets


def _publish(writes: Sequence[tuple[Path, bytes]], *, expected: Mapping[Path, bytes] | None = None, verify: Callable[[], None] | None = None) -> None:
    """Publish byte sequences as one rollback-capable transaction.

    All replacement files and backups are prepared before the first visible
    change. If a later replacement fails, every earlier replacement is restored
    before the original error is re-raised.
    """
    if not writes:
        return

    targets = _write_targets(writes)
    writes = tuple((target, payload) for target, (_path, payload) in zip(targets, writes, strict=True))
    guards = tuple(expected.items()) if expected is not None else ()
    guard_targets = _validate_targets([path for path, _payload in guards])
    if any(not isinstance(payload, bytes) for _path, payload in guards):  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
        raise TypeError("Expected publication snapshots must be bytes")
    if expected is not None and set(targets) - set(guard_targets):
        raise ValueError("Expected publication snapshots must cover every replacement target")

    staged_writes, created_directories = _stage_writes(writes)
    attempted = 0

    try:
        if _validate_targets([path for path, _payload in guards]) != guard_targets:
            raise ValueError("file changed before publication: snapshot paths changed; refusing to overwrite them")
        for target, (_path, original) in zip(guard_targets, guards, strict=True):
            if target.read_bytes() != original:
                raise ValueError(f"file changed before publication: {target}; refusing to overwrite it")
        if verify is not None:
            verify()
        for attempted, item in enumerate(staged_writes, 1):
            _replace_path(item.staged, item.target)
    except BaseException as publication_error:
        # Only the last attempted rename can have an uncertain outcome. An
        # interrupt may arrive after it consumed the staging file.
        backups = [(item.target, item.backup) for item in staged_writes[:attempted]]

        def committed(target: Path) -> bool:
            last = staged_writes[attempted - 1]
            return target != last.target or _entry_stat(last.staged) is None

        rollback_errors, preserved_backups = _restore_backups(backups, restore_if=committed)
        _cleanup_temporary_paths(_transaction_temporary_paths(staged_writes), preserved_backups)
        _remove_created_directories(created_directories)

        if rollback_errors:
            _raise_incomplete_rollback(publication_error, rollback_errors, backups, preserved_backups)
        raise

    backup_paths = [item.backup for item in staged_writes if item.backup is not None]
    _cleanup_temporary_paths(backup_paths)


def replace_many(updates: Mapping[Path, bytes], *, expected: Mapping[Path, bytes] | None = None, verify: Callable[[], None] | None = None) -> None:
    """Stage all replacements and backups, then publish with rollback on failure.

    Paths resolve relative to the caller's working directory. Targets must be
    distinct, non-overlapping regular files (or absent), never leaf symlinks.
    Parent symlinks are resolved before staging. Payloads must be bytes.
    New files start owner-only; existing permission bits are preserved where
    supported. All candidates and backups are synced before ordered replacement.
    A caught failure rolls back earlier replacements in reverse order. If that
    fails, an exception group retains the original failure first, followed by
    RecoveryError instances pointing to retained backups. Cleanup is best effort.
    This does not serialize concurrent writers or make the group crash atomic.
    Optional expected snapshots cover every replacement and may include unchanged
    input files. They are rechecked after staging, before the first replacement.
    A mismatch rejects the transaction and preserves current source files.
    Optional verify runs after staging and snapshot checks, before replacements;
    raising from it aborts publication and cleans staged candidates.
    """
    _publish(tuple(updates.items()), expected=expected, verify=verify)


def _directory_target(destination: Path) -> Path:
    """Resolve a publication directory after checking the lexical path for symlinks and junctions."""
    if not isinstance(destination, Path):
        raise TypeError("Directory destination must be a pathlib.Path")
    # Inspect the lexical path before resolving it: resolving hides links.
    for component in (destination, *destination.parents):
        if component.is_symlink() or component.is_junction():
            raise ValueError(f"report directory must not contain symlinks or junctions: {component}")
    target = destination.resolve()
    if target == target.parent:
        raise ValueError("Cannot publish a filesystem root directory")
    entry = _entry_stat(target)
    if entry is not None and not stat.S_ISDIR(entry.st_mode):
        raise NotADirectoryError(f"Directory destination is not a directory: {destination}")
    return target


def _sync_directory_tree(candidate: Path) -> None:
    """Reject links/special entries and sync each generated regular file."""
    if not candidate.is_dir():
        raise ValueError("Generated directory must remain a directory")
    paths, pending = [], [candidate]
    while pending:
        path = pending.pop()
        if path.is_symlink() or path.is_junction() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"Generated directory contains a link or special entry: {path}")
        paths.append(path)
        if path.is_dir():
            children = list(path.iterdir())
            # Check siblings, including empty directories, for portable aliases.
            _validate_distinct_paths(children)
            pending.extend(children)
    _validate_distinct_paths([path for path in paths if path.is_file()])
    for path in paths:
        if path.is_file():
            mode = stat.S_IMODE(path.stat().st_mode)
            try:
                # Windows needs a writable handle for fsync. The private staged
                # file can temporarily gain owner access without changing the
                # permissions of the published generation.
                path.chmod(mode | stat.S_IRUSR | stat.S_IWUSR)
                with path.open("rb+") as stream:
                    os.fsync(stream.fileno())
            finally:
                path.chmod(mode)


def _cleanup_directory(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except OSError as error:
        LOGGER.warning("Could not remove transaction directory %s: %s", path, error)


@contextmanager
def publish_directory(destination: Path, *, verify_existing: Callable[[Path], None] | None = None) -> Generator[Path]:
    """Generate an entire owned directory privately, then replace its contents.

    Yield an empty sibling staging directory. The caller writes or copies the
    complete generation and validates its domain policy before leaving the
    context. An empty generation removes all old members. Only regular files
    and directories are allowed; output components cannot be links/junctions.
    Existing directory permissions are preserved where supported. New staging
    directories start owner-only; caller-created files retain their own modes.
    Files are synced before commit. Caught generation failures preserve the old
    directory; caught commit failures restore it. Incomplete rollback raises an
    exception group with the original failure first and RecoveryError pointing
    to a retained original directory. Cleanup is best effort. Exclusive ownership
    is required: this does not serialize writers or provide crash atomicity, and
    the destination can briefly be absent between the two directory renames.
    An optional read-only callback can reject existing contents before staging
    and again on the original directory moved aside at commit.
    """
    target = _directory_target(destination)
    if verify_existing is not None and _entry_stat(target) is not None:
        verify_existing(target)
    created = _ensure_parent_directory(target.parent)
    try:
        transaction = Path(tempfile.mkdtemp(prefix=f".{target.name[:24]}.", suffix=".tmp", dir=target.parent))
    except BaseException:
        _remove_created_directories(created)
        raise
    candidate, backup = transaction / "candidate", transaction / "previous"
    retained = False
    try:
        candidate.mkdir(mode=0o700)
        yield candidate
        _sync_directory_tree(candidate)
        if _directory_target(destination) != target:
            raise ValueError("Directory destination changed during generation")
        previous = _entry_stat(target)
        if previous is not None:
            candidate.chmod(stat.S_IMODE(previous.st_mode))
        try:
            if previous is not None:
                _replace_path(target, backup)
                if verify_existing is not None:
                    verify_existing(backup)
            _replace_path(candidate, target)
        except BaseException as error:
            # Signals can be delivered after a rename succeeded but before its
            # Python call returned. Inspect the actual entries, not a flag set
            # after the call. Move a committed candidate aside before restoring
            # a nonempty original directory (required on Windows and POSIX).
            try:
                if previous is not None and _entry_stat(backup) is not None:
                    if _entry_stat(target) is not None:
                        _replace_path(target, candidate)
                    _replace_path(backup, target)
                elif previous is None and _entry_stat(candidate) is None and _entry_stat(target) is not None:
                    _replace_path(target, candidate)
            except BaseException as recovery:
                retained = previous is not None and not _confirmed_absent(backup)
                # A recovery rename can itself return through an interrupt
                # after succeeding; an absent backup then means restoration
                # completed. Preserve failures only while recovery is needed.
                if retained or (previous is None and not _confirmed_absent(target)):
                    message = "Directory publication failed and rollback was incomplete"
                    if retained:
                        message += f"; original content retained at {backup}"
                    raise BaseExceptionGroup(
                        message,
                        [error, RecoveryError(target, backup if retained else None, recovery)],
                    ) from None
            raise
    finally:
        if retained:  # ty: ignore[redundant-condition-strict]  Rollback exceptions can set this flag.
            if candidate.exists():
                _cleanup_directory(candidate)
        else:
            _cleanup_directory(transaction)
        _remove_created_directories(created)


def replace_if_unchanged(path: Path, expected: bytes, payload: bytes) -> None:
    """Stage bytes, then check the source immediately before atomic replacement.

    Preserve permissions and symlinks. This optimistic guard detects edits during
    staging; it does not serialize independent writers with the final rename.
    """
    target = path.resolve()
    _validate_targets((target,))
    staged = _stage_bytes(target, payload)
    try:
        if path.resolve() != target or target.read_bytes() != expected:
            raise ValueError(f"file changed before publication: {path}; refusing to overwrite it")
        _replace_path(staged, target)
    finally:
        _cleanup_temporary_paths((staged,))


def _write_texts_transactionally(writes: Sequence[tuple[Path, str]]) -> None:
    """Publish explicitly UTF-8 text without platform newline translation."""
    _publish(tuple((path, text.encode("utf-8")) for path, text in writes))
