"""Installed host observations, Windows ABI models and native query timings."""

import ctypes
import json
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from research_repo_tools import _windows_hardware as windows
from research_repo_tools import host_metadata, process
from research_repo_tools.host_metadata import HostMetadata, _hardware_counts, _probe, capture_host


def test_capture_observes_the_os_without_an_implicit_process(tmp_path):
    # platform.platform() can use both uname and file even after a successful CPU probe.
    provider = Mock(wraps=platform)
    provider.platform.side_effect = AssertionError("unexpected implicit OS probe")
    with patch.object(host_metadata, "platform", provider), patch.object(host_metadata, "cpu_description", return_value="Fixture CPU"):
        host = capture_host(tmp_path)
    assert host.cpu == "Fixture CPU"
    assert host.os is not None and host.os.startswith(("macOS-", "Darwin-", "Linux-", "Windows-"))


@pytest.mark.parametrize(
    ("libc", "expected"), [(("glibc", "2.40"), "Linux-6.12-arm64-with-glibc2.40"), (("", ""), "Linux-6.12-arm64"), (OSError(), "Linux-6.12")]
)
def test_linux_host_description_survives_unavailable_libc_metadata(tmp_path, libc, expected):
    provider = Mock()
    provider.release.return_value = "6.12"
    provider.libc_ver.side_effect = [libc]
    with (
        patch.object(host_metadata, "platform", provider),
        patch.object(host_metadata, "sys", SimpleNamespace(platform="linux")),
        patch.object(host_metadata, "_host_system_machine", return_value=("Linux", "arm64")),
        patch.object(host_metadata, "_hardware_counts", return_value=(2, 4, 8192)),
        patch.object(host_metadata, "cpu_description", return_value="Fixture CPU"),
    ):
        host = capture_host(tmp_path)
    assert (host.os, host.cpu, host.architecture) == (expected, "Fixture CPU", "arm64")


@pytest.mark.parametrize("fallback", ["Fixture CPU", "unknown", subprocess.TimeoutExpired("uname", 1)])
def test_cpu_fallback_uses_the_selected_directory_environment_and_timeout(tmp_path, fallback):
    initial = subprocess.CompletedProcess(["sysctl"], 0, stdout="unknown\n")
    result = fallback if isinstance(fallback, subprocess.TimeoutExpired) else subprocess.CompletedProcess(["uname"], 0, stdout=fallback)
    env = {"PATH": "probe-tools"}
    with (
        patch.object(process, "_host_system_machine", return_value=("Darwin", "arm64")),
        patch.object(process, "run_command", side_effect=[initial, result]) as probe,
    ):
        cpu = process.cpu_description(cwd=tmp_path, env=env, timeout=1)
    assert cpu == ("Fixture CPU (arm64)" if fallback == "Fixture CPU" else "unavailable")
    assert probe.call_args_list == [
        call("sysctl", ["-n", "machdep.cpu.brand_string"], cwd=tmp_path, env=env, timeout=1),
        call("uname", ["-p"], cwd=tmp_path, env=env, timeout=1),
    ]


def test_duplicate_tool_names_reject_mixed_unknown_and_known_versions():
    with pytest.raises(ValueError, match="tool names must be unique"):
        HostMetadata(None, None, None, None, None, None, (("cargo", None), ("cargo", "1.98")))


def test_tool_inventory_rejects_a_string_in_place_of_a_name_version_pair():
    with pytest.raises(ValueError, match="key/value pairs"):
        HostMetadata(None, None, None, None, None, None, ("ab",))  # ty: ignore[invalid-argument-type]


def test_windows_host_uses_native_os_version_and_host_architecture(tmp_path):
    windows_sys = SimpleNamespace(platform="win32", getwindowsversion=lambda: SimpleNamespace(platform_version=(10, 0, 26100)))
    with (
        patch.object(process, "sys", windows_sys),
        patch.object(host_metadata, "sys", windows_sys),
        patch.dict(os.environ, {"PROCESSOR_ARCHITEW6432": "ARM64", "PROCESSOR_ARCHITECTURE": "AMD64", "PROCESSOR_IDENTIFIER": "ambient"}),
        patch.object(host_metadata, "_hardware_counts", return_value=(None, None, None)),
    ):
        host = capture_host(tmp_path, env={"processor_identifier": "Selected CPU"})
        assert (host.os, host.architecture, host.cpu) == ("Windows-10.0.26100", "ARM64", "Selected CPU (ARM64)")
        assert capture_host(tmp_path, env={}).cpu is None


def record(size: int = 48) -> bytes:
    # Literal Windows header followed by opaque processor/group data. Records
    # can differ in size; counting must not assume a fixed C structure stride.
    return struct.pack("<II", 0, size) + bytes(size - 8)


def kernel(payload: bytes, *, threads: int = 128, memory: int = 2**36):
    def topology(relationship, buffer, length):
        assert relationship == 0
        required = ctypes.cast(length, ctypes.POINTER(ctypes.c_uint32))
        capacity = required.contents.value
        required.contents.value = len(payload)
        if buffer is None or capacity < len(payload):
            return 0
        ctypes.memmove(buffer, payload, len(payload))
        return 1

    def active(group):
        assert group == 0xFFFF, "counts must include every processor group"
        return threads

    def status(pointer):
        # Write the documented ABI by offset, independently of the Python
        # structure's field names and layout.
        length = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint32)).contents.value
        assert length == 64
        ctypes.memmove(pointer, struct.pack("<II7Q", 64, 50, memory, 123, 456, 789, 111, 222, 0), 64)
        return 1

    return SimpleNamespace(
        GetLogicalProcessorInformationEx=Mock(side_effect=topology),
        GetActiveProcessorCount=Mock(side_effect=active),
        GlobalMemoryStatusEx=Mock(side_effect=status),
    )


