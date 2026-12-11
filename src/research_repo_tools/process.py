#!/usr/bin/env python3
"""Subprocess execution and diagnostics; supported imports are listed in __all__.

The public runners share exact byte transport, explicit executable discovery,
and standard-library results/errors. Legacy convenience helpers remain private
to the package's CLI implementation.
"""

import codecs
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Literal, cast, overload

from research_repo_tools._diagnostics import format_exception_diagnostics
from research_repo_tools._stdout_forwarder import open_spool, publish_endpoint

type RunKwargs = dict[str, Any]
type ExceptionFamily = tuple[type[BaseException], ...]

DEFAULT_COMMAND_TIMEOUT_SECONDS = 300.0
_GENERIC_CPU_NAMES = frozenset({"amd64", "arm", "arm64", "aarch64", "i386", "i686", "unavailable", "unknown", "x86_64"})
_WINDOWS_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD;.VBS;.JS;.WS;.MSC"

__all__ = [
    "ExecutableNotFoundError",
    "cpu_description",
    "format_exception_diagnostics",
    "resolve_executable",
    "run_command",
    "run_command_bytes",
    "run_command_live",
    "run_git_bytes",
]


class ExecutableNotFoundError(Exception):
    """Raised when a required executable is not found in PATH."""


def _windows_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Apply Windows environment-name rules to ordinary supplied mappings."""
    return {key.upper(): value for key, value in environment.items()}


def _windows_executable_names(command: str, pathext: str | None) -> tuple[str, ...]:
    """Match Python 3.15 shutil.which's executable-mode PATHEXT ordering."""
    extensions = tuple(extension.rstrip(".") for extension in (pathext or _WINDOWS_DEFAULT_PATHEXT).split(";") if extension)
    names = tuple(command + extension for extension in extensions)
    if command.upper().endswith(tuple(extension.upper() for extension in extensions)):
        return (command, *names)
    return names


def _find_windows_executable(candidate: Path, pathext: str | None) -> str | None:
    # shutil.which reads ambient PATHEXT even when given an explicit path.
    # Use its candidate/access rules with the caller's replacement environment.
    return next(
        (
            name
            for name in _windows_executable_names(str(candidate), pathext)
            if os.path.exists(name) and os.access(name, os.F_OK | os.X_OK) and not os.path.isdir(name)
        ),
        None,
    )


