"""Run a calibration command and stop its workload descendants on interruption."""

import ctypes
import os
import signal
import subprocess
import sys
from pathlib import Path


def capture(root: Path, command: tuple[str, ...], env: dict[str, str], timeout: float) -> bytes:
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

    with subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as child:
        try:
            stdout, stderr = child.communicate(timeout=timeout)
        except BaseException:
            # Kill the group even when only a grandchild still holds a pipe.
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            raise
        if child.returncode:
            raise subprocess.CalledProcessError(child.returncode, argv, stdout, stderr)
        return stdout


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
    raise SystemExit(_windows_launcher(sys.argv[1:]))