class TestWindowsHardware:
    def test_fresh_system_counts_cover_variable_records_and_all_processor_groups(self):
        first = kernel(record(48) * 64 + record(64) * 8)
        second = kernel(record(44) * 2, threads=4, memory=2**33)
        with (
            patch.object(windows, "_kernel32", side_effect=[first, second]),
            patch("research_repo_tools.host_metadata._probe", side_effect=AssertionError("native observations must not launch a shell")),
        ):
            assert _hardware_counts("Windows", Path.cwd(), {}, 1) == (72, 128, 2**36)
            assert _hardware_counts("Windows", Path.cwd(), {}, 1) == (2, 4, 2**33)
        assert first.GetLogicalProcessorInformationEx.call_count == 2
        assert second.GetLogicalProcessorInformationEx.call_count == 2

    def test_invalid_topology_never_publishes_partial_core_counts(self, subtests):
        for payload in (
            b"",
            b"short",
            record() + b"short",
            struct.pack("<II", 0, 0),
            struct.pack("<II", 0, 4096) + bytes(40),
            struct.pack("<II", 1, 48) + bytes(40),
        ):
            with subtests.test(payload=payload), patch.object(windows, "_kernel32", return_value=kernel(payload)):
                assert windows.counts() == (None, 128, 2**36)

    def test_topology_growth_retries_without_reading_failed_buffer(self):
        native = kernel(record() * 3)
        query = native.GetLogicalProcessorInformationEx.side_effect
        calls = 0

        def growing(relationship, buffer, length):
            nonlocal calls
            calls += 1
            if calls == 1:
                ctypes.cast(length, ctypes.POINTER(ctypes.c_uint32)).contents.value = 48
                return 0
            return query(relationship, buffer, length)

        native.GetLogicalProcessorInformationEx.side_effect = growing
        with patch.object(windows, "_kernel32", return_value=native):
            assert windows.counts() == (3, 128, 2**36)
        assert calls == 3

    def test_api_failure_and_unbounded_growth_remain_unknown(self, subtests):
        for mode in ("failure", "oversized", "growth", "invalid-success"):
            native = kernel(record())

            def failed(relationship, buffer, length):
                value = ctypes.cast(length, ctypes.POINTER(ctypes.c_uint32))
                value.contents.value = 2**31 if mode == "oversized" else value.contents.value + 48
                return int(mode == "invalid-success" and buffer is not None)

            native.GetLogicalProcessorInformationEx.side_effect = failed if mode != "failure" else lambda *args: 0
            native.GetActiveProcessorCount.side_effect = lambda group: 0
            native.GlobalMemoryStatusEx.side_effect = lambda pointer: 0
            with subtests.test(mode=mode), patch.object(windows, "_kernel32", return_value=native):
                assert windows.counts() == (None, None, None)
            assert native.GetLogicalProcessorInformationEx.call_count <= 4
        for error in (OSError("unavailable"), AttributeError("missing API")):
            with subtests.test(error=error), patch.object(windows, "_kernel32", side_effect=error):
                assert windows.counts() == (None, None, None)

    def test_missing_native_fields_remain_unknown_without_starting_a_shell(self, subtests):
        for native in ((None, None, None), (4, None, 4096), (None, 128, None)):
            with (
                subtests.test(native=native),
                patch.object(windows, "counts", return_value=native),
                patch("research_repo_tools.host_metadata._probe", side_effect=AssertionError("missing counts must not start PowerShell")),
            ):
                assert _hardware_counts("Windows", Path.cwd(), {}, 1) == (native[0], native[1] or os.cpu_count(), native[2])

    def test_native_windows_queries_capture_real_hardware_without_shells(self):
        if sys.platform != "win32":
            assert windows.counts() == (None, None, None)
            return
        with tempfile.TemporaryDirectory(prefix="host café ") as directory:
            root = Path(directory)
            started = time.monotonic()
            native = windows.counts()
            native_elapsed = time.monotonic() - started
            assert all(type(value) is int and value > 0 for value in native), native
            cores, threads, memory = native
            assert cores is not None and threads is not None and memory is not None
            assert cores <= threads
            with patch("research_repo_tools.host_metadata._probe", side_effect=AssertionError("native capture must not launch PowerShell")):
                host = capture_host(root)
            assert (host.physical_cores, host.logical_threads, host.memory_bytes) == native
            # One historical query per artifact provides native timing evidence;
            # core-count compatibility is deliberately not required. Firmware
            # totals can include cores disabled in firmware or at OS boot.
            script = (
                "$ErrorActionPreference='Stop'; $cpu=@(Get-CimInstance Win32_Processor); "
                "@{cores=[long]($cpu | Measure-Object NumberOfCores -Sum).Sum; "
                "threads=[long]($cpu | Measure-Object NumberOfLogicalProcessors -Sum).Sum; "
                "memory=(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory} | ConvertTo-Json -Compress"
            )
            started = time.monotonic()
            shell = "pwsh" if shutil.which("pwsh") is not None else "powershell"
            output = _probe((shell, "-NoProfile", "-NonInteractive", "-Command", script), root, os.environ, 30)
            assert output is not None, "native CI must exercise the comparison query"
            observed = json.loads(output or "null")
            assert native[2] == observed["memory"]
            print(f"Windows host query: native={native_elapsed:.6f}s {native}; CIM={time.monotonic() - started:.6f}s {observed}", flush=True)