def resolve_executable(command: str | Path, *, cwd: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    """Resolve an executable to an absolute path without launching it.

    Explicit paths and relative PATH entries are relative to cwd (the caller's
    directory by default). env replaces the environment; a missing PATH uses
    os.defpath. Windows environment names are case-insensitive; extension lookup
    follows shutil.which with the selected environment's PATHEXT (or its default).
    This is discovery, not a trust or identity guarantee against concurrent edits.
    """
    name = os.fspath(command)
    if not name or "\x00" in name:
        raise ValueError("command must be a nonempty executable name or path without NUL")
    directory = Path.cwd() if cwd is None else cwd.absolute()
    windows = sys.platform == "win32"
    environment = os.environ if env is None else env
    if windows:
        environment = _windows_environment(environment)
    if isinstance(command, Path) or os.path.dirname(name):
        candidate = Path(name)
        candidates = (candidate if candidate.is_absolute() else directory / candidate,)
    else:
        candidates = tuple(directory / entry / name for entry in os.get_exec_path(environment))
    # Search explicit paths so Windows cannot implicitly prepend the parent
    # process's working directory ahead of the selected environment's PATH.
    selected = next(
        (
            found
            for candidate in candidates
            if (found := _find_windows_executable(candidate, environment.get("PATHEXT")) if windows else shutil.which(str(candidate))) is not None
        ),
        None,
    )
    if selected is None:
        raise ExecutableNotFoundError(f"Required executable {command!r} not found in PATH or at the explicit path")
    # Do not resolve symlinks: some tools (including venv Python) use argv[0].
    return Path(selected).absolute()


def _positive_timeout(value: object, field: str) -> float:
    """Parse finite positive timeout seconds without coercing flags or text."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 < value <= sys.float_info.max:
        raise ValueError(f"{field} must be positive and finite")
    return float(value)


def run_command_bytes(
    command: str | Path,
    args: Sequence[str] = (),
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    input: bytes | None = None,
    timeout: float | None = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run a resolved argument vector, capturing stdout/stderr without translation.

    No shell is requested. Input is exact bytes; None inherits stdin. env is a
    replacement environment, not an overlay. timeout must be positive and finite,
    or None to wait indefinitely. Nonzero exits raise CalledProcessError when
    check=True; timeouts raise TimeoutExpired with captured bytes. OS launch
    errors propagate. Timeout cleanup covers the direct child, not its descendants.
    """
    if not isinstance(args, Sequence) or isinstance(args, (str, bytes)) or any(not isinstance(arg, str) or "\x00" in arg for arg in args):  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
        raise TypeError("args must be a sequence of strings without NUL")
    if input is not None and not isinstance(input, bytes):
        raise TypeError("input must be bytes or None")
    if timeout is not None:
        timeout = _positive_timeout(timeout, "timeout")
    path = resolve_executable(command, cwd=cwd, env=env)
    return subprocess.run([str(path), *args], cwd=cwd, env=env, input=input, capture_output=True, check=check, timeout=timeout)


def run_command(
    command: str | Path,
    args: Sequence[str] = (),
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    input: str | None = None,
    encoding: str = "utf-8",
    errors: str = "strict",
    timeout: float | None = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Encode text stdin and decode captured output with explicit codec settings.

    Newlines are preserved on every platform. Use run_command_bytes for binary
    data. Checked failures and timeouts retain raw captured bytes so decoding
    cannot mask the original command failure. Successful output (or unchecked
    output) with invalid encoding raises UnicodeError under strict decoding.
    """
    if input is not None and not isinstance(input, str):
        raise TypeError("input must be str or None")
    codecs.lookup_error(errors)
    # Also reject registered binary transforms (e.g. hex) before launching a
    # child, including when the caller does not provide text input.
    "".encode(encoding, errors)
    result = run_command_bytes(command, args, cwd=cwd, env=env, input=None if input is None else input.encode(encoding, errors), timeout=timeout, check=check)
    return subprocess.CompletedProcess(result.args, result.returncode, result.stdout.decode(encoding, errors), result.stderr.decode(encoding, errors))


def run_command_live(
    command: str | Path,
    args: Sequence[str] = (),
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    check: bool = True,
    stdout_markers: Sequence[bytes] = (),
    stderr_markers: Sequence[bytes] = (),
) -> subprocess.CompletedProcess[None]:
    """Run an argument vector with inherited stdin/stdout/stderr and no shell.

    Output is visible while the child runs. Result stdout/stderr are None;
    failures contain no captured output. Each nonempty stdout_markers/stderr_markers sequence spools
    that stream and echoes its exact bytes live to the same caller stream, then
    checks literal markers on that stream alone. Other streams stay inherited.
    This opt-in mode changes the selected streams' TTY/buffering behavior and uses
    disk proportional to output, but bounded memory. Missing markers raise
    ValueError after successful completion. Command failures take precedence.
    Timeout cleanup covers the direct child, as for the byte runner; callers
    must arrange separate isolation for descendant processes.
    """
    if not isinstance(args, Sequence) or isinstance(args, (str, bytes)) or any(not isinstance(arg, str) or "\x00" in arg for arg in args):  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
        raise TypeError("args must be a sequence of strings without NUL")
    if timeout is not None:
        timeout = _positive_timeout(timeout, "timeout")
    for name, markers in (("stdout_markers", stdout_markers), ("stderr_markers", stderr_markers)):
        if (
            not isinstance(markers, Sequence) or isinstance(markers, (str, bytes)) or any(not isinstance(marker, bytes) or not marker for marker in markers)  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
        ):
            raise TypeError(f"{name} must be a sequence of nonempty bytes")
    path = resolve_executable(command, cwd=cwd, env=env)
    if stdout_markers or stderr_markers:
        return _run_with_markers(
            [str(path), *args], cwd=cwd, env=env, timeout=timeout, check=check, streams={"stdout": stdout_markers, "stderr": stderr_markers}
        )
    result = subprocess.run([str(path), *args], cwd=cwd, env=env, check=check, timeout=timeout)
    return subprocess.CompletedProcess(result.args, result.returncode, None, None)


def _run_with_markers(
    argv: list[str], *, cwd: Path | None, env: Mapping[str, str] | None, timeout: float | None, check: bool, streams: Mapping[str, Sequence[bytes]]
) -> subprocess.CompletedProcess[None]:
    """Forward the child's output and check successful runs for every requested marker within one deadline."""
    # Forward in a disposable process, not the deadline-owning thread: a caller
    # that stops reading stdout must not prevent timeout cleanup. The spool also
    # avoids pipe readers waiting forever for inherited descendant handles.
    started = time.monotonic()

    def budget() -> float | None:
        if timeout is None:
            return None
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv, timeout)
        return remaining

    # Never flush caller-owned buffered stdout here: a full sink can block
    # that flush outside the subprocess deadline. Inherited mode also leaves
    # callers responsible for their own buffered output.
    with ExitStack() as stack:
        directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="research-repo-tools-stream-control-"))
        # Keep the spool outside the control directory. Windows deletes it
        # when the last inherited delete-sharing handle closes, which may be
        # later than the direct child's exit; control cleanup stays immediate.
        writers = {
            name: stack.enter_context(tempfile.NamedTemporaryFile(prefix=f"research-repo-tools-{name}-", buffering=0))
            for name, markers in streams.items()
            if markers
        }
        readers = {name: stack.enter_context(open_spool(Path(writer.name))) for name, writer in writers.items()}
        child = stack.enter_context(subprocess.Popen(argv, cwd=cwd, env=env, stdout=writers.get("stdout"), stderr=writers.get("stderr")))
        forwarders: dict[str, subprocess.Popen[bytes]] = {}
        try:
            for name, writer in writers.items():
                forward_command = [
                    sys.executable,
                    "-I",
                    "-S",
                    str(Path(__file__).with_name("_stdout_forwarder.py")),
                    writer.name,
                    str(Path(directory) / name),
                    "1" if name == "stdout" else "2",
                ]
                forwarders[name] = subprocess.Popen(forward_command, stdin=subprocess.DEVNULL)
            child.wait(timeout=budget())
            endpoints = {name: os.fstat(writer.fileno()).st_size for name, writer in writers.items()}
            for name, endpoint in endpoints.items():
                # Publish a fixed endpoint: output from any still-running
                # descendant cannot prolong forwarding past the direct child.
                publish_endpoint(Path(directory) / name, endpoint)
            for forwarder in forwarders.values():
                forwarder.wait(timeout=budget())
            result = subprocess.CompletedProcess[None](argv, child.returncode)
            if check:
                result.check_returncode()
            for name, forwarder in forwarders.items():
                if forwarder.returncode:
                    raise OSError(f"live {name} forwarding failed with exit status {forwarder.returncode}")
            if result.returncode == 0:
                missing = []
                for name, reader in readers.items():
                    markers = streams[name]
                    endpoint = endpoints[name]
                    remaining = set(markers)
                    overlap = max(map(len, markers)) - 1
                    tail = b""
                    while endpoint:
                        budget()
                        chunk = reader.read(min(endpoint, 65536))
                        if not chunk:
                            raise OSError(f"live {name} spool ended before its recorded endpoint")
                        endpoint -= len(chunk)
                        data = tail + chunk
                        remaining.difference_update(marker for marker in tuple(remaining) if marker in data)
                        tail = data[-overlap:] if overlap else b""
                    if remaining:
                        missing.append(f"command is missing expected {name} markers: {sorted(remaining)!r}")
                budget()
                if missing:
                    raise ValueError("\n".join(missing))
        except subprocess.TimeoutExpired as error:
            # Nested waits use the remaining budget; report the caller's
            # original command and deadline, not the forwarding helper.
            assert timeout is not None
            raise subprocess.TimeoutExpired(argv, timeout) from error
        finally:
            for process in (child, *forwarders.values()):
                if process.poll() is None:
                    process.kill()
                process.wait()
    return result


