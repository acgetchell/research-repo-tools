"""Run a calibration command and stop its workload descendants on interruption."""

import ctypes
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path


def capture(root: Path, command: tuple[str, ...], env: Mapping[str, str], timeout: float) -> bytes:
    """Run the workload in its own process group or Windows job and return stdout bytes.

    Resolve the executable relative to root using env. A nonzero exit carries
    captured stdout and stderr in CalledProcessError. The timeout is in seconds.
    """
    from research_repo_tools.process import resolve_executable

    argv = [str(resolve_executable(command[0], cwd=root, env=env)), *command[1:]]
    if sys.platform == "win32":
        # The launcher owns a kill-on-close job before it starts any workload.
        launch = [sys.executable, "-I", "-S", __file__, *argv]
        result = subprocess.run(
            launch, cwd=root, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP
        )
        if result.returncode:
            raise subprocess.CalledProcessError(result.returncode, argv, result.stdout, result.stderr)
        return result.stdout

    # Keep the session leader alive until cleanup. Once a direct command
    # exits its PID can be reused, even while we are reading captured output.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        launch = [sys.executable, "-I", "-S", __file__, str(stdout.fileno()), *argv]
        with (
            subprocess.Popen(
                launch, cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, pass_fds=(stdout.fileno(),), start_new_session=True
            ) as leader,
            selectors.DefaultSelector() as ready,
        ):
            assert leader.stdout is not None
            try:
                ready.register(leader.stdout, selectors.EVENT_READ)
                if not ready.select(timeout):
                    raise subprocess.TimeoutExpired(argv, timeout)
                status = leader.stdout.readline(32)
            finally:
                # Signal before reaping, even if the launcher died before it
                # sent a status. Its PID still identifies the workload group.
                try:
                    os.killpg(leader.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                launcher_code = leader.wait()
                _wait_for_posix_group(leader.pid)
        code = int(status) if status else launcher_code or 1
        stdout.seek(0)
        output = stdout.read()
        if code:
            stderr.seek(0)
            raise subprocess.CalledProcessError(code, argv, output, stderr.read())
        return output


def _wait_for_posix_group(group: int) -> None:
    """Wait for live members to exit, independently of who reaps their zombies."""
    if sys.platform == "win32":
        raise OSError("process group checks require POSIX")
    deadline = time.monotonic() + 5
    linux = sys.platform == "linux"
    columns = ["-o", "pgid=", "-o", "stat="]
    if linux:
        columns.extend(["-o", "nlwp="])
    while True:
        # Only probe after reaping the leader. Never signal a recycled group.
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            # Darwin can still see the group when its last member is a zombie.
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("calibration workload cleanup did not finish within five seconds")
        try:
            listing = subprocess.run(
                ["ps", "-A", *columns],
                env={"PATH": os.defpath, "LC_ALL": "C"},
                capture_output=True,
                check=True,
                timeout=remaining,
            )
        except OSError, subprocess.SubprocessError:
            # The group can still disappear before the next kernel probe.
            pass
        else:
            if _only_exited_members(listing.stdout, group, linux=linux):
                return
        time.sleep(0.05)


def _only_exited_members(listing: bytes, group: int, *, linux: bool) -> bool:
    group_field = str(group).encode("ascii")
    rows = (line.split() for line in listing.splitlines())
    members = [row[1:] for row in rows if row[:1] == [group_field]]
    # A Linux thread-group leader can be a zombie while another thread still
    # owns file descriptors. Require the zombie to be the only thread.
    return bool(members) and all(len(row) == (2 if linux else 1) and row[0].startswith(b"Z") and (not linux or row[1] == b"1") for row in members)


def _posix_launcher(output_fd: int, argv: list[str]) -> None:
    if sys.platform == "win32":
        raise OSError("the process group launcher requires POSIX")

    from threading import Thread

    def stop_on_disconnect() -> None:
        try:
            os.read(0, 1)
        finally:
            os.killpg(os.getpgrp(), signal.SIGKILL)

    # EOF on stdin also covers a supervisor lost while the workload is running.
    supervisor = Thread(target=stop_on_disconnect, daemon=True)
    supervisor.start()
    code = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=output_fd, check=False).returncode
    try:
        os.write(1, f"{code}\n".encode("ascii"))
        supervisor.join()
    finally:
        # The status pipe can lose its reader before the write completes.
        os.killpg(os.getpgrp(), signal.SIGKILL)


def _windows_launcher(argv: list[str]) -> int:
    """Contain this launcher and its children for the launcher's whole lifetime."""
    if sys.platform != "win32":
        raise OSError("the job launcher requires Windows")

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("per_process_time", ctypes.c_int64),
            ("per_job_time", ctypes.c_int64),
            ("flags", ctypes.c_uint32),
            ("minimum_working_set", ctypes.c_size_t),
            ("maximum_working_set", ctypes.c_size_t),
            ("active_processes", ctypes.c_uint32),
            ("affinity", ctypes.c_size_t),
            ("priority", ctypes.c_uint32),
            ("scheduling", ctypes.c_uint32),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6), ("memory_limits_and_peaks", ctypes.c_size_t * 4)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateJobObjectW
    create.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    create.restype = ctypes.c_void_p
    configure = kernel.SetInformationJobObject
    configure.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ExtendedLimits), ctypes.c_uint32]
    configure.restype = ctypes.c_int
    assign = kernel.AssignProcessToJobObject
    assign.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    assign.restype = ctypes.c_int
    job = create(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    # JobObjectExtendedLimitInformation = 9; -1 is the current process pseudo-handle.
    if not configure(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)) or not assign(job, ctypes.c_void_p(-1)):
        raise ctypes.WinError(ctypes.get_last_error())
    # The job handle is non-inheritable. Process exit closes the sole handle,
    # including when the supervising process kills this launcher on timeout.
    return subprocess.run(argv, stdin=subprocess.DEVNULL, check=False).returncode


if __name__ == "__main__":
    if sys.platform == "win32":
        raise SystemExit(_windows_launcher(sys.argv[1:]))
    _posix_launcher(int(sys.argv[1]), sys.argv[2:])