def get_safe_executable(command: str) -> str:
    """Get the full path to an executable, validating it exists.

    Args:
        command: Command name to find (e.g., "git")

    Returns:
        Full path to the executable

    Raises:
        ExecutableNotFoundError: If executable is not found in PATH
    """
    return str(resolve_executable(command))


def _build_run_kwargs(function_name: str, **kwargs: Any) -> RunKwargs:
    """Build secure kwargs for subprocess.run with consistent hardening.

    Args:
        function_name: Name of the calling function (for error messages)
        **kwargs: User-provided kwargs to validate and merge

    Returns:
        Validated and hardened kwargs dict for subprocess.run

    Raises:
        ValueError: If insecure parameters are provided
    """
    # Disallow shell=True to preserve security guarantees
    if kwargs.get("shell"):
        msg = f"shell=True is not allowed in {function_name}"
        raise ValueError(msg)
    # Disallow overriding the program to execute
    if "executable" in kwargs:
        msg = f"Overriding 'executable' is not allowed in {function_name}"
        raise ValueError(msg)
    # Captured streams always contain text.
    kwargs.pop("text", None)
    run_kwargs = {
        "capture_output": True,
        "text": True,
        "check": True,  # Secure default
        **kwargs,  # Allow overriding other safe defaults
    }
    # Prefer deterministic UTF-8 unless caller overrides
    run_kwargs.setdefault("encoding", "utf-8")
    run_kwargs.setdefault("timeout", DEFAULT_COMMAND_TIMEOUT_SECONDS)
    return run_kwargs


def _text_command_args(executable: str, args: Sequence[str]) -> list[str]:
    """Build the child argument vector without splitting a scalar into characters."""
    if isinstance(args, (str, bytes)):
        raise TypeError("args must be a sequence of individual arguments")
    return [executable, *args]


def _run_text_command(command: str, args: Sequence[str], cwd: Path | None, caller: str, kwargs: dict[str, Any]) -> subprocess.CompletedProcess[str | None]:
    executable = str(resolve_executable(command, cwd=cwd, env=kwargs.get("env")))
    run_kwargs = _build_run_kwargs(caller, **kwargs)
    return cast("subprocess.CompletedProcess[str | None]", subprocess.run(_text_command_args(executable, args), cwd=cwd, **run_kwargs))  # noqa: S603,PLW1510


@overload
def run_git_command(
    args: Sequence[str], cwd: Path | None = None, *, capture_output: Literal[True] = True, **kwargs: Any
) -> subprocess.CompletedProcess[str]: ...


@overload
def run_git_command(
    args: Sequence[str], cwd: Path | None = None, *, capture_output: bool, **kwargs: Any
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[str | None]: ...


def run_git_command(
    args: Sequence[str],
    cwd: Path | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[str | None]:
    """Run a git command securely using full executable path.

    Args:
        args: Git command arguments (without 'git' prefix)
        cwd: Working directory for the command
        **kwargs: Additional arguments passed to subprocess.run

    Returns:
        A CompletedProcess with text for each captured stream and None for each uncaptured stream.

    Raises:
        ExecutableNotFoundError: If git is not found
        subprocess.CalledProcessError: If command fails and check=True
        subprocess.TimeoutExpired: If command times out
    """
    return _run_text_command("git", args, cwd, "run_git_command", kwargs)


@overload
def run_cargo_command(
    args: Sequence[str], cwd: Path | None = None, *, capture_output: Literal[True] = True, **kwargs: Any
) -> subprocess.CompletedProcess[str]: ...


@overload
def run_cargo_command(
    args: Sequence[str], cwd: Path | None = None, *, capture_output: bool, **kwargs: Any
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[str | None]: ...


def run_cargo_command(
    args: Sequence[str],
    cwd: Path | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[str | None]:
    """Run a cargo command securely using full executable path.

    Args:
        args: Cargo command arguments (without 'cargo' prefix)
        cwd: Working directory for the command
        **kwargs: Additional arguments passed to subprocess.run

    Returns:
        A CompletedProcess with text for each captured stream and None for each uncaptured stream.

    Raises:
        ExecutableNotFoundError: If cargo is not found
        subprocess.CalledProcessError: If command fails and check=True
        subprocess.TimeoutExpired: If command times out
    """
    return _run_text_command("cargo", args, cwd, "run_cargo_command", kwargs)


@overload
def run_safe_command(
    command: str, args: Sequence[str], cwd: Path | None = None, *, capture_output: Literal[True] = True, **kwargs: Any
) -> subprocess.CompletedProcess[str]: ...


@overload
def run_safe_command(
    command: str, args: Sequence[str], cwd: Path | None = None, *, capture_output: bool, **kwargs: Any
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[str | None]: ...


def run_safe_command(
    command: str,
    args: Sequence[str],
    cwd: Path | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[str | None]:
    """Run any command securely using full executable path.

    Args:
        command: Command name to run (for example, "rustc" or "gnuplot")
        args: Command arguments
        cwd: Working directory for the command
        **kwargs: Additional arguments passed to subprocess.run

    Returns:
        A CompletedProcess with text for each captured stream and None for each uncaptured stream.

    Raises:
        ExecutableNotFoundError: If command is not found
        subprocess.CalledProcessError: If command fails and check=True
        subprocess.TimeoutExpired: If command times out
    """
    return _run_text_command(command, args, cwd, f"run_safe_command for {command}", kwargs)


def _host_system_machine() -> tuple[str, str]:
    if sys.platform == "win32":
        # platform.uname() may run cmd's ver command when WMI is unavailable.
        # WOW64 exposes the native architecture separately from the process architecture.
        return "Windows", os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE", "")
    return platform.system(), platform.machine()


def _cpu_model_probe(command: str, args: list[str], cwd: Path | None, env: Mapping[str, str] | None, timeout: float) -> str:
    try:
        return run_command(command, args, cwd=cwd, env=env, timeout=timeout).stdout.strip()
    except ExecutableNotFoundError, OSError, subprocess.SubprocessError, UnicodeError:
        return ""


def _linux_cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            field, separator, value = line.partition(":")
            if separator and field.strip().casefold() in {"model name", "hardware"} and value.strip():
                return value.strip()
    except OSError, UnicodeError:
        pass
    return ""


def cpu_description(*, cwd: Path | None = None, env: Mapping[str, str] | None = None, timeout: float = DEFAULT_COMMAND_TIMEOUT_SECONDS) -> str:
    """Return a processor model and architecture; each external probe uses the caller's process settings."""
    system, machine = _host_system_machine()
    if system == "Darwin":
        model = _cpu_model_probe("sysctl", ["-n", "machdep.cpu.brand_string"], cwd, env, timeout)
    elif system == "Linux":
        model = _linux_cpu_model()
    elif system == "Windows":
        model = (os.environ if env is None else _windows_environment(env)).get("PROCESSOR_IDENTIFIER", "").strip()
    else:
        model = ""
    unknown = _GENERIC_CPU_NAMES | {"", machine.casefold()}
    if model.casefold() in unknown and system in {"Darwin", "Linux"}:
        model = _cpu_model_probe("uname", ["-p"], cwd, env, timeout)
    if model.casefold() in unknown:
        return "unavailable"
    if machine and machine.casefold() not in model.casefold():
        return f"{model} ({machine})"
    return model


def get_git_commit_hash(cwd: Path | None = None) -> str:
    """Get the current git commit hash."""
    result = run_git_command(["rev-parse", "HEAD"], cwd=cwd)
    return result.stdout.strip()


def get_git_remote_url(remote: str = "origin", cwd: Path | None = None) -> str:
    """Get the URL of a git remote."""
    result = run_git_command(["remote", "get-url", remote], cwd=cwd)
    return result.stdout.strip()


def check_git_repo() -> bool:
    """Return true when the current directory is inside a git repository."""
    try:
        run_git_command(["rev-parse", "--git-dir"])
    except (
        ExecutableNotFoundError,
        subprocess.CalledProcessError,
    ):
        return False
    else:
        return True


def check_git_history() -> bool:
    """Return true when the current git repository has at least one commit."""
    try:
        run_git_command(["log", "--oneline", "-n", "1"])
    except (
        ExecutableNotFoundError,
        subprocess.CalledProcessError,
    ):
        return False
    else:
        return True


@overload
def run_git_command_with_input(
    args: Sequence[str], input_data: str | bytes, cwd: Path | None = None, *, capture_output: Literal[True] = True, **kwargs: Any
) -> subprocess.CompletedProcess[str]: ...


@overload
def run_git_command_with_input(
    args: Sequence[str], input_data: str | bytes, cwd: Path | None = None, *, capture_output: bool, **kwargs: Any
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[str | None]: ...


def run_git_command_with_input(
    args: Sequence[str],
    input_data: str | bytes,
    cwd: Path | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[str | None]:
    """Run a git command securely with stdin input using full executable path.

    Args:
        args: Git command arguments (without 'git' prefix)
        input_data: Text to encode or bytes to send to stdin without translation
        cwd: Working directory for the command
        **kwargs: Additional arguments passed to subprocess.run

    Returns:
        A CompletedProcess with text for each captured stream and None for each uncaptured stream.

    Raises:
        ExecutableNotFoundError: If git is not found
        subprocess.CalledProcessError: If command fails and check=True
        subprocess.TimeoutExpired: If command times out
    """
    for key in ("input", "stdin"):
        if key in kwargs:
            raise ValueError(f"Overriding '{key}' is not allowed in run_git_command_with_input")
    git_path = str(resolve_executable("git", cwd=cwd, env=kwargs.get("env")))
    run_kwargs = _build_run_kwargs("run_git_command_with_input", **kwargs)
    encoding = run_kwargs.pop("encoding") or "utf-8"
    errors = run_kwargs.pop("errors", None) or "strict"
    if not isinstance(encoding, str) or not isinstance(errors, str):
        raise TypeError("encoding and errors must be strings")
    check = run_kwargs.pop("check")
    run_kwargs.pop("text")
    run_kwargs.pop("universal_newlines", None)
    payload = input_data if isinstance(input_data, bytes) else input_data.encode(encoding, errors)
    result = subprocess.run(_text_command_args(git_path, args), cwd=cwd, input=payload, text=False, check=False, **run_kwargs)

    def decode(value: bytes | None) -> str | None:
        return None if value is None else value.decode(encoding, errors).replace("\r\n", "\n").replace("\r", "\n")

    completed = subprocess.CompletedProcess(result.args, result.returncode, decode(result.stdout), decode(result.stderr))
    if check:
        completed.check_returncode()
    return completed


def run_git_bytes(
    args: Sequence[str],
    cwd: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    input: bytes | None = None,
    timeout: float | None = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run Git with exact input/output bytes; attributes and filters remain Git's.

    Equivalent to run_command_bytes("git", args, ...). No Git options, config,
    or read-only policy are added; the caller owns the requested operation.
    """
    return run_command_bytes("git", args, cwd=cwd, env=env, input=input, timeout=timeout, check=check)


class ProjectRootNotFoundError(Exception):
    """Raised when project root directory cannot be located."""


def find_project_root(start: Path | None = None) -> Path:
    """Find the nearest project root by walking upward to ``Cargo.toml``."""
    project_root = (start or Path.cwd()).resolve()
    if project_root.is_file():
        project_root = project_root.parent
    while project_root != project_root.parent:
        if (project_root / "Cargo.toml").is_file():
            return project_root
        project_root = project_root.parent
    msg = "Could not locate Cargo.toml to determine project root"
    raise ProjectRootNotFoundError(msg)
