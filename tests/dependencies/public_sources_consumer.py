"""Public source selection and release graph contracts, also run installed."""

import contextlib
import contextvars
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import tomllib
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from dataclasses import FrozenInstanceError
from email.message import Message
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import override
from urllib.parse import urlsplit

import pytest
from packaging.specifiers import SpecifierSet
from packaging.tags import sys_tags
from packaging.version import Version

from research_repo_tools import (
    _registry_requests,
    cli,
    config,
    dependency_artifacts,
    dependency_graphs,
    dependency_policy,
    dependency_provenance,
    dependency_sources,
    dependency_workflows,
    files,
    process,
    python_promotion,
    python_updates,
    registry,
    release_validation,
    runtime_policy_build,
    toolchain,
)
from research_repo_tools._dependency_observation import DependencyOperation
from research_repo_tools.dependency_policy import DependencyProject, load_policy, parse_policy
from research_repo_tools.dependency_progress import DependencyProgress, reporting
from research_repo_tools.dependency_provenance import check_release_dependencies
from research_repo_tools.dependency_sources import GitCommit, RegistryRelease, VerifiedSource, parse_source, verify_source
from research_repo_tools.dependency_workflows import apply_source, check_dependency_policy, plan_source
from research_repo_tools.toml_source import string_literal
from tests.doubles import Recorder, attribute, expected_call, raises, returns, scripted, substitute, temporary_mapping
from tests.fixture_environment import uv_environment
from tests.fixtures import FIXTURES, commit_fixture_tree, directory_alias, fixture_git, fixture_git_text, link_directory, snapshot, supplier
from tests.fixtures.archives import INERT_MODULE, WheelResponse, fixture_wheel, write_site_packages, zip_bytes


def test_workspace_inventory_matches_native_uv_wildcards(tmp_path):
    from research_repo_tools.process import run_command

    root = tmp_path.resolve()
    metadata = '[project]\nname="{}"\nversion="1.0"\nrequires-python=">=3.15"\n'
    (root / "pyproject.toml").write_bytes((metadata.format("workspace") + '[tool.uv.workspace]\nmembers=["lib*"]\n').encode())
    for name in ("libselected", "Libother"):
        directory = root / name
        directory.mkdir()
        (directory / "pyproject.toml").write_bytes(metadata.format(name.lower()).encode())
    result = run_command("uv", ["workspace", "list", "--paths", "--offline", "--no-config"], cwd=root, env=uv_environment(root / "cache"))
    native = {Path(line) for line in result.stdout.splitlines()}
    assert native == {root, root / "libselected"}
    assert {manifest.parent for manifest in dependency_policy.project_manifests(root, "python")} == native


COMMIT = "a" * 40
DIGEST = "b" * 64
PYTHON_URL = "https://files.pythonhosted.org/packages/fixture/sample_pkg-1.2.3-py3-none-any.whl"
PYTHON_API = "https://pypi.org/pypi/sample-pkg/1.2.3/json"
CARGO_API = "https://crates.io/api/v1/crates/sample-crate/1.2.3"
REGISTRY_ADDRESS = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.1", 443))


def registry_socket():
    return SimpleNamespace(connect=Recorder(), close=Recorder(), settimeout=Recorder(), setsockopt=Recorder(), sendall=Recorder())


class Provider:
    """Serve registered registry and GitHub responses offline, recording each requested URL in order."""

    def __init__(self) -> None:
        self.responses: dict[str, bytes] = {}
        self.calls: list[str] = []

    def put(self, url: str, value: object) -> None:
        self.responses[url] = json.dumps(value).encode()

    def read(self, url: str, /) -> bytes:
        self.calls.append(url)
        if url not in self.responses:
            raise ValueError("provider unavailable or source missing")
        return self.responses[url]

    def python(self, **changes: object) -> None:
        upload = {
            "filename": "sample_pkg-1.2.3-py3-none-any.whl",
            "url": PYTHON_URL,
            "size": 12,
            "digests": {"sha256": DIGEST},
            "yanked": False,
            "packagetype": "bdist_wheel",
        }
        upload.update(changes)
        self.put(PYTHON_API, {"info": {"name": "sample-pkg", "version": "1.2.3"}, "urls": [upload]})

    def cargo(self, **changes: object) -> None:
        data = {"crate": "sample-crate", "num": "1.2.3", "yanked": False, "checksum": DIGEST, "crate_size": 12}
        data.update(changes)
        self.put(CARGO_API, {"version": data})

    def git(self, ecosystem: str, *, directory: str = ".", commit: str = COMMIT) -> None:
        self.put("https://api.github.com/repos/example/upstream", {"full_name": "example/upstream"})
        self.put(f"https://api.github.com/repos/example/upstream/git/commits/{commit}", {"sha": commit, "tree": {"sha": "c" * 40}})
        manifest = "project" if ecosystem == "python" else "package"
        name = "sample-pkg" if ecosystem == "python" else "sample-crate"
        filename = "pyproject.toml" if ecosystem == "python" else "Cargo.toml"
        path = filename if directory == "." else f"{directory}/{filename}"
        payload = f'[{manifest}]\nname="{name}"\nversion="1.2.3"\n'.encode()
        self.responses[f"https://raw.githubusercontent.com/example/upstream/{commit}/{path}"] = payload
        self.put(
            f"https://api.github.com/repos/example/upstream/git/trees/{'c' * 40}?recursive=1",
            {
                "sha": "c" * 40,
                "truncated": False,
                "tree": [{"path": path, "type": "blob", "mode": "100644", "sha": hashlib.sha1(f"blob {len(payload)}\0".encode() + payload).hexdigest()}],
            },
        )


class TestSources:
    def test_lock_variants_require_the_evidence_for_their_source(self):
        python = RegistryRelease("python", "sample", "1.2.3")
        cargo = RegistryRelease("cargo", "sample", "1.2.3")
        with pytest.raises(ValueError, match="at least one artifact"):
            dependency_graphs.LockedPythonDependency(python, ())
        with pytest.raises(ValueError, match="Cargo release"):
            dependency_graphs.LockedCargoDependency(python, "a" * 64)
        with pytest.raises(ValueError, match="SHA-256"):
            dependency_graphs.LockedCargoDependency(cargo, "")
        assert dependency_graphs.LockedCargoDependency(cargo, "a" * 64).version == cargo.version

    def test_registry_request_observer_errors_are_not_transport_failures(self, subtests) -> None:
        for url in (PYTHON_API, CARGO_API):
            for failure in (TimeoutError("observer timeout"), ConnectionError("observer disconnected"), OSError("observer unavailable")):
                with subtests.test(url=url, failure=type(failure).__name__):
                    events = []

                    def observe(event: dict[str, object]) -> None:
                        events.append(event["event"])
                        if event["event"] == "request":
                            raise failure

                    progress = DependencyProgress(mode="none", observer=observe)
                    transport = Recorder(returns(b"{}"))
                    sleep = Recorder()
                    with (
                        attribute(_registry_requests, "_requested_at", None),
                        pytest.raises(type(failure)) as rejected,
                        reporting(progress, "fixture"),
                    ):
                        _registry_requests.read_registry(url, limit=1024, transport=transport, clock=lambda: 0.0, sleep=sleep)
                    assert rejected.value is failure
                    assert events == ["started", "request", "failed"]
                    assert (progress.requests, progress.retries) == (1, 0)
                    assert not transport.calls
                    assert not sleep.calls
                    assert not _registry_requests._LOCK.locked()

    def test_registry_retries_only_temporary_dns_failures(self, subtests) -> None:
        for wrapped in (False, True):
            for code in (socket.EAI_AGAIN, socket.EAI_NONAME):
                with subtests.test(wrapped=wrapped, code=code):
                    now = [0.0]
                    failure = socket.gaierror(code, "private resolver detail")
                    error = urllib.error.URLError(failure) if wrapped else failure

                    def sleep(seconds: float) -> None:
                        now[0] += seconds

                    with attribute(
                        _registry_requests, "_request", Recorder((scripted([error, b"{}"]) if code == socket.EAI_AGAIN else raises(error)))
                    ) as request:
                        if code == socket.EAI_AGAIN:
                            assert _registry_requests.read_registry(PYTHON_API, limit=1024, clock=lambda: now[0], sleep=sleep) == b"{}"
                            assert (len(request.calls), now[0]) == (2, 1.0)
                        else:
                            with pytest.raises(ValueError, match="availability is unproven") as rejected:
                                _registry_requests.read_registry(PYTHON_API, limit=1024, clock=lambda: now[0], sleep=sleep)
                            assert "private resolver detail" not in str(rejected.value)
                            assert (len(request.calls), now[0]) == (1, 0.0)
            now = [0.0]
            temporary = socket.gaierror(socket.EAI_AGAIN, "private")
            with attribute(_registry_requests, "_request", Recorder((raises(urllib.error.URLError(temporary)) if wrapped else raises(temporary)))) as request:
                with pytest.raises(ValueError, match="three attempts"):
                    _registry_requests.read_registry(PYTHON_API, limit=1024, clock=lambda: now[0], sleep=sleep)
                assert len(request.calls) == 3

    def test_progress_observer_failures_restore_context(self) -> None:
        def fail(event: dict[str, object]) -> None:
            raise RuntimeError("observer unavailable")

        def scenario() -> None:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                with pytest.raises(RuntimeError, match="observer unavailable"):
                    check_release_dependencies(root, progress=DependencyProgress(mode="none", observer=fail))
                assert check_release_dependencies(root) == ()

        contextvars.copy_context().run(scenario)

    @pytest.mark.parametrize("report_error", [RuntimeError, KeyboardInterrupt, SystemExit])
    def test_failed_progress_preserves_verification_and_interruption(self, report_error) -> None:
        primary = ValueError("original verification failure")
        secondary = report_error("observer unavailable")

        def fail_on_error(event: dict[str, object]) -> None:
            if event["event"] == "failed":
                raise secondary

        def verify():
            with reporting(DependencyProgress(mode="none", observer=fail_on_error), "fixture"):
                raise primary

        if isinstance(secondary, Exception):
            with pytest.raises(ValueError, match="original verification failure") as caught:
                verify()
            assert caught.value is primary
            assert "Dependency failure progress could not be emitted." in primary.__notes__
        else:
            with pytest.raises(BaseExceptionGroup) as group:
                verify()
            assert group.value.exceptions == (primary, secondary)

    def test_progress_observer_cannot_rewrite_serialized_event(self) -> None:
        stream = io.StringIO()
        progress = DependencyProgress(mode="json", stream=stream, observer=dict.clear)
        with reporting(progress, "fixture"):
            pass
        assert [json.loads(line)["event"] for line in stream.getvalue().splitlines()] == ["started", "completed"]

    def test_registry_pacing_lock_wait_consumes_retry_budget(self) -> None:
        now = [0.0]

        def acquire(*, timeout: float) -> bool:
            now[0] += timeout
            return False

        lock = SimpleNamespace(acquire=Recorder(acquire), release=Recorder())
        with (
            attribute(_registry_requests, "_LOCK", lock),
            attribute(_registry_requests, "_requested_at", None),
            attribute(_registry_requests, "_request", Recorder(returns(b"{}"))) as request,
        ):
            with pytest.raises(ValueError, match="60-second"):
                _registry_requests.read_registry(CARGO_API, limit=1024, clock=lambda: now[0])
        assert now[0] == 60.0
        assert lock.acquire.calls == [expected_call(timeout=60.0)]
        assert not lock.release.calls
        assert not request.calls

    def test_registry_retries_are_bounded_paced_and_reported_without_secrets(self) -> None:
        now = [0.0]
        calls = []
        events = []
        stream = io.StringIO()
        progress = DependencyProgress(mode="json", stream=stream, observer=events.append, clock=lambda: now[0])

        def sleep(seconds: float) -> None:
            now[0] += seconds

        headers = Message()
        headers["Retry-After"] = "2"
        response = io.BytesIO(b"secret response")
        failure = urllib.error.HTTPError(CARGO_API, 429, "secret detail", headers, response)

        def transport(url: str, timeout: float, limit: int) -> bytes:
            calls.append((url, now[0], timeout, limit))
            if len(calls) == 1:
                raise failure
            if len(calls) == 2:
                raise TimeoutError("signed?token=SECRET")
            return self.provider.responses[url]

        with attribute(_registry_requests, "_requested_at", None), reporting(progress, "fixture"):
            payload = _registry_requests.read_registry(CARGO_API, limit=1024, transport=transport, clock=lambda: now[0], sleep=sleep)
        assert payload == self.provider.responses[CARGO_API]
        assert [row[1] for row in calls] == [0.0, 2.0, 4.0]
        assert response.closed
        assert (progress.requests, progress.retries) == (3, 2)
        assert "secret" not in stream.getvalue().lower()
        assert "SECRET" not in stream.getvalue()
        assert events[-1]["event"] == "completed"
        assert events[0]["total"] is None
        assert "eta_seconds" not in events[-1]

    def test_registry_retry_observer_can_use_the_remaining_backoff_budget(self) -> None:
        now = 0.0

        def transport(_url: str, _timeout: float, _limit: int) -> bytes:
            nonlocal now
            now = 1.5
            raise TimeoutError

        def observe(event: dict[str, object]) -> None:
            nonlocal now
            if event["event"] == "retry":
                now += 1.0

        sleep = Recorder()
        progress = DependencyProgress(mode="none", observer=observe)
        with (
            temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "3"}),
            reporting(progress, "fixture"),
            pytest.raises(ValueError, match="3-second retry budget"),
        ):
            _registry_requests.read_registry(PYTHON_API, limit=1024, transport=transport, clock=lambda: now, sleep=sleep)
        assert (progress.requests, progress.retries) == (1, 1)
        assert now == 2.5
        assert not sleep.calls

    def test_registry_retry_deadline_and_permanent_failures(self) -> None:
        now = [0.0]
        timeouts = []

        def sleep(seconds: float) -> None:
            now[0] += seconds

        def transport(url: str, timeout: float, limit: int) -> bytes:
            timeouts.append(timeout)
            now[0] += timeout
            raise TimeoutError("private detail")

        with pytest.raises(ValueError, match="60-second"):
            _registry_requests.read_registry(PYTHON_API, limit=1024, transport=transport, clock=lambda: now[0], sleep=sleep)
        assert timeouts == [30.0, 29.0]
        assert now[0] == 60.0
        for status in (301, 400, 401, 403, 404, 422):
            response = io.BytesIO()
            failure = urllib.error.HTTPError(PYTHON_API, status, "secret", Message(), response)
            with attribute(_registry_requests, "_request", Recorder(raises(failure))) as request, pytest.raises(ValueError, match=f"HTTP {status}") as rejected:
                dependency_sources.HttpSourceProvider().read(PYTHON_API)
            assert len(request.calls) == 1
            assert "secret" not in str(rejected.value)
            assert response.closed
        for value in (b"malformed", json.dumps({"info": {"name": "wrong", "version": "1.2.3"}}).encode()):
            with attribute(_registry_requests, "_request", Recorder(returns(value))) as request, pytest.raises(ValueError):
                verify_source(RegistryRelease("python", "sample-pkg", "1.2.3"))
            assert len(request.calls) == 1
        for url in ("https://user:SECRET@pypi.org/x", PYTHON_API + "?token=SECRET"):
            with attribute(_registry_requests, "_request", Recorder()) as request, pytest.raises(ValueError):
                _registry_requests.read_registry(url, limit=1024)
            assert not request.calls

    def test_registry_404_requires_an_on_time_exact_response(self, subtests) -> None:
        for elapsed in (4.0, 5.0):
            with subtests.test(elapsed=elapsed):
                now = [0.0]
                response = io.BytesIO()
                missing = urllib.error.HTTPError(PYTHON_API, 404, "not found", Message(), response)

                def transport(*_args):
                    now[0] = elapsed
                    raise missing

                with temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "5"}):
                    if elapsed == 4.0:
                        with pytest.raises(urllib.error.HTTPError) as failure:
                            _registry_requests.read_registry(PYTHON_API, limit=32, transport=transport, clock=lambda: now[0])
                        assert failure.value is missing
                    else:
                        with pytest.raises(registry.TransientRegistryError, match="total download budget exhausted"):
                            _registry_requests.read_registry(PYTHON_API, limit=32, transport=transport, clock=lambda: now[0])
                assert response.closed

    def test_registry_budget_applies_to_progressing_artifacts_and_stalled_responses(self) -> None:
        now = [0.0]

        class Response(io.BytesIO):
            status = 200

            def __init__(self, url: str, *, stall: bool = False):
                super().__init__(b"wheel")
                self.url = url
                self.stall = stall

            @override
            def read1(self, size=-1) -> bytes:
                chunk = super().read1(min(size, 1))
                if self.stall:
                    now[0] += 30
                    raise TimeoutError("private connection data")
                if chunk:
                    now[0] += 13
                return chunk

        def read(url: str) -> bytes:
            return _registry_requests.read_registry(url, limit=16, clock=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay))

        with substitute("research_repo_tools._registry_requests._OPENER.open", Recorder(returns(Response(PYTHON_URL)))) as opener:
            with temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "90"}):
                assert read(PYTHON_URL) == b"wheel"
            assert now[0] == 65.0
            assert opener.calls[-1].kwargs["timeout"] == 30.0

        now[0] = 0.0
        with (
            substitute("research_repo_tools._registry_requests._OPENER.open", Recorder(returns(Response(PYTHON_URL)))) as opener,
            temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "60"}),
            pytest.raises(ValueError, match=r"files.pythonhosted.org sample_pkg.*total download budget exhausted"),
        ):
            read(PYTHON_URL)
        assert len(opener.calls) == 1

        now[0] = 0.0
        with (
            substitute("research_repo_tools._registry_requests._OPENER.open", Recorder(lambda *_args, **_kwargs: Response(PYTHON_API, stall=True))) as opener,
            temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "120"}),
            pytest.raises(ValueError, match=r"pypi.org sample-pkg/1.2.3.*stalled body read") as failure,
        ):
            read(PYTHON_API)
        assert len(opener.calls) == 3
        assert "private" not in str(failure.value)

    def test_registry_deadline_bounds_raw_reads_inside_http_framing(self, subtests) -> None:
        from research_repo_tools import registry

        headers = b"HTTP/1.1 200 OK\r\nConnection: close\r\nTransfer-Encoding: chunked\r\n"
        for phase, fragments in (
            ("headers", [(20, b"HTTP/1.1 200 OK\r\n"), (20, b"Connection: close\r\n"), (21, b"\r\n")]),
            ("chunk header", [(0, headers + b"\r\n"), (20, b"5;"), (20, b"option="), (21, b"value\r\nwheel\r\n0\r\n\r\n")]),
        ):
            with subtests.test(phase=phase):
                now = [0.0]
                reads = []
                records = iter(fragments)
                sock = registry_socket()

                class Network(io.RawIOBase):
                    @override
                    def readable(self):
                        return True

                    @override
                    def readinto(self, buffer):
                        timeout = sock.settimeout.calls[-1].args[0]
                        reads.append(timeout)
                        delay, payload = next(records, (0, b""))
                        now[0] += min(delay, timeout)
                        if delay > timeout:
                            raise TimeoutError("socket inactivity")
                        buffer[: len(payload)] = payload
                        return len(payload)

                stream = Network()
                sock.makefile = returns(io.BufferedReader(stream))
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}), _registry_requests.RegistryHTTPSHandler(), _registry_requests._NoRedirectHandler()
                )
                with (
                    attribute(_registry_requests, "_OPENER", opener),
                    attribute(socket, "getaddrinfo", returns([REGISTRY_ADDRESS])),
                    attribute(socket, "socket", returns(sock)),
                    attribute(ssl.SSLContext, "wrap_socket", returns(sock)),
                    temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "60"}),
                    pytest.raises(registry.TransientRegistryError, match="total download budget exhausted"),
                ):
                    _registry_requests.read_registry(PYTHON_URL, limit=32, clock=lambda: now[0])
                assert sock.connect.calls == [expected_call(REGISTRY_ADDRESS[-1])]
                assert now[0] == 60.0
                assert reads[-1] == 20.0
                assert stream.closed

    def test_registry_deadline_recalculates_after_dns_and_between_tcp_addresses(self) -> None:
        now = [0.0]
        first, second = registry_socket(), registry_socket()
        other_address = (*REGISTRY_ADDRESS[:-1], ("192.0.2.2", 443))
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _registry_requests.RegistryHTTPSHandler(), _registry_requests._NoRedirectHandler()
        )

        def lookup(*_args):
            now[0] += 1
            return [REGISTRY_ADDRESS, other_address, REGISTRY_ADDRESS]

        def refuse(_address):
            now[0] += 2
            raise ConnectionRefusedError

        def timeout(_address):
            now[0] += second.settimeout.calls[-1].args[0]
            raise TimeoutError

        first.connect.action = refuse
        second.connect.action = timeout
        with (
            attribute(_registry_requests, "_OPENER", opener),
            attribute(socket, "getaddrinfo", lookup),
            attribute(socket, "socket", Recorder(scripted([first, second]))) as create_socket,
            temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "5"}),
            pytest.raises(registry.TransientRegistryError, match="total download budget exhausted"),
        ):
            _registry_requests.read_registry(PYTHON_URL, limit=32, clock=lambda: now[0])
        assert (now[0], len(create_socket.calls)) == (5, 2)
        assert first.settimeout.calls == [expected_call(4)]
        assert second.settimeout.calls == [expected_call(2)]
        assert len(first.close.calls) == 1
        assert len(second.close.calls) == 1

    def test_registry_deadline_returns_while_native_dns_is_blocked(self) -> None:
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _registry_requests.RegistryHTTPSHandler(), _registry_requests._NoRedirectHandler()
        )

        def lookup(*_args):
            started.set()
            release.wait(5)
            finished.set()
            return [REGISTRY_ADDRESS]

        try:
            with (
                attribute(_registry_requests, "_OPENER", opener),
                attribute(socket, "getaddrinfo", lookup),
                attribute(socket, "socket", Recorder()) as connect,
                temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "1"}),
                pytest.raises(registry.TransientRegistryError, match="total download budget exhausted"),
            ):
                _registry_requests.read_registry(PYTHON_URL, limit=32)
            assert started.is_set()
            assert not finished.is_set()
            assert not connect.calls
        finally:
            release.set()
            if started.is_set():
                assert finished.wait(5)

    def test_registry_resolver_releases_its_slot_once_after_interrupted_start(self, subtests) -> None:
        for worker_first in (False, True):
            with subtests.test(worker_first=worker_first):
                callbacks = []
                slots = threading.BoundedSemaphore(1)

                def make_thread(*, target, daemon):
                    assert daemon
                    callbacks.append(target)

                    def start():
                        if worker_first:
                            target()
                        raise KeyboardInterrupt

                    return SimpleNamespace(start=start)

                with (
                    attribute(_registry_requests, "_DNS_SLOTS", slots),
                    attribute(_registry_requests.threading, "Thread", make_thread),
                    attribute(_registry_requests.socket, "getaddrinfo", Recorder(returns([REGISTRY_ADDRESS]))) as lookup,
                ):
                    with pytest.raises(KeyboardInterrupt):
                        _registry_requests._resolve_addresses(("pypi.org", 443), 1, lambda: 1)
                    if not worker_first:
                        callbacks[0]()
                    assert len(lookup.calls) == int(worker_first)
                assert slots.acquire(blocking=False)
                slots.release()

    def test_registry_deadline_refreshes_after_proxy_connect_before_tls(self) -> None:
        now = [0.0]
        proxy_timeouts = []
        sock = registry_socket()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"https": "http://proxy.example.invalid:8080"}),
            _registry_requests.RegistryHTTPSHandler(),
            _registry_requests._NoRedirectHandler(),
        )

        class ProxyResponse(io.RawIOBase):
            @override
            def readable(self):
                return True

            @override
            def readinto(self, buffer):
                proxy_timeouts.append(sock.settimeout.calls[-1].args[0])
                now[0] += 4
                payload = b"HTTP/1.1 200 Connection established\r\n\r\n"
                buffer[: len(payload)] = payload
                return len(payload)

        sock.makefile = returns(io.BufferedReader(ProxyResponse()))

        def handshake(_socket, *, server_hostname):
            assert server_hostname == "files.pythonhosted.org"
            now[0] += sock.settimeout.calls[-1].args[0]
            raise TimeoutError

        with (
            attribute(_registry_requests, "_OPENER", opener),
            attribute(urllib.request, "proxy_bypass", returns(False)),
            attribute(socket, "getaddrinfo", Recorder(returns([REGISTRY_ADDRESS]))) as lookup,
            attribute(socket, "socket", returns(sock)),
            attribute(ssl.SSLContext, "wrap_socket", Recorder(handshake)) as wrap,
            temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "5"}),
            pytest.raises(registry.TransientRegistryError, match="total download budget exhausted"),
        ):
            _registry_requests.read_registry(PYTHON_URL, limit=32, clock=lambda: now[0])
        assert now[0] == 5
        assert proxy_timeouts == [5]
        assert lookup.calls[-1].args[:2] == ("proxy.example.invalid", 8080)
        assert len(wrap.calls) == 1
        assert len(sock.close.calls) == 1

    def test_registry_deadline_refreshes_after_tls_before_request_write(self) -> None:
        now = [0.0]
        write_timeouts = []
        sock = registry_socket()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _registry_requests.RegistryHTTPSHandler(), _registry_requests._NoRedirectHandler()
        )

        def handshake(_socket, *, server_hostname):
            assert server_hostname == "files.pythonhosted.org"
            now[0] += 4
            return sock

        def send(_data):
            timeout = sock.settimeout.calls[-1].args[0]
            write_timeouts.append(timeout)
            now[0] += timeout
            raise TimeoutError

        sock.sendall.action = send
        with (
            attribute(_registry_requests, "_OPENER", opener),
            attribute(socket, "getaddrinfo", returns([REGISTRY_ADDRESS])),
            attribute(socket, "socket", returns(sock)),
            attribute(ssl.SSLContext, "wrap_socket", staticmethod(handshake)),
            temporary_mapping(os.environ, {"RRT_REGISTRY_TIMEOUT_SECONDS": "5"}),
            pytest.raises(registry.TransientRegistryError, match="total download budget exhausted"),
        ):
            _registry_requests.read_registry(PYTHON_URL, limit=32, clock=lambda: now[0])
        assert write_timeouts == [1]
        assert now[0] == 5
        assert len(sock.close.calls) == 1

    def test_retry_after_bound_and_failed_progress_do_not_leak_provider_details(self) -> None:
        events = []
        progress = DependencyProgress(mode="none", observer=events.append)
        headers = Message()
        headers["Retry-After"] = "600"
        failure = urllib.error.HTTPError(PYTHON_API, 503, "SECRET", headers, io.BytesIO())
        with (
            attribute(_registry_requests, "_request", Recorder(raises(failure))) as request,
            pytest.raises(ValueError, match="retry bound"),
            reporting(progress, "fixture"),
        ):
            dependency_sources.HttpSourceProvider().read(PYTHON_API)
        assert len(request.calls) == 1
        assert events[-1]["event"] == "failed"
        assert "SECRET" not in json.dumps(events)

    @pytest.fixture(autouse=True)
    def prepare_sources(self, resources) -> None:
        resources.enter_context(temporary_mapping(os.environ, {}))
        os.environ.pop("RRT_REGISTRY_TIMEOUT_SECONDS", None)
        self.provider = Provider()
        self.provider.python()
        self.provider.cargo()

    def test_validated_variants_and_verified_immutable_result(self, subtests) -> None:
        python = parse_source({"ecosystem": "python", "package": "Sample_Pkg", "version": "1.2.3"})
        assert python == RegistryRelease("python", "sample-pkg", "1.2.3")
        for source in (python, RegistryRelease("cargo", "sample-crate", "1.2.3")):
            with subtests.test(source=source):
                proof = verify_source(source, provider=self.provider, release=True)
                assert proof.source == source
                assert proof.version == "1.2.3"
                assert proof.artifacts[0].sha256 == DIGEST
                with pytest.raises(FrozenInstanceError):
                    setattr(proof, "version", "9.0.0")
        with pytest.raises(TypeError, match="verify_source"):
            VerifiedSource()

    def test_explicit_provider_is_selected_even_when_falsey(self) -> None:
        class OfflineProvider(Provider):
            def __bool__(self) -> bool:
                return False

        provider = OfflineProvider()
        provider.python()
        with attribute(dependency_sources.HttpSourceProvider, "read", raises(AssertionError("unexpected HTTP lookup"))):
            verified = verify_source(RegistryRelease("python", "sample-pkg", "1.2.3"), provider=provider)
        assert verified.artifacts[0].sha256 == DIGEST
        assert provider.calls == [PYTHON_API]

    def test_index_artifact_replacement_preserves_authority_and_metadata_identity(self):
        from dataclasses import asdict, replace

        source = dependency_sources.IndexedRelease("python", "sample-pkg", "1.2.3", "test", "https://index.example/simple", ("wheels.example",))
        url = PYTHON_URL.replace("files.pythonhosted.org", "wheels.example")
        filename = url.rsplit("/", 1)[1]
        self.provider.responses[source.url + "/sample-pkg/"] = f'<a href="{url}#sha256={DIGEST}">{filename}</a>'.encode()
        proof = verify_source(source, provider=self.provider)
        (artifact,) = proof.artifacts
        assert artifact.size is None and artifact.index_source == source
        assert replace(artifact) == artifact
        assert replace(artifact, size=12).index_source == source
        with pytest.raises(ValueError, match="registry URL"):
            replace(artifact, url=PYTHON_URL)
        with pytest.raises(ValueError, match="positive byte size"):
            replace(artifact, index_source=None)
        record = {"filename": filename, "url": url, "sha256": DIGEST, "size": None}
        original = {"source": asdict(source), "version": source.version, "artifacts": [record]}
        assert proof.metadata_sha256 == hashlib.sha256(json.dumps(original, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    @pytest.fixture
    def simple_index(self):
        source = dependency_sources.IndexedRelease("python", "sample-pkg", "1.2.3", "test", "https://index.example/simple", ("files.pythonhosted.org",))
        return source, source.url + "/sample-pkg/", PYTHON_URL.rsplit("/", 1)[1]

    def test_simple_api_versions_gate_both_metadata_formats(self, simple_index, subtests) -> None:
        source, page, filename = simple_index
        anchor = f'<a href="{PYTHON_URL}#sha256={DIGEST}">{filename}</a>'
        upload = {"filename": filename, "url": PYTHON_URL, "hashes": {"sha256": DIGEST}, "size": 123}
        for version in (None, "1.4", "2.0", "1.2a1"):
            meta = {} if version is None else {"meta": {"api-version": version}}
            header = "" if version is None else f'<meta name="pypi:repository-version" content="{version}">'
            for payload in ((header + anchor).encode(), json.dumps({"name": "sample-pkg", "files": [upload]} | meta).encode()):
                with subtests.test(version=version, format=payload[:1]):
                    self.provider.responses[page] = payload
                    if version in (None, "1.4"):
                        assert verify_source(source, provider=self.provider).artifacts[0].sha256 == DIGEST
                    else:
                        with pytest.raises(ValueError, match="unsupported Simple API version"):
                            verify_source(source, provider=self.provider)

    def test_simple_html_ignores_placeholders_and_rejects_wheels_without_links(self, simple_index, subtests) -> None:
        source, page, filename = simple_index
        wheel = f'<a href="{PYTHON_URL}#sha256={DIGEST.upper()}">{filename}</a>'
        self.provider.responses[page] = ('<a id="top"></a><a id="intro">Introduction</a><a href="">Back to top</a>' + wheel).encode()
        (artifact,) = verify_source(source, provider=self.provider).artifacts
        assert (artifact.filename, artifact.sha256, artifact.size) == (filename, DIGEST, None)
        for malformed in (f"<a>{filename}</a>", f'<a href="">{filename}</a>'):
            with subtests.test(malformed=malformed):
                self.provider.responses[page] = (malformed + wheel).encode()
                with pytest.raises(ValueError, match="Simple artifact link"):
                    verify_source(source, provider=self.provider)

    def test_simple_wheel_urls_reject_whitespace_before_url_parsing(self, simple_index, subtests) -> None:
        source, page, filename = simple_index
        for url in (" " + PYTHON_URL, PYTHON_URL.replace("files.", "files.\t"), PYTHON_URL.replace(filename, "\n" + filename)):
            href = f"{url}#sha256={DIGEST}"
            upload = {"filename": filename, "url": href, "hashes": {"sha256": DIGEST}}
            for payload in (f'<a href="{href}">{filename}</a>'.encode(), json.dumps({"name": "sample-pkg", "files": [upload]}).encode()):
                with subtests.test(url=url, format=payload[:1]):
                    self.provider.responses[page] = payload
                    with pytest.raises(ValueError, match="whitespace or control characters"):
                        verify_source(source, provider=self.provider)

    def test_simple_json_wheel_size_depends_on_the_declared_version(self, simple_index, subtests) -> None:
        source, page, filename = simple_index
        upload = {"filename": filename, "url": PYTHON_URL, "hashes": {"sha256": DIGEST}}
        for version in ("1.0", "1.1", "1.10"):
            for fields in ({}, {"size": None}, {"size": False}, {"size": 0}, {"size": 81}):
                with subtests.test(version=version, fields=fields):
                    self.provider.put(page, {"name": "sample-pkg", "meta": {"api-version": version}, "files": [upload | fields]})
                    size = fields.get("size")
                    if size == 81 or (version == "1.0" and size is None):
                        (artifact,) = verify_source(source, provider=self.provider).artifacts
                        assert artifact.size == size
                    else:
                        with pytest.raises(ValueError, match="size"):
                            verify_source(source, provider=self.provider)

    def test_simple_json_hash_fragments_bind_the_selected_download(self, simple_index, subtests) -> None:
        source, page, filename = simple_index
        hashes = {"sha256": DIGEST, "sha512": "c" * 128}
        for href, declared, error in (
            (PYTHON_URL + "#sha256=" + DIGEST, hashes, None),
            (PYTHON_URL, {"sha256": DIGEST.upper()}, None),
            (PYTHON_URL + "#sha256=" + DIGEST, {"sha256": DIGEST.upper()}, None),
            (PYTHON_URL + "#sha256=" + DIGEST.upper(), hashes, None),
            (PYTHON_URL + "#sha512=" + hashes["sha512"], hashes, None),
            (PYTHON_URL + "#sha512=" + hashes["sha512"].upper(), hashes, None),
            (PYTHON_URL + "#sha256=" + "a" * 64, hashes, "fragment differs"),
            (PYTHON_URL + "#sha256=" + "A" * 64, {"sha256": DIGEST.upper()}, "fragment differs"),
            (PYTHON_URL + "#sha256=" + "Z" * 64, {"sha256": "Z" * 64}, "fragment differs"),
            (PYTHON_URL, {"sha256": "B" * 62}, "Simple wheel SHA-256"),
            (PYTHON_URL, {"sha256": "BB " * 32}, "Simple wheel SHA-256"),
            (PYTHON_URL + "#sha256=" + DIGEST, {}, "fragment differs"),
            (PYTHON_URL + "#sha512=" + hashes["sha512"], {"sha512": hashes["sha512"]}, "Simple wheel SHA-256"),
            (PYTHON_URL + "?mirror=1#sha256=" + DIGEST, hashes, "supported registry URL"),
            (PYTHON_URL.replace("files.pythonhosted.org", "other.example") + "#sha256=" + DIGEST, hashes, "supported registry URL"),
        ):
            with subtests.test(href=href, hashes=declared):
                self.provider.put(page, {"name": "sample-pkg", "files": [{"filename": filename, "url": href, "hashes": declared}]})
                if error:
                    with pytest.raises(ValueError, match=error):
                        verify_source(source, provider=self.provider)
                else:
                    (wheel,) = verify_source(source, provider=self.provider).artifacts
                    assert (wheel.url, wheel.sha256) == (PYTHON_URL, DIGEST)

    def test_simple_json_filename_is_independent_of_an_authorized_download_path(self, simple_index) -> None:
        source, page, filename = simple_index
        url = "https://files.pythonhosted.org/download/42"
        record = {"filename": filename, "url": url, "hashes": {"sha256": DIGEST}}
        self.provider.put(page, {"meta": {"api-version": "1.0"}, "name": "sample-pkg", "files": [record]})
        (wheel,) = verify_source(source, provider=self.provider).artifacts
        assert (wheel.filename, wheel.url, wheel.sha256) == (filename, url, DIGEST)
        self.provider.put(page, {"meta": {"api-version": "1.0"}, "name": "sample-pkg", "files": [record | {"url": "https://unlisted.example/download/42"}]})
        with pytest.raises(ValueError, match="supported registry URL"):
            verify_source(source, provider=self.provider)
        self.provider.responses[page] = f'<a href="{url}#sha256={DIGEST}">{filename}</a>'.encode()
        with pytest.raises(ValueError, match="filename differs"):
            verify_source(source, provider=self.provider)

    def test_floating_competing_and_unsupported_selectors_fail_before_lookup(self, subtests) -> None:
        baseline = {"ecosystem": "cargo", "package": "sample-crate", "github": "example/upstream", "commit": COMMIT}
        for changes in (
            {"commit": "main"},
            {"commit": COMMIT[:12]},
            {"directory": "work/NUL.txt"},
            {"directory": ".git/refs"},
            {"directory": "aux."},
            {"version": "1.2.3"},
            {"branch": "main"},
            {"github": "https://github.com/example/upstream"},
            {"directory": "../escape"},
            {"directory": "fixtures:old"},
            {"registry": "private"},
        ):
            with subtests.test(changes=changes), pytest.raises(ValueError):
                parse_source({**baseline, **changes})
        for version in ("^1.2", "1.2", "01.2.3", "1.2.3-01"):
            with subtests.test(version=version), pytest.raises(ValueError):
                RegistryRelease("cargo", "sample-crate", version)
        for version in ("~=1.2", "1.2.*", "1.2.3+local", "v1.2.3"):
            with subtests.test(version=version), pytest.raises(ValueError):
                RegistryRelease("python", "sample-pkg", version)
        assert self.provider.calls == []

    def test_commit_verification_requires_repository_commit_and_package(self, subtests) -> None:
        for ecosystem, name in (("python", "sample-pkg"), ("cargo", "sample-crate")):
            self.provider.git(ecosystem)
            source = GitCommit(ecosystem, name, "example/upstream", COMMIT)
            proof = verify_source(source, provider=self.provider)
            assert proof.version == "1.2.3"
            assert proof.artifacts == ()
            self.provider.calls.clear()
            with pytest.raises(ValueError, match="development-only"):
                verify_source(source, provider=self.provider, release=True)
            assert self.provider.calls == []
            for url, replacement in (
                ("https://api.github.com/repos/example/upstream", b'{"full_name":"other/repo"}'),
                (f"https://api.github.com/repos/example/upstream/git/commits/{COMMIT}", b'{"sha":"bbbb"}'),
            ):
                original = self.provider.responses[url]
                self.provider.responses[url] = replacement
                with subtests.test(url=url), pytest.raises(ValueError):
                    verify_source(source, provider=self.provider)
                self.provider.responses[url] = original
            wrong = GitCommit(ecosystem, "wrong-package", "example/upstream", COMMIT)
            with pytest.raises(ValueError, match="different package"):
                verify_source(wrong, provider=self.provider)

    def test_registry_rejections_are_distinct_and_retryable(self, subtests) -> None:
        python = RegistryRelease("python", "sample-pkg", "1.2.3")
        cargo = RegistryRelease("cargo", "sample-crate", "1.2.3")
        for changes in (
            {"yanked": True},
            {"size": 0},
            {"size": True},
            {"url": "https://private.example/file.whl"},
            {"digests": {"sha256": "missing"}},
            {"filename": "different-1.2.3-py3-none-any.whl"},
        ):
            self.provider.python(**changes)
            with subtests.test(changes=changes), pytest.raises(ValueError):
                verify_source(python, provider=self.provider)
        self.provider.python()
        for changes in ({"yanked": True}, {"crate": "another"}, {"num": "1.2.4"}, {"checksum": "invalid"}, {"crate_size": 0}, {"description": "\ud800"}):
            self.provider.cargo(**changes)
            with subtests.test(changes=changes), pytest.raises(ValueError):
                verify_source(cargo, provider=self.provider)
        for payload in (b"{}", b'{"info":{},"info":{}}', b'{"version":NaN}', b"not json"):
            self.provider.responses[PYTHON_API] = payload
            with subtests.test(payload=payload), pytest.raises(ValueError):
                verify_source(python, provider=self.provider)
        self.provider.python()
        assert verify_source(python, provider=self.provider).version == "1.2.3"
        with pytest.raises(ValueError, match="missing"):
            verify_source(RegistryRelease("python", "sample-pkg", "9.9.9"), provider=self.provider)

    def test_verified_identity_ignores_mutable_provider_counters_but_binds_artifacts(self) -> None:
        source = RegistryRelease("cargo", "sample-crate", "1.2.3")
        before = verify_source(source, provider=self.provider)
        self.provider.cargo(downloads=4567)
        assert verify_source(source, provider=self.provider) == before
        self.provider.cargo(downloads=4568, checksum="d" * 64)
        assert verify_source(source, provider=self.provider) != before
        self.provider.git("python")
        git = GitCommit("python", "sample-pkg", "example/upstream", COMMIT)
        before = verify_source(git, provider=self.provider)
        self.provider.put("https://api.github.com/repos/example/upstream", {"full_name": "example/upstream", "stargazers_count": 42, "pushed_at": "changed"})
        assert verify_source(git, provider=self.provider) == before

    def test_cargo_workspace_versions_use_only_verified_nearest_manifests(self, subtests) -> None:
        for directory, parents, expected in (
            (".", {}, "1.2.3"),
            ("crates/member", {"Cargo.toml": b'[workspace.package]\nversion="2.0.0"\n'}, "2.0.0"),
            (
                "crates/member",
                {"Cargo.toml": b'[workspace.package]\nversion="3.0.0"\n', "crates/Cargo.toml": b'[workspace.package]\nversion="2.0.0"\n'},
                "2.0.0",
            ),
        ):
            with subtests.test(directory=directory, parents=parents):
                self.provider.git("cargo", directory=directory)
                path = "Cargo.toml" if directory == "." else f"{directory}/Cargo.toml"
                manifests = {**parents, path: b'[package]\nname="sample-crate"\nversion.workspace=true\n'}
                if directory == ".":
                    manifests[path] += b'[workspace.package]\nversion="1.2.3"\n'
                tree = []
                for member, payload in manifests.items():
                    self.provider.responses[f"https://raw.githubusercontent.com/example/upstream/{COMMIT}/{member}"] = payload
                    tree.append(
                        {"path": member, "type": "blob", "mode": "100644", "sha": hashlib.sha1(f"blob {len(payload)}\0".encode() + payload).hexdigest()}
                    )
                self.provider.put(
                    f"https://api.github.com/repos/example/upstream/git/trees/{'c' * 40}?recursive=1", {"sha": "c" * 40, "truncated": False, "tree": tree}
                )
                self.provider.calls.clear()
                proof = verify_source(GitCommit("cargo", "sample-crate", "example/upstream", COMMIT, directory), provider=self.provider)
                assert proof.version == expected
                raw_calls = [url for url in self.provider.calls if urlsplit(url).hostname == "raw.githubusercontent.com"]
                assert len(raw_calls) == len(manifests)

    def test_cargo_tree_allows_unrelated_git_filenames_but_rejects_malformed_paths(self, subtests) -> None:
        self.provider.git("cargo")
        source = GitCommit("cargo", "sample-crate", "example/upstream", COMMIT)
        url = f"https://api.github.com/repos/example/upstream/git/trees/{'c' * 40}?recursive=1"
        original = json.loads(self.provider.responses[url])
        entry = {"path": "fixtures/input:1.txt", "type": "blob", "mode": "100644", "sha": "d" * 40}
        self.provider.put(url, {**original, "tree": [*original["tree"], entry]})
        assert verify_source(source, provider=self.provider).version == "1.2.3"
        assert len(self.provider.calls) == 4
        for path in ("", ".", "../input", "/input", "nested//input", "nested/./input", "nested/../input", "input\0.txt", "Cargo.toml"):
            with subtests.test(path=path):
                self.provider.put(url, {**original, "tree": [*original["tree"], {**entry, "path": path}]})
                with pytest.raises(ValueError):
                    verify_source(source, provider=self.provider)

        manifest = b'[package]\nname="unrelated"\nversion="2.0.0"\n'
        member = "old:1/Cargo.toml"
        blob = {**entry, "path": member, "sha": hashlib.sha1(f"blob {len(manifest)}\0".encode() + manifest).hexdigest()}
        raw_url = f"https://raw.githubusercontent.com/example/upstream/{COMMIT}/old%3A1/Cargo.toml"
        self.provider.responses[raw_url] = manifest
        self.provider.put(url, {**original, "tree": [*original["tree"], blob]})
        assert verify_source(source, provider=self.provider).version == "1.2.3"
        assert raw_url in self.provider.calls
        self.provider.responses[raw_url] = manifest + b"# changed\n"
        with pytest.raises(ValueError, match="bytes differ"):
            verify_source(source, provider=self.provider)


class TestSourceWorkflows:
    @pytest.fixture(autouse=True)
    def prepare_source_workflows(self, resources) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="source café ")
        resources.callback(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.provider = Provider()
        self.provider.python()
        self.provider.cargo()
        resources.enter_context(
            temporary_mapping(
                os.environ,
                {
                    key: value
                    for key, value in os.environ.items()
                    if key in {"UV_RUN_RECURSION_DEPTH", "UV_TOOL_BIN_DIR", "UV_TOOL_DIR", "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN"}
                    or not key.upper().startswith(("UV_", "CARGO_", "RUST"))
                },
                clear=True,
            )
        )
        self.native = resources.enter_context(attribute(dependency_workflows, "check_native_graph", Recorder()))

        def fixture_configuration_paths(root: Path, ecosystem: dependency_sources.Ecosystem) -> tuple[Path, ...]:
            return tuple(path for path in dependency_policy.configuration_paths(root, ecosystem) if path.is_relative_to(self.root))

        for module in (dependency_graphs, dependency_workflows):
            resources.enter_context(attribute(module, "configuration_paths", fixture_configuration_paths))

    def policy(self, ecosystem: str, *, git: bool = False, directory: str = ".") -> None:
        name = "sample-pkg" if ecosystem == "python" else "sample-crate"
        selector = f'github="example/upstream"\ncommit="{COMMIT}"' if git else 'version="1.2.3"'
        if directory != ".":
            selector += f'\ndirectory="{directory}"'
        (self.root / "dependency-sources.toml").write_bytes(
            (f'schema=1\n[projects.main]\necosystem="{ecosystem}"\n[sources.upstream]\nproject="main"\npackage="{name}"\n{selector}\n').encode()
        )

    def python(self, *, git: bool = False, directory: str = ".") -> None:
        self.policy("python", git=git, directory=directory)
        (self.root / "pyproject.toml").write_bytes(
            b'# keep caf\xc3\xa9\r\n[project]\r\nname="consumer"\r\nversion="0.1.0"\r\nrequires-python=">=3.15"\r\n'
            b"dependencies=[\"sample-pkg[feature]==1.2.3; python_version >= '3.15'\"] # keep\r\n"
            b"[tool.uv]\r\npackage=false\r\n"
        )
        self.python_lock(git=git, directory=directory)
        self.provider.git("python", directory=directory)

    def python_lock(self, *, git: bool = False, root: Path | None = None, directory: str = ".") -> None:
        query = f"&subdirectory={directory}" if directory != "." else ""
        source = f'git="https://github.com/example/upstream.git?rev={COMMIT}{query}#{COMMIT}"' if git else 'registry="https://pypi.org/simple"'
        artifacts = "" if git else f'wheels=[{{url="{PYTHON_URL}",hash="sha256:{DIGEST}",size=12}}]\n'
        (root or self.root).joinpath("uv.lock").write_bytes(
            (
                f'version=1\nrevision=3\nrequires-python=">=3.15"\n[[package]]\nname="consumer"\nversion="0.1.0"\nsource={{virtual="."}}\n[[package]]\nname="sample-pkg"\nversion="1.2.3"\nsource={{{source}}}\n{artifacts}'
            ).encode()
        )

    def cargo(self, *, git: bool = False) -> None:
        self.policy("cargo", git=git)
        (self.root / "Cargo.toml").write_bytes(
            b'# retain\r\n[package]\r\nname="consumer"\r\nversion="0.1.0"\r\n[dependencies]\r\nrenamed={package="sample-crate",version="=1.2.3",features=["extra"],optional=true}\r\n'
        )
        self.cargo_lock(git=git)
        self.provider.git("cargo")

    def cargo_lock(self, *, git: bool = False, root: Path | None = None) -> None:
        source = f"git+https://github.com/example/upstream.git?rev={COMMIT}#{COMMIT}" if git else dependency_graphs.CRATES_IO
        checksum = "" if git else f'checksum="{DIGEST}"\n'
        (root or self.root).joinpath("Cargo.lock").write_bytes(
            (
                f'version=4\n[[package]]\nname="consumer"\nversion="0.1.0"\n[[package]]\nname="sample-crate"\nversion="1.2.3"\nsource="{source}"\n{checksum}'
            ).encode()
        )

    def test_registry_graph_accepts_all_locked_dependencies_without_importing_them(self, subtests) -> None:
        for ecosystem in ("python", "cargo"):
            with subtests.test(ecosystem=ecosystem):
                (self.python if ecosystem == "python" else self.cargo)()
                before = snapshot(self.root)
                proofs = check_dependency_policy(self.root, provider=self.provider)
                assert [(p.source.ecosystem, p.source.package, p.version) for p in proofs] == [
                    (ecosystem, "sample-pkg" if ecosystem == "python" else "sample-crate", "1.2.3")
                ]
                assert snapshot(self.root) == before
                assert self.native.calls

    def test_release_dependency_recheck_accepts_hashed_build_constraints(self) -> None:
        self.python()
        manifest = self.root / "pyproject.toml"
        original = manifest.read_bytes()
        constraint = f'build-constraint-dependencies=["sample-pkg>=1",{{requirement="sample-pkg==1.2.3",hashes=["sha256:{DIGEST}"]}}]\n'
        manifest.write_bytes(original + constraint.encode())
        before = snapshot(self.root)
        assert [p.version for p in check_dependency_policy(self.root, provider=self.provider)] == ["1.2.3"]
        assert snapshot(self.root) == before
        self.native.calls.clear()
        manifest.write_bytes(original + constraint.replace(f'["sha256:{DIGEST}"]', '"invalid"').encode())
        with pytest.raises(ValueError, match="hashes array of strings"):
            check_dependency_policy(self.root, provider=self.provider)
        assert not self.native.calls

    def test_equivalent_pypi_version_retains_locked_cuda_wheel_identity(self, subtests) -> None:
        version = "13.4.1.0"
        filename = f"cuda_toolkit-{version}-py2.py3-none-any.whl"
        url = f"https://files.pythonhosted.org/packages/fixture/{filename}"
        api = f"https://pypi.org/pypi/cuda-toolkit/{version}/json"
        digest = "433c6197ebb482ad0c00ab6e1aa0d2ba5d3e817a25cb9943418d5363aaca6464"
        self.python()
        for name in ("pyproject.toml", "uv.lock", "dependency-sources.toml"):
            path = self.root / name
            text = path.read_bytes().decode().replace(PYTHON_URL, url).replace(DIGEST, digest)
            path.write_bytes(text.replace("sample-pkg", "cuda-toolkit").replace("1.2.3", version).encode())
        upload = {"filename": filename, "url": url, "size": 12, "digests": {"sha256": digest}, "yanked": False, "packagetype": "bdist_wheel"}
        for observed in ("13.4.1", "13.4.2", "invalid", None):
            response = {"info": {"name": "cuda-toolkit", "version": observed}, "urls": [upload]}
            self.provider.put(api, response)
            with (
                subtests.test(observed=observed),
                attribute(dependency_sources, "HttpSourceProvider", returns(self.provider)),
                attribute(registry, "_json", returns(response)),
            ):
                if observed == "13.4.1":
                    (identity,) = check_release_dependencies(self.root)
                    assert (identity.name, identity.version) == ("cuda-toolkit", version)
                    proof = verify_source(RegistryRelease("python", "cuda-toolkit", version), provider=self.provider, release=True)
                    assert proof.artifacts == (dependency_sources.Artifact(filename, url, digest, 12),)
                    assert dependency_provenance._pypi_inventory("cuda-toolkit", version) == {url: (filename, digest, 12)}
                else:
                    with pytest.raises(ValueError):
                        check_release_dependencies(self.root)
                    with pytest.raises(ValueError):
                        dependency_provenance._pypi_inventory("cuda-toolkit", version)

    def test_conditional_index_sources_bind_versions_markers_and_installed_wheels(self, subtests) -> None:
        self.assert_installed_index_variant(subtests, "2.15.0+cu134")

    def test_complementary_indexes_preserve_same_version_wheel_identities(self, subtests) -> None:
        self.assert_installed_index_variant(subtests, "2.15.0")

    def assert_installed_index_variant(self, subtests, version: str) -> None:
        index = "https://download.pytorch.org/whl/cu134"
        cpu_index = "https://download.pytorch.org/whl/cpu"
        host = "download-r2.pytorch.org"
        # This fixture installs the active variant into the native interpreter.
        tag = next(sys_tags())
        artifacts = {}
        manifest_sources = []
        indexes = []
        pins = []
        packages = []
        for build, release, selected_index, marker in (
            ("cpu", "2.15.0", cpu_index, "sys_platform == 'darwin'"),
            ("cu134", version, index, "sys_platform != 'darwin'"),
        ):
            filename = f"torch-{release}-{tag}.whl"
            url = f"https://{host}/whl/{build}/" + filename.replace("+", "%2B")
            payload = fixture_wheel("torch", release, str(tag), module=INERT_MODULE + f"# {build}\r\n".encode())
            digest = hashlib.sha256(payload).hexdigest()
            artifacts[url] = payload
            self.provider.put(
                selected_index + "/torch/",
                {
                    "meta": {"api-version": "1.0"},
                    "name": "torch",
                    "files": [{"filename": filename, "url": url, "hashes": {"sha256": digest.upper()}, "size": len(payload), "yanked": False}],
                },
            )
            manifest_sources.append(f'{{index="pytorch-{build}", marker="{marker}"}}')
            indexes.append(f'[[tool.uv.index]]\nname="pytorch-{build}"\nurl="{selected_index}"\nexplicit=true')
            pins.append(
                f'[[projects.main.index-sources]]\npackage="torch"\nversion="{release}"\nmarker="{marker}"\nindex="pytorch-{build}"\nurl="{selected_index}"\nartifact-hosts=["{host}"]'
            )
            packages.append(
                f'[[package]]\nname="torch"\nversion="{release}"\nresolution-markers=["{marker}"]\nsource={{registry="{selected_index}"}}\nwheels=[{{url="{url}",hash="sha256:{digest}"}}]'
            )
        policy = self.root / "dependency-sources.toml"
        policy.write_bytes(('schema=1\n[projects.main]\necosystem="python"\n' + "\n".join(pins)).encode())
        manifest = self.root / "pyproject.toml"
        manifest.write_bytes(
            (
                '[project]\nname="fixture"\nversion="0.1.0"\ndependencies=["torch==2.15.0"]\n[tool.uv.sources]\ntorch=['
                + ",".join(manifest_sources)
                + "]\n"
                + "\n".join(indexes)
            ).encode()
        )
        lock = self.root / "uv.lock"
        lock.write_bytes(('version=1\n[[package]]\nname="fixture"\nversion="0.1.0"\nsource={virtual="."}\n' + "\n".join(packages)).encode())
        environment = self.root / ".venv"
        site = environment / ("Lib/site-packages" if os.name == "nt" else "lib/python3.15/site-packages")
        site.mkdir(parents=True)
        configuration = environment / "pyvenv.cfg"
        home = Path(getattr(sys, "_base_executable", sys.executable)).resolve().parent
        configuration.write_bytes(
            f"include-system-site-packages = false\nhome = {home}\nversion_info = {sys.version_info.major}.{sys.version_info.minor}\n".encode()
        )
        cuda_url = next(url for url in artifacts if "cu134" in url)
        active_build = "cpu" if sys.platform == "darwin" else "cu134"
        active_url = next(url for url in artifacts if f"/whl/{active_build}/" in url)
        with zipfile.ZipFile(io.BytesIO(artifacts[active_url])) as archive:
            write_site_packages(site, {name: archive.read(name) for name in archive.namelist()})
        with (
            attribute(self.native, "action", dependency_graphs.check_native_graph),
            substitute("research_repo_tools.dependency_provenance._check_lock", returns(None)),
            attribute(_registry_requests._OPENER, "open", Recorder(lambda req, **kwargs: WheelResponse(req.full_url, artifacts[req.full_url]))) as download,
        ):
            observed = check_dependency_policy(self.root, provider=self.provider)
            assert len(observed) == 2
            assert {(proof.version, proof.source.url) for proof in observed if isinstance(proof.source, dependency_sources.IndexedRelease)} == {
                ("2.15.0", cpu_index),
                (version, index),
            }
            assert len(download.calls) == 1
            assert download.calls[-1].args[0].full_url == active_url
            parsed = load_policy(self.root)
            assert parsed is not None
            graph = dependency_graphs.inspect_project(self.root, parsed.projects[0])
            original_lock = lock.read_bytes()
            mac = "sys_platform == 'darwin'"
            other = "sys_platform != 'darwin'"
            partitions = ["platform_python_implementation == 'PyPy'", "platform_python_implementation != 'PyPy'"]
            mac_branches = [f"{implementation} and {mac}" for implementation in partitions]
            other_branches = [
                f"{implementation} and {platform}"
                for implementation in partitions
                for platform in (
                    "sys_platform == 'win32'",
                    "sys_platform == 'emscripten'",
                    f"{other} and sys_platform != 'win32' and sys_platform != 'emscripten'",
                )
            ]
            split_lock = original_lock.replace(json.dumps([other]).encode(), json.dumps(other_branches).encode())
            assert original_lock != split_lock
            with contextlib.ExitStack() as restore:
                restore.callback(lock.write_bytes, original_lock)
                for branches in (mac_branches, mac_branches[:1], [*mac_branches, "sys_platform == 'linux'"], [f"{mac} and python_version >= '3'"], []):
                    with subtests.test(branches=branches):
                        lock.write_bytes(split_lock.replace(json.dumps([mac]).encode(), json.dumps(branches).encode()))
                        if branches == mac_branches:
                            assert dependency_graphs.inspect_project(self.root, parsed.projects[0]).dependencies == graph.dependencies
                        else:
                            with pytest.raises(ValueError, match="authorized source marker"):
                                dependency_graphs.inspect_project(self.root, parsed.projects[0])
            runtime = runtime_policy_build._consumer_graph(graph, {"torch"}, configuration.read_bytes())
            runtime_sources = dependency_graphs.verify_graph(runtime, provider=self.provider)
            assert len(runtime_sources) == 1
            assert [item.url for item in runtime_sources[0].artifacts] == [active_url]
            active_marker = "sys_platform == 'darwin'" if active_build == "cpu" else "sys_platform != 'darwin'"
            inactive_marker = "sys_platform != 'darwin'" if active_build == "cpu" else "sys_platform == 'darwin'"
            originals = {path: path.read_bytes() for path in (policy, manifest, lock)}
            for old, new, diagnostic in (
                (inactive_marker, "python_version >= '3'", "multiple index sources are active"),
                (active_marker, "python_version < '1'", "no index source is active"),
                (active_marker, "extra == 'cuda'", "interpreter or platform fields"),
            ):
                with subtests.test(new_marker=new), contextlib.ExitStack() as restore:
                    for path, data in originals.items():
                        assert old.encode() in data
                        restore.callback(path.write_bytes, data)
                        path.write_bytes(data.replace(old.encode(), new.encode()))
                    with pytest.raises(ValueError, match=diagnostic):
                        check_dependency_policy(self.root, provider=self.provider)
                    assert len(download.calls) == 1
            for path in (policy, manifest, lock):
                with subtests.test(equivalent_url=path.name), contextlib.ExitStack() as restore:
                    original = path.read_bytes()
                    alternate = index.replace("download.pytorch.org", "DOWNLOAD.PYTORCH.ORG:443") + "/"
                    restore.callback(path.write_bytes, original)
                    path.write_bytes(original.replace(index.encode(), alternate.encode()))
                    assert check_dependency_policy(self.root, provider=self.provider) == observed
            installed = site / "torch/__init__.py"
            original_configuration = configuration.read_bytes()
            configuration.write_bytes(original_configuration.replace(b"version_info = ", b"version_info = 9."))
            with pytest.raises(ValueError, match="target environment's base Python interpreter"):
                check_dependency_policy(self.root, provider=self.provider)
            with pytest.raises(ValueError, match="target environment's base Python interpreter"):
                runtime_policy_build._consumer_graph(graph, {"torch"}, configuration.read_bytes())
            configuration.write_bytes(original_configuration)
            inactive_url = next(url for url in artifacts if url != active_url)
            with contextlib.ExitStack() as restore, zipfile.ZipFile(io.BytesIO(artifacts[inactive_url])) as archive:
                restore.callback(installed.write_bytes, installed.read_bytes())
                installed.write_bytes(archive.read("torch/__init__.py"))
                with pytest.raises(ValueError, match="installed or isolated runtime bytes differ"):
                    check_dependency_policy(self.root, provider=self.provider)
        cuda_package = next(package for package in packages if f'source={{registry="{index}"}}' in package)
        cuda_digest = hashlib.sha256(artifacts[cuda_url]).hexdigest()
        for path, old, new, diagnostic in (
            (policy, host, "unapproved.example", "supported registry URL"),
            (manifest, index, "https://example.test/whl/cu134", "explicit release index policy"),
            (manifest, index, index + "/other", "explicit release index policy"),
            (manifest, "explicit=true", "explicit=false", "explicit release index policy"),
            (manifest, "sys_platform != 'darwin'", "sys_platform == 'linux'", "marker differs"),
            (manifest, 'index="pytorch-cu134"', 'git="https://example.test/torch"', "permits only an index"),
            (manifest, "[tool.uv.sources]", '[tool.uv.sources]\nother={index="pytorch-cu134"}', "workspace packages only"),
            (lock, index, "https://pypi.org/simple", "authorized release index pin"),
            (lock, cuda_package, cuda_package.replace(f'\nversion="{version}"\n', '\nversion="2.15.0+cu130"\n'), "authorized release index pin"),
            (lock, "sys_platform != 'darwin'", "sys_platform == 'darwin'", "authorized source marker"),
            (lock, cuda_digest, "d" * 64, "differs from published registry bytes"),
            (lock, cuda_digest, "invalid", rf"pytorch-cu134.*{re.escape(host)}.*SHA-256.*size if present"),
            (lock, cuda_digest, cuda_digest.upper(), rf"pytorch-cu134.*{re.escape(host)}.*SHA-256.*size if present"),
            (lock, "wheels=[{url=", "wheels=[{size=1,url=", "differs from published registry bytes"),
        ):
            original = path.read_bytes()
            altered = original.replace(old.encode(), new.encode())
            assert altered != original
            path.write_bytes(altered)
            with subtests.test(path=path.name, old=old, new=new), pytest.raises(ValueError, match=diagnostic):
                check_dependency_policy(self.root, provider=self.provider)
            path.write_bytes(original)
        original = policy.read_bytes()
        policy.write_bytes(original + b"\n" + pins[1].replace("sys_platform != 'darwin'", "sys_platform == 'win32'").encode())
        with pytest.raises(ValueError, match="combined marker"):
            load_policy(self.root)
        policy.write_bytes(original)
        page = index + "/torch/"
        document = json.loads(self.provider.responses[page])
        opaque = f"https://{host}/download/42"
        with contextlib.ExitStack() as restore:
            original_lock = lock.read_bytes()
            restore.callback(lock.write_bytes, original_lock)
            lock.write_bytes(original_lock.replace(cuda_url.encode(), opaque.encode()))
            self.provider.put(page, document | {"files": [document["files"][0] | {"url": opaque}]})
            with pytest.raises(ValueError, match="locked wheel filename differs"):
                check_dependency_policy(self.root, provider=self.provider)
        for changes, diagnostic in (
            ({"files": []}, "no unambiguous wheels"),
            ({"files": [document["files"][0] | {"yanked": "withdrawn"}]}, "yanked"),
            ({"files": [document["files"][0] | {"url": cuda_url.replace(host, "unapproved.example")}]}, "supported registry URL"),
            ({"files": [document["files"][0] | {"filename": "torch-2.15.0+cu130-py3-none-any.whl"}]}, "no unambiguous wheels"),
            ({"files": [document["files"][0] | {"url": cuda_url.replace(tag.platform, "other")}]}, "locked Python artifact differs"),
            (
                {"files": [document["files"][0] | {"filename": document["files"][0]["filename"].replace(tag.platform, "other")}]},
                "locked wheel filename differs",
            ),
        ):
            self.provider.put(page, document | changes)
            with subtests.test(changes=changes), pytest.raises(ValueError, match=diagnostic):
                check_dependency_policy(self.root, provider=self.provider)

    def test_graph_parses_captured_manifest_and_lock_bytes(self) -> None:
        self.python()
        manifest, lock = (self.root / name for name in ("pyproject.toml", "uv.lock"))
        originals = {path: path.read_bytes() for path in (manifest, lock)}
        capture = dependency_graphs.InputSnapshot.capture
        captured_once = False

        def edit_between_captures(paths):
            nonlocal captured_once
            if captured_once:
                for path, content in originals.items():
                    path.write_bytes(content)
                return capture(paths)
            result = capture(paths)
            for path, content in originals.items():
                path.write_bytes(content.replace(b'version="0.1.0"', b'version="0.2.0"'))
            captured_once = True
            return result

        with attribute(dependency_graphs.InputSnapshot, "capture", staticmethod(edit_between_captures)):
            graph = dependency_graphs.inspect_project(self.root, DependencyProject("python"))
        assert graph.owned == (("consumer", "0.1.0", self.root),)
        assert {path: path.read_bytes() for path in originals} == originals

    def test_source_plan_rejects_a_policy_changed_during_lookup(self) -> None:
        self.python()
        policy = self.root / "dependency-sources.toml"
        replacement = policy.read_bytes().replace(b'version="1.2.3"', b'version="1.2.4"')
        read_source = self.provider.read

        def read(url: str) -> bytes:
            result = read_source(url)
            policy.write_bytes(replacement)
            return result

        with (
            attribute(self.provider, "read", read),
            attribute(dependency_workflows, "_resolve_candidate", raises(AssertionError("resolver started after policy changed"))),
            pytest.raises(ValueError, match="dependency inputs changed"),
        ):
            plan_source(self.root, "upstream", provider=self.provider)
        assert policy.read_bytes() == replacement

    def test_source_plan_rejects_junction_before_snapshot_or_resolution(self) -> None:
        self.python()
        self.policy("python", git=True)
        linked = self.root / "linked source"
        linked.mkdir()
        (linked / "module.py").write_bytes(b"external source\r\n")
        before = snapshot(self.root)
        original = Path.is_junction

        def junction(path: Path) -> bool:
            return path == linked or original(path)

        with (
            attribute(Path, "is_junction", junction),
            attribute(dependency_workflows.InputSnapshot, "capture", Recorder()) as capture,
            attribute(dependency_workflows, "_resolve_candidate", Recorder()) as resolve,
            pytest.raises(ValueError, match="unlinked candidate checkout"),
        ):
            plan_source(self.root, "upstream", provider=self.provider)
        assert not capture.calls
        assert not resolve.calls
        assert snapshot(self.root) == before

    @pytest.mark.skipif(not (os.name == "nt"), reason="native Windows junction contract")
    def test_source_plan_rejects_native_junction_into_external_directory(self) -> None:
        self.python()
        self.policy("python", git=True)
        before = snapshot(self.root)
        with tempfile.TemporaryDirectory(prefix="external source ") as temporary:
            target = Path(temporary)
            source = target / "module.py"
            source.write_bytes(b"external source\r\n")
            link = self.root / "linked source"
            link_directory(link, target)
            try:
                assert link.is_junction()
                with (
                    attribute(dependency_workflows.InputSnapshot, "capture", Recorder()) as capture,
                    attribute(dependency_workflows, "_resolve_candidate", Recorder()) as resolve,
                    pytest.raises(ValueError, match="unlinked candidate checkout"),
                ):
                    plan_source(self.root, "upstream", provider=self.provider)
                assert not capture.calls
                assert not resolve.calls
                assert source.read_bytes() == b"external source\r\n"
            finally:
                link.rmdir()
        assert snapshot(self.root) == before

    def test_two_graphs_share_one_observation_per_pass_but_check_each_lock(self) -> None:
        self.cargo()
        fixture = self.root / "fixture space"
        fixture.mkdir()
        (fixture / "Cargo.toml").write_bytes((self.root / "Cargo.toml").read_bytes())
        self.cargo_lock(root=fixture)
        (self.root / "dependency-sources.toml").write_bytes(
            b'schema=1\n[projects.main]\necosystem="cargo"\n[projects.fixture]\necosystem="cargo"\ndirectory="fixture space"\n'
        )
        original = snapshot(self.root)
        proofs = check_dependency_policy(self.root, provider=self.provider)
        assert len(proofs) == 2
        assert self.provider.calls == [CARGO_API]
        check_dependency_policy(self.root, provider=self.provider)
        assert self.provider.calls == [CARGO_API, CARGO_API]
        self.provider.cargo(yanked=True)
        with pytest.raises(ValueError, match="yanked"):
            check_dependency_policy(self.root, provider=self.provider)
        assert snapshot(self.root) == original
        self.provider.cargo()
        (fixture / "Cargo.lock").write_bytes((fixture / "Cargo.lock").read_bytes().replace(DIGEST.encode(), b"c" * 64))
        self.provider.calls.clear()
        with pytest.raises(ValueError, match="checksum"):
            check_dependency_policy(self.root, provider=self.provider)
        assert self.provider.calls == [CARGO_API]

    def test_operation_expiry_rechecks_registry_and_local_drift_fails_before_network(self, subtests) -> None:
        self.cargo()
        now = [0.0]
        with (
            attribute(dependency_sources, "HttpSourceProvider", returns(self.provider)),
            substitute("research_repo_tools._dependency_observation.time.monotonic", lambda: now[0]),
        ):
            operation = DependencyOperation(self.root, ())
            assert self.provider.calls == [CARGO_API]
            now[0] = 299.0
            operation.verify()
            assert self.provider.calls == [CARGO_API]
            now[0] = 300.0
            operation.verify()
            assert self.provider.calls == [CARGO_API, CARGO_API]
            self.provider.cargo(yanked=True)
            now[0] = 600.0
            with pytest.raises(ValueError, match="yanked"):
                operation.verify()
            assert len(self.provider.calls) == 3
            for name in ("Cargo.lock", "Cargo.toml", "dependency-sources.toml"):
                path = self.root / name
                before = path.read_bytes()
                path.write_bytes(before + b"# changed\n")
                with subtests.test(name=name), pytest.raises(ValueError, match="dependency inputs changed"):
                    operation.verify()
                path.write_bytes(before)
                assert len(self.provider.calls) == 3

    def test_invalid_environment_layout_fails_before_registry_traversal(self) -> None:
        self.python()
        environment = self.root / ".venv"
        environment.mkdir()
        with pytest.raises(ValueError, match="pyvenv.cfg.*recreate this environment"):
            check_dependency_policy(self.root, provider=self.provider)
        assert self.provider.calls == []
        assert not self.native.calls

        environment.rmdir()
        with (
            attribute(dependency_sources.HttpSourceProvider, "read", staticmethod(self.provider.read)),
            attribute(self.native, "action", dependency_graphs.check_native_graph),
            substitute("research_repo_tools.dependency_provenance._check_lock", returns(None)),
        ):
            operation = DependencyOperation(self.root, ())
        environment.mkdir()
        with pytest.raises(ValueError, match="pyvenv.cfg"):
            operation.verify()

    def test_environment_requires_explicit_unambiguous_system_site_isolation(self, subtests) -> None:
        self.python()
        environment = self.root / ".venv"
        site = environment / ("Lib/site-packages" if os.name == "nt" else "lib/python3.15/site-packages")
        site.mkdir(parents=True)
        configuration = environment / "pyvenv.cfg"
        for text in (
            "home = interpreter\n",
            " include-system-site-packages\t=\ttrue\n",
            "include-system-site-packages = \n",
            "include-system-site-packages = false # comment\n",
            "include-system-site-packages=false\ninclude-system-site-packages=true\n",
            "include-system-site-packages=true\ninclude-system-site-packages=false\n",
            "include-ſystem-site-packages=false\n",
            "home=interpreter\u2028include-system-site-packages=false\n",
        ):
            with subtests.test(configuration=text):
                configuration.write_bytes(text.encode("utf-8"))
                before = snapshot(self.root)
                with pytest.raises(ValueError, match="site-packages|duplicate"):
                    check_dependency_policy(self.root, provider=self.provider)
                assert snapshot(self.root) == before
                assert self.provider.calls == []
                assert not self.native.calls

        configuration.write_bytes(b"home = interpreter\r\n \tINCLUDE-SYSTEM-SITE-PACKAGES\t=\tFaLsE \r\n")
        check_dependency_policy(self.root, provider=self.provider)
        assert self.provider.calls
        assert self.native.calls

    def test_crates_metadata_is_fresh_and_paced_across_graphs_and_providers_only(self) -> None:
        self.cargo()
        graph = dependency_graphs.inspect_project(self.root, DependencyProject("cargo"))
        now = [0.0]
        requests = []

        def read(url: str, timeout: float, limit: int, **_options) -> bytes:
            requests.append((url, now[0]))
            if url == Response.url:
                return b"archive"
            return self.provider.read(url)

        def sleep(seconds: float) -> None:
            now[0] += seconds

        class Response(io.BytesIO):
            status = 200
            url = "https://static.crates.io/crates/sample-crate/sample-crate-1.2.3.crate"

        with (
            attribute(_registry_requests, "_requested_at", None),
            attribute(_registry_requests.time, "monotonic", lambda: now[0]),
            attribute(_registry_requests.time, "sleep", sleep),
            attribute(_registry_requests, "_request", read),
        ):
            dependency_graphs.verify_graph(graph)
            dependency_graphs.verify_graph(graph)
            verify_source(RegistryRelease("cargo", "sample-crate", "1.2.3"))
            assert requests == [(CARGO_API, 0.0), (CARGO_API, 1.0), (CARGO_API, 2.0)]
            assert dependency_sources.HttpSourceProvider().read(Response.url) == b"archive"
            verify_source(RegistryRelease("python", "sample-pkg", "1.2.3"))
            assert requests[-1] == (PYTHON_API, 2.0)
            assert now[0] == 2.0

    def test_missing_policy_rejects_declarations_and_hidden_lock_dependencies_before_effects(self, subtests) -> None:
        for ecosystem in ("python", "cargo"):
            with subtests.test(ecosystem=ecosystem):
                (self.python if ecosystem == "python" else self.cargo)()
                (self.root / "dependency-sources.toml").unlink()
                before = snapshot(self.root)
                with pytest.raises(ValueError, match="requires dependency-sources.toml"):
                    check_dependency_policy(self.root, provider=self.provider)
                with pytest.raises(ValueError, match="requires dependency-sources.toml"):
                    check_release_dependencies(self.root)
                assert snapshot(self.root) == before
                assert self.provider.calls == []
                assert not self.native.calls
                for filename in ("pyproject.toml", "uv.lock", "Cargo.toml", "Cargo.lock"):
                    (self.root / filename).unlink(missing_ok=True)
        (self.root / "Cargo.toml").write_bytes(b'[package]\nname="consumer"\nversion="0.1.0"\n')
        self.cargo_lock()
        with pytest.raises(ValueError, match="requires dependency-sources.toml"):
            check_dependency_policy(self.root, provider=self.provider)
        (self.root / "Cargo.lock").unlink()
        assert check_dependency_policy(self.root, provider=self.provider) == ()
        (self.root / "Cargo.toml").write_bytes(b'[workspace]\nmembers=[]\n[workspace.package]\nversion="9.8.7"\n')
        assert check_dependency_policy(self.root, provider=self.provider) == ()

    def test_release_identity_results_deduplicate_shared_packages_across_policy_projects(self) -> None:
        self.python()
        second = self.root / "second"
        second.mkdir()
        for name in ("pyproject.toml", "uv.lock"):
            (second / name).write_bytes((self.root / name).read_bytes())
        policy = self.root / "dependency-sources.toml"
        policy.write_bytes(policy.read_bytes() + b'[projects.second]\necosystem="python"\ndirectory="second"\n')
        with attribute(dependency_sources, "HttpSourceProvider", returns(self.provider)):
            identities = check_release_dependencies(self.root)
        assert [(item.name, item.version) for item in identities] == [("sample-pkg", "1.2.3")]
        # One pass reuses identical metadata; a later pass must fetch afresh.
        assert self.provider.calls == [PYTHON_API]
        assert len(self.native.calls) == 2
        with attribute(dependency_sources, "HttpSourceProvider", returns(self.provider)):
            assert check_release_dependencies(self.root) == identities
        assert self.provider.calls == [PYTHON_API, PYTHON_API]
        assert len(self.native.calls) == 4

    def test_missing_policy_accepts_dependency_free_root_with_inherited_cargo_version(self, subtests) -> None:
        (self.root / "Cargo.toml").write_bytes(b'[package]\nname="consumer"\nversion.workspace=true\n[workspace.package]\nversion="1.2.3"\n')
        lock = self.root / "Cargo.lock"
        lock.write_bytes(b'version=4\n[[package]]\nname="consumer"\nversion="1.2.3"\n')
        before = snapshot(self.root)
        assert check_release_dependencies(self.root) == ()
        assert snapshot(self.root) == before
        manifest = self.root / "Cargo.toml"
        valid = manifest.read_bytes()
        for value in (b"1", b"1.0"):
            manifest.write_bytes(valid.replace(b"version.workspace=true", b"version.workspace=" + value))
            with subtests.test(value=value), pytest.raises(ValueError):
                check_release_dependencies(self.root)
        manifest.write_bytes(valid)
        lock.write_bytes(b'version=4\n[[package]]\nname="consumer"\nversion="1.2.4"\n')
        with pytest.raises(ValueError, match="requires dependency-sources.toml"):
            check_release_dependencies(self.root)

    def test_release_rechecks_missing_policy_seen_before_dependency_free_fallback(self) -> None:
        check_dependency_free = dependency_workflows._require_dependency_free

        def policy_appears(root):
            (root / "dependency-sources.toml").write_bytes(b"schema=1\n")
            check_dependency_free(root)

        with (
            attribute(dependency_workflows, "_require_dependency_free", policy_appears),
            pytest.raises(ValueError, match="dependency inputs changed"),
        ):
            check_release_dependencies(self.root)

    def test_non_directory_configuration_ancestor_is_absent_and_still_checked_for_staleness(self) -> None:
        cargo = self.root / ".cargo"
        cargo.write_bytes(b"not a configuration directory\n")
        config = cargo / "config.toml"
        snapshot = dependency_policy.InputSnapshot.capture((config,))
        assert snapshot.files == ((config, None),)
        with attribute(dependency_policy.InputSnapshot, "capture", Recorder(dependency_policy.InputSnapshot.capture)) as capture:
            assert check_release_dependencies(self.root) == ()
        assert all(path.is_relative_to(self.root) for call in capture.calls for path in call.args[0])
        cargo.unlink()
        cargo.mkdir()
        config.write_bytes(b"[net]\noffline=true\n")
        with pytest.raises(ValueError, match="inputs changed"):
            snapshot.verify()

    def test_registry_provider_rejections_start_no_process_and_mutate_nothing(self, subtests) -> None:
        self.python()
        before = snapshot(self.root)
        for payload in (b"{}", b'{"info":null}', b'{"info":{},"info":{}}'):
            self.provider.responses[PYTHON_API] = payload
            with subtests.test(payload=payload), pytest.raises(ValueError):
                check_dependency_policy(self.root, provider=self.provider)
            assert not self.native.calls
            assert snapshot(self.root) == before
        self.provider.python()
        check_dependency_policy(self.root, provider=self.provider)
        assert len(self.native.calls) == 1

    def test_direct_transitive_alternate_target_and_override_sources_reject_before_effects(self, subtests) -> None:
        self.cargo()
        manifest = self.root / "Cargo.toml"
        original = manifest.read_bytes()
        additions = [
            f'[target.\'cfg(windows)\'.build-dependencies]\nother={{git="https://github.com/example/repo",rev="{COMMIT}",version="1.2.3"}}\n',
            '[dev-dependencies]\nother={path="../external",version="1.2.3"}\n',
            '[patch.crates-io]\nother={path="vendor"}\n',
            '[replace]\n"other:1.2.3"={path="vendor"}\n',
            '[workspace.dependencies]\nother={git="https://github.com/example/repo",version="1.2.3"}\n',
            '[build-dependencies]\nother={version="1.2.3",registry="private"}\n',
        ]
        for addition in additions:
            manifest.write_bytes(original + addition.encode())
            before = snapshot(self.root)
            with subtests.test(addition=addition), pytest.raises(ValueError):
                check_dependency_policy(self.root, provider=self.provider)
            assert snapshot(self.root) == before
            assert not self.native.calls
        manifest.write_bytes(original)
        lock = self.root / "Cargo.lock"
        lock.write_bytes(
            lock.read_bytes()
            + f'\n[[package]]\nname="transitive"\nversion="1.0.0"\nsource="git+https://github.com/example/repo?rev={COMMIT}#{COMMIT}"\n'.encode()
        )
        before = snapshot(self.root)
        with pytest.raises(ValueError, match="every external Cargo"):
            check_dependency_policy(self.root, provider=self.provider)
        assert snapshot(self.root) == before
        assert self.provider.calls == []
        assert not self.native.calls

    def test_python_overrides_build_requirements_and_transitive_paths_cannot_hide(self, subtests) -> None:
        self.python()
        manifest = self.root / "pyproject.toml"
        original = manifest.read_bytes()
        for addition, diagnostic in (
            ('[tool.uv.sources]\nsample-pkg={git="https://github.com/example/upstream",rev="' + COMMIT + '"}\n', "release source overrides"),
            ('[project.optional-dependencies]\n"Support.Tools"=[]\nsupport_tools=[]\n', "duplicate normalized project extra"),
            ("[project.optional-dependencies]\nother=[\"hidden @ https://example.test/archive.whl; sys_platform == 'win32'\"]\n", "Expected semicolon"),
            ("[project.optional-dependencies]\nother=[\"hidden @ https://example.test/archive.whl ; sys_platform == 'win32'\"]\n", "cannot use direct URLs"),
            ('[build-system]\nrequires=["unlocked-builder==1.0.0"]\n', "lacks a matching locked identity"),
            ('[[tool.uv.index]]\nurl="https://private.example/simple"\n', "index name must be a nonempty string"),
            ('[[tool.uv.index]]\nname="private"\nexplicit=true\nurl="https://private.example/simple"\n', "explicit release index policy"),
        ):
            with subtests.test(addition=addition):
                manifest.write_bytes(original + addition.encode())
                before = snapshot(self.root)
                with pytest.raises(ValueError, match=diagnostic):
                    check_dependency_policy(self.root, provider=self.provider)
                assert snapshot(self.root) == before
                assert self.provider.calls == []
                assert not self.native.calls
        manifest.write_bytes(original)
        lock = self.root / "uv.lock"
        lock.write_bytes(lock.read_bytes() + b'\n[[package]]\nname="hidden"\nversion="1.0.0"\nsource={directory="vendor/hidden"}\n')
        before = snapshot(self.root)
        with pytest.raises(ValueError, match="every external Python"):
            check_dependency_policy(self.root, provider=self.provider)
        assert snapshot(self.root) == before
        assert self.provider.calls == []

    def test_version_identical_commit_policy_rejects_even_with_registry_lock(self) -> None:
        self.python()
        self.policy("python", git=True)
        before = snapshot(self.root)
        with pytest.raises(ValueError, match="development commit"):
            check_dependency_policy(self.root, provider=self.provider)
        with attribute(dependency_sources, "HttpSourceProvider", returns(self.provider)):
            with pytest.raises(ValueError, match="development commit"):
                check_release_dependencies(self.root)
        assert snapshot(self.root) == before
        assert self.provider.calls == []
        assert not self.native.calls

    def test_automatic_supplier_adopts_exact_registry_release_and_recovers_on_sync_failure(self) -> None:
        self._exercise_registry_adoption(workspace=False)

    def test_workspace_supplier_adopts_and_rolls_back_member_declarations(self) -> None:
        self._exercise_registry_adoption(workspace=True)

    @pytest.mark.parametrize("workspace", [False, True])
    def test_managed_supplier_reviews_workflow_and_source_together(self, workspace) -> None:
        self._exercise_registry_adoption(workspace=workspace, workflows=True)

    @pytest.mark.parametrize("options", [["--dry-run"], ["--apply-plan", "obsolete"]])
    def test_supplier_preview_and_apply_require_a_source(self, options, capsys) -> None:
        self.python()
        before = snapshot(self.root)
        assert cli.main(["--root", str(self.root), "deps", "update-python", *options]) == 1
        assert "require --adopt-supplier SOURCE" in capsys.readouterr().err
        assert snapshot(self.root) == before

    def test_supplier_api_rejects_combined_preview_and_apply(self) -> None:
        with pytest.raises(ValueError, match="choose one supplier adoption mode"):
            python_updates.update(config.load(root=self.root), adopt_supplier="upstream", dry_run=True, apply_plan="obsolete")

    def test_managed_supplier_reviews_source_without_workflows(self) -> None:
        self._exercise_registry_adoption(workspace=False, source_only=True)

    def test_managed_supplier_retains_git_pin_during_maintenance(self, capsys) -> None:
        from research_repo_tools import toolchain_config

        self.python(git=True)
        policy = self.root / "dependency-sources.toml"
        policy.write_bytes(policy.read_bytes().replace(b"sample-pkg", b"research-repo-tools"))
        lock = self.root / "uv.lock"
        lock.write_bytes(lock.read_bytes().replace(b"sample-pkg", b"research-repo-tools"))
        manifest = self.root / "pyproject.toml"
        manifest.write_bytes(
            (
                '[project]\nname="consumer"\nversion="0.1.0"\nrequires-python=">=3.15"\n'
                '[dependency-groups]\ndev=["research-repo-tools==1.2.3"]\n[tool.uv]\npackage=false\n'
                f'[tool.uv.sources]\nresearch-repo-tools={{git="https://github.com/example/upstream.git",rev="{COMMIT}"}}\n' + supplier.CALLER_POLICY
            ).encode()
        )
        caller = self.root / supplier.CALLER
        caller.parent.mkdir(parents=True)
        caller.write_bytes(supplier.caller())
        self.provider.put("https://api.github.com/repos/example/upstream", {"id": 42, "full_name": "example/upstream"})
        self.provider.put("https://pypi.org/pypi/research-repo-tools/json", {"info": {"name": "research-repo-tools"}, "releases": {}})
        args = ["--root", str(self.root), "deps", "update-python", "--adopt-supplier", "upstream"]
        before = snapshot(self.root)
        tools = toolchain_config.Toolchain(self.root, "0.12.19", "3.15", None, ())
        with (
            attribute(python_promotion, "HttpSourceProvider", returns(self.provider)),
            attribute(toolchain_config, "load", returns(tools)),
            attribute(toolchain.Runtime, "inspect", returns([])),
            attribute(toolchain.Runtime, "project_environment", returns({})),
            attribute(python_updates, "run_command_live", Recorder()) as commands,
        ):
            assert cli.main(args) == 0, capsys.readouterr().err
            assert "Retained upstream" in capsys.readouterr().out
            assert [call.args[1][0] for call in commands.calls] == ["lock", "sync"]
            assert cli.main([*args, "--dry-run"]) == 0
            assert "Plan ID:" not in capsys.readouterr().out
            assert cli.main([*args, "--apply-plan", "obsolete"]) == 1
            assert "no eligible" in capsys.readouterr().err
            assert len(commands.calls) == 2
        assert snapshot(self.root) == before

    def test_managed_supplier_workflow_only_review_binds_nested_project(self, capsys) -> None:
        self.python()
        project = self.root / "tools"
        project.mkdir()
        manifest, lock = project / "pyproject.toml", project / "uv.lock"
        manifest.write_bytes(
            b'[project]\nname="consumer"\nversion="0.1.0"\nrequires-python=">=3.15"\n'
            b'[dependency-groups]\ndev=["research-repo-tools==1.2.3.0"]\n[tool.uv]\npackage=false\n'
        )
        (self.root / "pyproject.toml").write_bytes(('[tool.research-repo-tools.deps]\npyproject="tools/pyproject.toml"\n' + supplier.CALLER_POLICY).encode())
        (self.root / "uv.lock").rename(lock)
        lock.write_bytes(lock.read_bytes().replace(b"sample-pkg", b"research-repo-tools").replace(b"sample_pkg", b"research_repo_tools"))
        policy = self.root / "dependency-sources.toml"
        policy.write_bytes(
            policy.read_bytes().replace(b"sample-pkg", b"research-repo-tools").replace(b"[projects.main]", b'[projects.main]\ndirectory="tools"')
        )
        caller = self.root / supplier.CALLER
        caller.parent.mkdir(parents=True)
        caller.write_bytes(supplier.caller())
        self.provider.put("https://pypi.org/pypi/research-repo-tools/json", {"info": {"name": "research-repo-tools"}, "releases": {}})
        self.provider.responses.update(supplier.release("1.2.3"))
        args = ["--root", str(self.root), "deps", "update-python", "--adopt-supplier", "upstream"]
        check = ["--root", str(self.root), "toolchain", "supplier-workflows-check"]
        before = snapshot(self.root)
        with (
            attribute(python_promotion, "HttpSourceProvider", returns(self.provider)),
            attribute(dependency_sources, "HttpSourceProvider", returns(self.provider)),
        ):
            assert cli.main(check) == 1
            assert supplier.COMMIT in capsys.readouterr().out
            assert cli.main([*args, "--dry-run"]) == 0, capsys.readouterr().err
            apply = [*args, "--apply-plan", capsys.readouterr().out.split("Plan ID: ")[1].splitlines()[0]]
            assert snapshot(self.root) == before
            for path in (manifest, lock):
                original = path.read_bytes()
                path.write_bytes(original + b"# local edit\n")
                edited = snapshot(self.root)
                assert cli.main(apply) == 1
                assert "changed since preview" in capsys.readouterr().err
                assert snapshot(self.root) == edited
                path.write_bytes(original)
            assert cli.main(apply) == 0
            assert snapshot(self.root) == before | {supplier.CALLER: supplier.caller("1.2.3", supplier.COMMIT)}
            assert cli.main(check) == 0
            # With no pending edits, ordinary maintenance must still lock and sync.
            current = snapshot(self.root)
            with (
                attribute(python_updates.toolchain_config, "load", returns(None)),
                attribute(toolchain.Runtime, "inspect", returns([])),
                attribute(toolchain.Runtime, "project_environment", returns({})),
                attribute(python_updates, "run_command_live", Recorder()) as commands,
            ):
                assert cli.main(args) == 0, capsys.readouterr().err
                assert [call.args[1][0] for call in commands.calls] == ["lock", "sync"]
                assert all(call.kwargs["cwd"] == project for call in commands.calls)
            assert snapshot(self.root) == current

    def _exercise_registry_adoption(self, *, workspace: bool, workflows: bool = False, source_only: bool = False) -> None:
        """Exercise selection, installation failure, recovery, and repeated adoption via the CLI."""
        from research_repo_tools import cli, python_promotion, python_updates, toolchain, toolchain_config, tooling_runtime

        name = "research-repo-tools"
        supplier_group = "tooling" if workspace else "Tools_With.Alias"
        manifest, lock, policy = (self.root / filename for filename in ("pyproject.toml", "uv.lock", "dependency-sources.toml"))
        manifest.write_bytes(
            (
                '[project]\nname="consumer"\nversion="0.1.0"\nrequires-python=">=3.15"\n'
                f'[dependency-groups]\n"{supplier_group}"=["research-repo-tools[python-tools]==1.2.3.0"]\n'
                'dev=[{include-group="tooling"}]\n' + ("" if workspace else "tooling=[]\n") + "[tool.uv]\npackage=false\ndefault-groups=[]\n"
                f'[tool.uv.dependency-groups."{supplier_group}"]\nrequires-python=">=3.15.1"\n'
            ).encode()
        )
        policy.write_bytes(
            b'schema=1\n[projects.main]\necosystem="python"\n[sources.tooling]\nproject="main"\npackage="research-repo-tools"\nversion="1.2.3"\n'
        )
        member_directory = "projects/.uv-cache/member"
        member = self.root / member_directory / "pyproject.toml"
        if workspace:
            manifest.write_bytes(manifest.read_bytes() + f'[tool.uv.workspace]\nmembers=["{member_directory}"]\n'.encode())
            member.parent.mkdir(parents=True)
            member.write_bytes(
                b'[project]\nname="member"\nversion="0.1.0"\nrequires-python=">=3.15.1"\n'
                b'dependencies=["research-repo-tools==1.2.3"]\n[tool.uv]\npackage=false\n'
            )
            policy.write_bytes(policy.read_bytes().replace(b'ecosystem="python"', f'ecosystem="python"\nrelease-owned=[".", "{member_directory}"]'.encode()))
        project_api = f"https://pypi.org/pypi/{name}/json"
        release_api = f"https://pypi.org/pypi/{name}/1.3.0/json"
        versions = {
            "1.2.3": [{"yanked": False, "requires_python": ">=3.15"}],
            "1.3.0": [{"yanked": False, "requires_python": ">=3.15.1"}],
            "2.0.0": [{"yanked": True, "requires_python": ">=3.15"}],
            "2.1.0": [{"yanked": False, "requires_python": ">=99"}],
            "2.2.0rc1": [{"yanked": False, "requires_python": ">=3.15"}],
            "2.3.0": [{"yanked": False, "requires_python": ">=3.15.2"}],
            "2.4.0": [{"yanked": False, "requires_python": ">=3.15.1"}],
            "2.3.1": [{"yanked": False, "requires_python": ">=3.15.1"}],
        }
        self.provider.put(project_api, {"info": {"name": name}, "releases": versions})
        rust = self.root / "rust-toolchain.toml"
        original_rust = b"[toolchain]\r\nchannel = '1.98.0' # keep\r\nprofile = 'minimal'\r\n"
        rust.write_bytes(original_rust)
        cargo = self.root / "Cargo.toml"
        original_msrv = b"[package]\r\nname='consumer'\r\nversion='1.0.0'\r\nrust-version = '1.78' # published minimum\r\n"
        cargo.write_bytes(original_msrv)
        helper = self.root / "tools/measure/Cargo.toml"
        helper_manifest = b"[package]\nname='measure'\nversion='1.0.0'\nrust-version='1.78' # measure\n[workspace]\n"
        if not workspace:
            manifest.write_bytes(
                manifest.read_bytes() + b'[tool.research-repo-tools.toolchain]\ninherit-rust=true\ninherit-rust-msrv=true\nrust-msrv-projects=["measure"]\n'
            )
            policy.write_bytes(policy.read_bytes() + b'[projects.measure]\necosystem="cargo"\ndirectory="tools/measure"\n')
            helper.parent.mkdir(parents=True)
            helper.write_bytes(helper_manifest)
            helper.with_name("Cargo.lock").write_bytes(b'version=4\n[[package]]\nname="measure"\nversion="1.0.0"\n')
        wheel_payload = fixture_wheel(name, "1.3.0", "py3-none-any", resources={"rust-toolchain.toml": b'[toolchain]\nchannel="1.101.0"\n'})
        wheel_digest = hashlib.sha256(wheel_payload).hexdigest()

        def uploads(version: str) -> list[dict[str, object]]:
            return [
                {
                    "filename": filename,
                    "url": f"https://files.pythonhosted.org/packages/fixture/{filename}",
                    "yanked": False,
                    "packagetype": kind,
                    "size": len(wheel_payload) if kind == "bdist_wheel" else 12,
                    "digests": {"sha256": wheel_digest if kind == "bdist_wheel" else DIGEST},
                }
                for filename, kind in (
                    (f"research_repo_tools-{version}-py3-none-any.whl", "bdist_wheel"),
                    (f"research_repo_tools-{version}.tar.gz", "sdist"),
                )
            ]

        self.provider.put(release_api, {"info": {"name": name, "version": "1.3.0"}, "urls": uploads("1.3.0")})
        caller = self.root / supplier.CALLER
        if workflows:
            manifest.write_bytes(manifest.read_bytes() + supplier.CALLER_POLICY.encode())
            caller.parent.mkdir(parents=True)
            caller.write_bytes(supplier.caller("1.2.3"))
            self.provider.responses.update(supplier.release("1.3.0", uploads("1.3.0")))
        narrowed_api = f"https://pypi.org/pypi/{name}/2.3.1/json"
        self.provider.put(narrowed_api, {"info": {"name": name, "version": "2.3.1"}, "urls": [u | {"requires_python": ">=3.15.2"} for u in uploads("2.3.1")]})
        yanked_api = f"https://pypi.org/pypi/{name}/2.4.0/json"
        yanked_uploads = [upload | {"yanked": True} for upload in uploads("2.4.0")]
        self.provider.put(yanked_api, {"info": {"name": name, "version": "2.4.0"}, "urls": yanked_uploads})

        def write_lock(path: Path, version: str) -> None:
            wheel, sdist = uploads(version)
            path.write_bytes(
                (
                    'version=1\n[[package]]\nname="consumer"\nversion="0.1.0"\nsource={virtual="."}\n'
                    f'[[package]]\nname="{name}"\nversion="{version}"\nsource={{registry="https://pypi.org/simple"}}\n'
                    f'wheels=[{{url="{wheel["url"]}",hash="sha256:{wheel_digest}",size={len(wheel_payload)}}}]\n'
                    f'sdist={{url="{sdist["url"]}",hash="sha256:{DIGEST}",size=12}}\n'
                ).encode()
            )

            if workspace:
                path.write_bytes(path.read_bytes() + f'[[package]]\nname="member"\nversion="0.1.0"\nsource={{virtual="{member_directory}"}}\n'.encode())

        write_lock(lock, "1.2.3")
        environment = self.root / ".venv"
        environment.mkdir()
        (environment / "pyvenv.cfg").write_bytes(b"original")
        caches = [Path(".uv-cache"), Path("tooling/semgrep/.uv-cache"), Path(".research-repo-tools")]
        cache_links = [self.root / relative / "linked-environment" for relative in caches]
        for link in cache_links:
            link.parent.mkdir(parents=True)
            link_directory(link, environment)

        def assert_cache_links() -> None:
            for link in cache_links:
                assert link.is_junction() if os.name == "nt" else link.is_symlink(), link
                assert link.samefile(environment), link

        assert_cache_links()
        before = snapshot(self.root)
        arguments = ["--root", str(self.root), "deps", "update-python", "--all-projects", "--adopt-supplier", "tooling"]

        def resolve(root: Path, verified, **_options) -> None:
            assert verified.version == "1.3.0"
            for relative in caches:
                assert not (root / relative).exists()
            write_lock(root / "uv.lock", verified.version)

        def sync(_uv, args, **_kwargs) -> None:
            if args[0] == "sync":
                if workflows:
                    assert caller.read_bytes() == supplier.caller("1.3.0", supplier.COMMIT)
                if b"inherit-rust=true" in manifest.read_bytes():
                    assert Counter([value for option, value in zip(args, args[1:], strict=False) if option == "--group"]) == Counter(
                        {"dev", "tooling", supplier_group}
                    )
                environment.mkdir(exist_ok=True)
                (environment / "pyvenv.cfg").write_bytes(b"candidate")
                site = environment / ("Lib/site-packages" if os.name == "nt" else "lib/python3.15/site-packages")
                with zipfile.ZipFile(io.BytesIO(wheel_payload)) as archive:
                    for filename in archive.namelist():
                        path = site / filename
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(archive.read(filename))

        original_manifest = manifest.read_bytes()
        transient_manifest = original_manifest.replace(b'requires-python=">=3.15.1"', b'requires-python=">=3.15.2"')
        assert transient_manifest != original_manifest
        select = python_promotion._selection
        read = self.provider.read
        original_install = python_promotion.check_promoted_installation

        def load_tools(settings):
            channel = tomllib.loads(rust.read_bytes().decode())["toolchain"]["channel"]
            return toolchain_config.Toolchain(settings.root, "0.12.19", "3.15", toolchain_config.RustToolchain(channel, (), (), "minimal"), ())

        def select_before_edit(checkout: Path, source_name: str):
            selected = select(checkout, source_name)
            if manifest.read_bytes() == original_manifest:
                manifest.write_bytes(transient_manifest)
            return selected

        def read_after_revert(url: str) -> bytes:
            if url == project_api and manifest.read_bytes() == transient_manifest:
                manifest.write_bytes(original_manifest)
            return read(url)

        sync_tools = Recorder()
        with (
            attribute(python_promotion, "HttpSourceProvider", returns(self.provider)),
            attribute(dependency_sources, "HttpSourceProvider", returns(self.provider)),
            attribute(python_promotion, "_selection", select_before_edit),
            attribute(self.provider, "read", read_after_revert),
            attribute(python_promotion.platform, "python_version", returns("3.15.3")),
            attribute(dependency_workflows, "_resolve_candidate", Recorder(resolve)) as resolver,
            attribute(toolchain.Runtime, "inspect", returns([])),
            attribute(toolchain.Runtime, "project_environment", returns({})),
            attribute(python_updates.toolchain_config, "load", load_tools),
            attribute(toolchain.Runtime, "sync", lambda runtime: sync_tools(runtime)),
            attribute(python_updates, "run_command_live", sync),
            attribute(python_promotion, "check_promoted_installation", Recorder(raises(ValueError("installed bytes differ")))) as installed,
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            self.provider.put(yanked_api, {"info": {"name": name, "version": "2.4.0"}, "urls": [yanked_uploads[0] | {"size": "invalid"}, yanked_uploads[1]]})
            assert cli.main(arguments) == 1
            assert "artifact size must be an integer" in errors.getvalue()
            assert not resolver.calls
            assert snapshot(self.root) == before
            self.provider.put(yanked_api, {"info": {"name": name, "version": "2.4.0"}, "urls": yanked_uploads})
            if workflows or source_only:
                if workflows:
                    changed = Provider()
                    wheel, sdist = uploads("1.3.0")
                    changed.responses.update(supplier.release("1.3.0", [wheel, sdist | {"size": 13}]))
                    with attribute(dependency_sources, "HttpSourceProvider", returns(changed)):
                        assert cli.main([*arguments, "--dry-run"]) == 1
                    assert "differs from the verified adoption candidate" in errors.getvalue()
                    assert snapshot(self.root) == before
                    other = GitCommit("python", name, supplier.REPOSITORY, "d" * 40)
                    with attribute(python_promotion, "_plan_release", partial(python_promotion._plan_release, attested_commit=other)):
                        assert cli.main([*arguments, "--dry-run"]) == 1
                    assert "differs from the attested supplier commit" in errors.getvalue()
                    assert snapshot(self.root) == before
                    matching = GitCommit("python", name, supplier.REPOSITORY, supplier.COMMIT)
                    with attribute(python_promotion, "_plan_release", partial(python_promotion._plan_release, attested_commit=matching)):
                        with contextlib.redirect_stdout(io.StringIO()) as attested:
                            assert cli.main([*arguments, "--dry-run"]) == 0, errors.getvalue()
                        assert supplier.COMMIT in attested.getvalue()
                    assert snapshot(self.root) == before
                with contextlib.redirect_stdout(io.StringIO()) as preview:
                    assert cli.main([*arguments, "--dry-run"]) == 0, errors.getvalue()
                assert snapshot(self.root) == before
                output = preview.getvalue()
                assert all(name in output for name in ("dependency-sources.toml", "uv.lock", "pyproject.toml"))
                reviewed = [*arguments, "--apply-plan", output.split("Plan ID: ")[1].splitlines()[0]]
                if workflows:
                    assert supplier.CALLER in output and supplier.COMMIT in output
                    caller.write_bytes(caller.read_bytes() + b"# edited\n")
                    assert cli.main(reviewed) == 1
                    assert "changed since preview" in errors.getvalue()
                    assert snapshot(self.root) == before | {supplier.CALLER: before[supplier.CALLER] + b"# edited\n"}
                    caller.write_bytes(before[supplier.CALLER])
                if workspace:
                    cleanup = files._cleanup_temporary_paths

                    def interrupt(paths, preserved=None):
                        cleanup(paths, preserved)
                        if caller.read_bytes() == supplier.caller("1.3.0", supplier.COMMIT):
                            assert b"1.3.0" in lock.read_bytes()
                            raise KeyboardInterrupt

                    with attribute(files, "_cleanup_temporary_paths", interrupt), pytest.raises(KeyboardInterrupt):
                        cli.main(reviewed)
                    assert snapshot(self.root) == before
                assert cli.main(reviewed) == 1
                assert "installed bytes differ" in errors.getvalue()
                assert snapshot(self.root) == before
                if workflows:
                    concurrent = supplier.caller("1.3.0", supplier.COMMIT) + b"# concurrent edit\n"

                    def edit_after_sync(*args, **kwargs):
                        assert caller.read_bytes() == supplier.caller("1.3.0", supplier.COMMIT)
                        caller.write_bytes(concurrent)

                    with attribute(installed, "action", edit_after_sync):
                        assert cli.main(reviewed) == 1
                    assert "supplier workflow changed during adoption" in errors.getvalue()
                    assert snapshot(self.root) == before | {supplier.CALLER: concurrent}
                    caller.write_bytes(before[supplier.CALLER])
                    with attribute(python_updates, "_installed_supplier", returns(None)):
                        assert cli.main(reviewed) == 1
                    assert "supplier adoption requires an installed" in errors.getvalue()
                    assert snapshot(self.root) == before
                installed.action = original_install
                with (
                    attribute(registry, "_json", lambda url: json.loads(self.provider.read(url))),
                    attribute(_registry_requests._OPENER, "open", lambda req, **kwargs: WheelResponse(req.full_url, wheel_payload)),
                ):
                    assert cli.main(reviewed) == 0, errors.getvalue()
                assert b"1.3.0" in policy.read_bytes() and b"1.3.0" in manifest.read_bytes()
                assert rust.read_bytes() == original_rust and cargo.read_bytes() == original_msrv
                if workspace:
                    assert b"1.3.0" in member.read_bytes()
                if source_only:
                    assert not caller.exists()
                    return
                assert caller.read_bytes() == supplier.caller("1.3.0", supplier.COMMIT)
                caller.write_bytes(before[supplier.CALLER])
                with contextlib.redirect_stdout(io.StringIO()) as stale:
                    assert cli.main([*arguments, "--dry-run"]) == 0, errors.getvalue()
                assert caller.read_bytes() == before[supplier.CALLER]
                assert supplier.COMMIT in stale.getvalue()
                assert cli.main([*arguments, "--apply-plan", stale.getvalue().split("Plan ID: ")[1].splitlines()[0]]) == 0, errors.getvalue()
                assert caller.read_bytes() == supplier.caller("1.3.0", supplier.COMMIT)
                with contextlib.redirect_stdout(io.StringIO()) as repeat:
                    assert cli.main([*arguments, "--dry-run"]) == 0, errors.getvalue()
                assert supplier.CALLER not in repeat.getvalue()
                return
            self.provider.calls.clear()
            assert cli.main(arguments) == 1
            assert "installed bytes differ" in errors.getvalue()
            assert self.provider.calls.count(narrowed_api) == 1
            assert snapshot(self.root) == before
            assert_cache_links()
            installed.action = original_install
            with (
                attribute(registry, "_json", lambda url: json.loads(self.provider.read(url))),
                attribute(_registry_requests._OPENER, "open", lambda req, **kwargs: WheelResponse(req.full_url, wheel_payload)),
            ):
                if not workspace:
                    sync_tools.action = raises(RuntimeError("new compiler unavailable"))
                    assert cli.main(arguments) == 1, errors.getvalue()
                    assert "new compiler unavailable" in errors.getvalue()
                    assert snapshot(self.root) == before
                    assert rust.read_bytes() == original_rust
                    assert cargo.read_bytes() == original_msrv
                    sync_tools.action = returns(None)
                retained = None if workspace else self.retained_run()
                assert cli.main(arguments) == 0, errors.getvalue()
                if retained is not None:
                    path, original_digest = retained
                    with path.open("rb") as stream:
                        assert hashlib.file_digest(stream, "sha256").hexdigest() == original_digest
                expected = original_rust if workspace else original_rust.replace(b"1.98.0", b"1.101.0")
                assert rust.read_bytes() == expected
                profiles = b'\r\n[profile.dev]\r\ntrim-paths = "all"\r\n\r\n[profile.release]\r\ntrim-paths = "all"\r\n'
                adopted = original_msrv.replace(b"1.78", b"1.101.0") + profiles
                assert cargo.read_bytes() == (original_msrv if workspace else adopted)
                if not workspace:
                    assert helper.read_bytes() == helper_manifest.replace(b"1.78", b"1.101.0")
                    # First opt-in against an already pinned supplier, both with and without discovery.
                    for options in (arguments, arguments[:-2]):
                        rust.write_bytes(original_rust)
                        cargo.write_bytes(original_msrv)
                        assert cli.main(options) == 0, errors.getvalue()
                        assert rust.read_bytes() == expected
                        assert cargo.read_bytes() == adopted
                timestamp = rust.stat().st_mtime_ns
                installs = len(sync_tools.calls)
                assert cli.main(arguments) == 0, errors.getvalue()
                assert rust.stat().st_mtime_ns == timestamp
                assert len(sync_tools.calls) == installs
                assert [call.args[0].plan.rust.channel for call in sync_tools.calls] == ([] if workspace else ["1.101.0"] * 4)
            assert len(resolver.calls) == (2 if workspace else 3)
            assert len(installed.calls) == (2 if workspace else 3)
            if workspace:
                member_bytes = member.read_bytes()
                manifest.write_bytes(manifest.read_bytes() + b"\n[tool.research-repo-tools.toolchain]\ninherit-rust=true\n")
                assert cli.main(arguments[:-2]) == 1
                assert "inherit-rust-msrv = true" in errors.getvalue()
                assert cargo.read_bytes() == original_msrv and rust.read_bytes() == original_rust
                manual_msrv = original_msrv.replace(b"1.78", b"1.101")
                cargo.write_bytes(manual_msrv)
                assert cli.main(arguments[:-2]) == 0, errors.getvalue()
                assert member.read_bytes() == member_bytes
                assert rust.read_bytes() == original_rust.replace(b"1.98.0", b"1.101.0")
                assert cargo.read_bytes() == manual_msrv + profiles
        assert tomllib.loads(manifest.read_text(encoding="utf-8"))["dependency-groups"][supplier_group] == [f"{name}[python-tools]==1.3.0"]
        assert tomllib.loads(manifest.read_bytes().decode())["dependency-groups"]["dev"] == [{"include-group": "tooling"}]
        assert tomllib.loads(lock.read_text(encoding="utf-8"))["package"][1]["version"] == "1.3.0"
        if workspace:
            assert tomllib.loads(member.read_bytes().decode())["project"]["dependencies"] == [f"{name}==1.3.0"]
        assert tooling_runtime._policy_source(policy, "tooling") == tooling_runtime.ReleasePin("1.3.0")
        with substitute("research_repo_tools.dependency_artifacts.python_environment_layout", returns(None)):
            assert check_dependency_policy(self.root, provider=self.provider)[0].source == RegistryRelease("python", name, "1.3.0")

    def test_promotion_uses_project_python_range_for_build_only_declaration(self) -> None:
        text = '[project]\nrequires-python = ">=3.15,<3.16"\n[build-system]\nrequires = ["sample-pkg==1.2.3"]\n'
        (required,) = python_promotion._declared_python_support(tomllib.loads(text), "sample-pkg")
        assert required.contains("3.15.0")
        assert not required.contains("3.16.0")

    def test_supplier_plan_accounts_for_each_captured_workspace_manifest(self, subtests) -> None:
        name = "research-repo-tools"
        root_manifest = self.root / "pyproject.toml"
        grouped = (
            b'[project]\nrequires-python = ">=3.15"\n[dependency-groups]\n"Tools_With.Alias" = ["research-repo-tools==1.2.3"]\n'
            b'[tool.uv.dependency-groups.tools-with-alias]\nrequires-python = ">=3.16"\n'
        )
        member = self.root / "member" / "pyproject.toml"
        member.parent.mkdir()
        project = DependencyProject("python", ".")
        pin = RegistryRelease("python", name, "1.2.3")
        selection = dependency_policy.SourceSelection("tooling", project, pin)
        manifests = (root_manifest, member)
        self.provider.put(
            f"https://pypi.org/pypi/{name}/json",
            {
                "info": {"name": name},
                "releases": {
                    "1.2.3.post1": [{"yanked": False, "requires_python": ">=3.15"}],
                    "1.2.4": [{"yanked": False, "requires_python": ">=3.15.1"}],
                    "1.2.5": [{"yanked": False, "requires_python": ">=3.16"}],
                    "1.2.6": [{"yanked": False, "requires_python": ">=3.13,<3.15"}],
                },
            },
        )
        root_dependency = b'[project]\nrequires-python = ">=3.15"\ndependencies = ["research-repo-tools==1.2.3"]\n'
        supplier = b'dependencies = ["research-repo-tools==1.2.3"]\n'
        older_python = b'requires-python = ">=3.13,<3.15"\n'
        for root_bytes, member_bytes, interpreter, expected in (
            (grouped, b'[project]\nrequires-python = ">=3.15.1"\n' + supplier, "3.16.1", "1.2.4"),
            (root_dependency, b'[project]\nrequires-python = ">=3.16"\n', "3.16.1", "1.2.5"),
            (b"[project]\n" + supplier, b"[project]\n" + older_python, "3.13.7", "1.2.6"),
            (b"[project]\n" + older_python + supplier, b"[project]\n", "3.13.7", "1.2.6"),
            (b"[project]\n" + supplier, b"[project]\n", "3.16.1", "1.2.3.post1"),
        ):
            root_manifest.write_bytes(root_bytes)
            member.write_bytes(member_bytes)
            graph = dependency_graphs.DependencyGraph(
                project,
                self.root,
                dependency_graphs.InputSnapshot.capture(manifests),
                manifests,
                (dependency_graphs.LockedPythonDependency(pin, ((f"https://files.pythonhosted.org/{name}-1.2.3.tar.gz", "a" * 64, None),)),),
                (),
                self.root,
            )
            with (
                subtests.test(root=root_bytes, member=member_bytes),
                attribute(python_promotion, "_selection", returns((selection, b"policy", graph))),
                attribute(python_promotion.platform, "python_version", returns(interpreter)),
                attribute(python_promotion, "_compatible_release", Recorder(returns(verified := object()))) as verify,
                attribute(python_promotion, "_plan_release", Recorder(returns(planned := object()))) as plan,
            ):
                assert python_promotion.plan_supplier(self.root, "tooling", project=self.root, provider=self.provider) is planned
                assert len(plan.calls) == 1 and plan.calls[0].args[-1] is verified
                assert len(verify.calls) == 1
                assert verify.calls[-1].args[:2] == (RegistryRelease("python", name, expected), self.provider)
                assert verify.calls[-1].args[2]

    def test_workspace_exclusion_keeps_the_root_in_the_snapshot(self) -> None:
        manifest = self.root / "pyproject.toml"
        manifest.write_bytes(b'[tool.uv.workspace]\nmembers=["members/*"]\nexclude=["**"]\n')
        member = self.root / "members" / "example"
        member.mkdir(parents=True)
        (member / "pyproject.toml").write_bytes(b'[project]\nname="excluded-member"\n')
        paths = dependency_policy.project_manifests(self.root, "python")
        assert paths == (manifest.resolve(),)
        snapshot = dependency_graphs.InputSnapshot.capture(paths)
        manifest.write_bytes(b"[tool.uv.workspace]\nmembers=[]\n")
        with pytest.raises(ValueError, match="changed"):
            snapshot.verify()

    def test_promotion_selects_release_covering_the_marked_python_range(self, subtests) -> None:
        self.provider.put(
            "https://pypi.org/pypi/sample-pkg/json",
            {
                "info": {"name": "sample-pkg"},
                "releases": {
                    "1.2.4": [{"yanked": False, "requires_python": ">=3.16.dev0"}],
                    "1.2.5": [{"yanked": False, "requires_python": ">=3.16"}],
                    "1.2.6": [{"yanked": False, "requires_python": ">=3.16.1"}],
                },
            },
        )
        for marker, includes_prereleases in (
            ('python_version == "3.16"', True),
            ('python_version >= "3.16"', True),
            ('python_version > "3.15"', True),
            ('"3.15" < python_version', True),
            ('python_full_version >= "3.16" and (sys_platform == "win32" or python_version != "3.17")', False),
            ('(python_version == "3.16" and sys_platform == "win32") or python_version >= "3.17"', True),
        ):
            with subtests.test(marker=marker), attribute(python_promotion.platform, "python_version", returns("3.16.2")):
                entry = json.dumps(f"sample-pkg==1.2.3; {marker}")
                manifest = f'[project]\nrequires-python = ">=3.15"\ndependencies = [{entry}]\n'
                (support,) = python_promotion._declared_python_support(tomllib.loads(manifest), "sample-pkg")
                assert not support.contains("3.15.9")
                assert support.contains("3.16.0rc1") == includes_prereleases
                assert support.contains("3.16.0")
                expected = (Version("1.2.4"),) if includes_prereleases else (Version("1.2.5"), Version("1.2.4"))
                assert (
                    python_promotion._candidates(self.provider, "sample-pkg", Version("1.2.3"), SpecifierSet(), False, newer=True, python_support=(support,))
                    == expected
                )

    def test_promotion_requires_typed_python_constraints_on_candidate_uploads(self, subtests) -> None:
        url = "https://pypi.org/pypi/sample-pkg/json"
        for raw in (False, 0, [], {}):
            self.provider.put(url, {"info": {"name": "sample-pkg"}, "releases": {"1.2.4": [{"yanked": False, "requires_python": raw}]}})
            with subtests.test(raw=raw), pytest.raises(ValueError, match="requires_python"):
                python_promotion._candidates(self.provider, "sample-pkg", Version("1.2.3"), SpecifierSet(), False)
        for upload in ({"yanked": False}, {"yanked": False, "requires_python": None}, {"yanked": False, "requires_python": ""}):
            self.provider.put(url, {"info": {"name": "sample-pkg"}, "releases": {"1.2.4": [upload]}})
            assert python_promotion._candidates(self.provider, "sample-pkg", Version("1.2.3"), SpecifierSet(), False) == (Version("1.2.4"),)
        for uploads in ({}, [False], [{}], [{"yanked": 0}]):
            self.provider.put(url, {"info": {"name": "sample-pkg"}, "releases": {"1.2.4": [{"yanked": False}], "1.2.5": uploads}})
            with subtests.test(uploads=uploads), pytest.raises(ValueError):
                python_promotion._candidates(self.provider, "sample-pkg", Version("1.2.3"), SpecifierSet(), False)

    def test_promotion_binds_artifacts_to_pin_and_rolls_back_failed_sync(self) -> None:
        self.assert_promotion(".")

    def test_promotion_from_a_git_subdirectory(self) -> None:
        self.assert_promotion("packages/sample-pkg")

    def assert_promotion(self, directory: str) -> None:
        self.python(git=True, directory=directory)
        subdirectory = f',subdirectory="{directory}"' if directory != "." else ""
        manifest = self.root / "pyproject.toml"
        manifest.write_bytes(
            manifest.read_bytes()
            + (
                f'[tool.uv.sources]\nsample-pkg={{git="https://github.com/example/upstream.git",rev="{COMMIT}"{subdirectory}}}\n'
                '[dependency-groups]\ntooling=["sample-pkg[feature]==1.2.3"]\ndev=[{include-group="tooling"}]\n'
                "[tool.research-repo-tools.toolchain]\ninherit-python=true\ninherit-python-tools=true\n"
            ).encode()
        )
        self.provider.put("https://api.github.com/repos/example/upstream", {"id": 42, "full_name": "example/upstream"})
        info = {"name": "sample-pkg", "version": "1.2.3"}
        sdist_url = "https://files.pythonhosted.org/packages/fixture/sample_pkg-1.2.3.tar.gz"
        uploads = [
            {
                "filename": url.rsplit("/", 1)[1],
                "url": url,
                "size": len(payload),
                "digests": {"sha256": hashlib.sha256(payload).hexdigest()},
                "yanked": False,
                "packagetype": kind,
            }
            for url, payload, kind in ((PYTHON_URL, b"wheel fixture", "bdist_wheel"), (sdist_url, b"sdist fixture", "sdist"))
        ]
        self.provider.responses[PYTHON_URL] = b"wheel fixture"
        self.provider.responses[sdist_url] = b"sdist fixture"
        self.provider.put(PYTHON_API, {"info": info, "urls": uploads})
        self.provider.put(
            "https://pypi.org/pypi/sample-pkg/json",
            {
                "info": info,
                "releases": {"1.2.3": uploads, "1.2.4": [{"yanked": True}], "1.3.0rc1": uploads, "1.3.0": [{"yanked": False, "requires_python": ">=3.15.1"}]},
            },
        )
        built = "d" * 40
        self.provider.git("python", commit=built, directory=directory)
        self.provider.put("https://api.github.com/repos/example/upstream", {"id": 42, "full_name": "example/upstream"})
        comparison = f"https://api.github.com/repos/example/upstream/compare/{COMMIT}...{built}?per_page=1"

        def comparison_result(status, behind, base):
            self.provider.put(comparison, {"status": status, "behind_by": behind, "base_commit": {"sha": COMMIT}, "merge_base_commit": {"sha": base}})

        comparison_result("diverged", 1, "e" * 40)
        evidence = {
            "commit": built,
            "tag": "v1.2.3",
            "promotion_run": 99,
            "promotion_attempt": 1,
            "manifest": json.dumps({"repository": "example/upstream", "repository_id": 42}),
        }
        asset = json.dumps(
            {"schema": "https://github.com/example/upstream/attestations/release-promotion/v1", "evidence": evidence, "promotion_bundle": "fake bundle"}
        ).encode()
        release_url = "https://api.github.com/repos/example/upstream/releases/tags/v1.2.3"
        self.provider.put(
            release_url,
            {
                "tag_name": "v1.2.3",
                "draft": False,
                "prerelease": False,
                "assets": [{"name": release_validation.BUNDLE, "id": 1, "size": len(asset), "digest": "sha256:" + hashlib.sha256(asset).hexdigest()}],
            },
        )
        environment = self.root / ".venv"
        environment.mkdir()
        (environment / "pyvenv.cfg").write_bytes(b"original interpreter")
        (environment / "user-file").write_bytes(b"original environment bytes")
        before = snapshot(self.root)

        def resolve(root, _verified, **_kwargs):
            self.python_lock(root=root)
            lock = root / "uv.lock"
            wheel_digest = hashlib.sha256(self.provider.responses[PYTHON_URL]).hexdigest()
            sdist_digest = hashlib.sha256(self.provider.responses[sdist_url]).hexdigest()
            original = lock.read_bytes().replace(DIGEST.encode(), wheel_digest.encode()).replace(b"size=12", b"size=13")
            lock.write_bytes(original + f'sdist={{url="{sdist_url}",hash="sha256:{sdist_digest}",size=13}}\n'.encode())

        with (
            attribute(python_promotion, "HttpSourceProvider", returns(self.provider)),
            attribute(python_promotion, "_download", returns(asset)),
            attribute(python_promotion.platform, "python_version", returns("3.15.2")),
            attribute(release_validation, "verify_attestation", Recorder()) as verify,
            attribute(dependency_workflows, "_resolve_candidate", Recorder(resolve)) as resolve_lock,
            attribute(toolchain.Runtime, "inspect", returns([])),
            attribute(toolchain.Runtime, "project_environment", returns({})),
            attribute(python_updates.toolchain_config, "load", returns(None)),
        ):
            settings = config.load(root=self.root)
            assert python_updates.update(settings, promote="upstream") == 0
            assert "https://api.github.com/repos/example/upstream/releases/tags/v1.3.0" not in self.provider.calls
            assert not verify.calls
            assert not resolve_lock.calls
            assert snapshot(self.root) == before
            comparison_result("ahead", 0, COMMIT)
            self.provider.put(PYTHON_API, {"info": info, "urls": [upload | {"yanked": True} for upload in uploads]})
            assert python_updates.update(settings, promote="upstream") == 0
            assert snapshot(self.root) == before
            assert not verify.calls
            assert not resolve_lock.calls
            self.provider.put(PYTHON_API, {"info": info, "urls": uploads})
            source = (Path(directory) / "pyproject.toml").as_posix()
            url = f"https://raw.githubusercontent.com/example/upstream/{built}/{source}"
            mismatched = self.provider.responses[url].replace(b"1.2.3", b"1.2.4")
            assert mismatched != self.provider.responses[url]
            with temporary_mapping(self.provider.responses, {url: mismatched}), pytest.raises(ValueError, match="attested source metadata differs"):
                python_updates.update(settings, promote="upstream")
            assert not verify.calls and not resolve_lock.calls
            assert snapshot(self.root) == before
            verify.action = raises(ValueError("signature mismatch"))
            with pytest.raises(ValueError, match="signature mismatch"):
                python_updates.update(settings, promote="upstream")
            verify.action = returns(None)
            assert snapshot(self.root) == before
            assert not resolve_lock.calls
            verify.calls.clear()

            def fail_sync(_uv, args, **_kwargs):
                assert args[:2] == ["sync", "--locked"]
                assert COMMIT.encode() not in manifest.read_bytes()
                assert b'version = "1.2.3"' in (self.root / "dependency-sources.toml").read_bytes()
                environment.mkdir()
                (environment / "partial").write_bytes(b"incomplete")
                raise ValueError("injected install failure")

            with attribute(python_updates, "run_command_live", fail_sync), pytest.raises(ValueError, match="injected install failure"):
                python_updates.update(settings, promote="upstream")
            assert snapshot(self.root) == before
            assert len(verify.calls) == 2
            with (
                attribute(python_updates, "run_command_live", Recorder()) as sync,
                attribute(python_promotion, "check_promoted_installation", Recorder()) as installed,
            ):
                assert python_updates.update(settings, promote="upstream") == 0
                assert len(sync.calls) == 1
                assert len(installed.calls) == 1
            final = tomllib.loads(manifest.read_text(encoding="utf-8"))
            assert final["dependency-groups"]["dev"] == [{"include-group": "tooling"}]
            assert final["project"]["dependencies"] == ['sample-pkg[feature]==1.2.3; python_version >= "3.15"']
            assert final["tool"]["uv"]["sources"] == {}
            assert final["tool"]["research-repo-tools"]["toolchain"] == {"inherit-python": True, "inherit-python-tools": True}
            policy = load_policy(self.root)
            assert policy is not None
            assert policy.selections[0].source == RegistryRelease("python", "sample-pkg", "1.2.3")
            plan, promoted_root = installed.calls[-1].args
            lock = promoted_root / "uv.lock"
            original_lock = lock.read_bytes()
            wheel_hash = hashlib.sha256(self.provider.responses[PYTHON_URL]).hexdigest().encode()
            assert wheel_hash in original_lock
            lock.write_bytes(original_lock.replace(wheel_hash, b"0" * 64))
            with pytest.raises(ValueError, match="outside the verified promotion"):
                python_promotion.check_promoted_lock(plan, promoted_root)

    def test_preview_apply_commit_and_published_transition_preserve_options_and_evidence(self, subtests) -> None:
        for ecosystem in ("python", "cargo"):
            with subtests.test(ecosystem=ecosystem):
                (self.python if ecosystem == "python" else self.cargo)()
                self.policy(ecosystem, git=True)
                evidence = self.root / "rehearsal.json"
                evidence.write_bytes(b'{"old":"retained"}\r\n')
                original = snapshot(self.root)

                def resolve(root: Path, verified: VerifiedSource, *, checkout: Path, candidate_checkout: Path) -> None:
                    assert checkout == self.root
                    assert root.is_relative_to(candidate_checkout)
                    (self.python_lock if ecosystem == "python" else self.cargo_lock)(root=root, git=isinstance(verified.source, GitCommit))

                with attribute(dependency_workflows, "_resolve_candidate", resolve):
                    plan = plan_source(self.root, "upstream", provider=self.provider)
                assert snapshot(self.root) == original
                assert COMMIT in plan.diff()
                assert "lock" in plan.diff()
                apply_source(plan, provider=self.provider)
                manifest = self.root / ("pyproject.toml" if ecosystem == "python" else "Cargo.toml")
                data = tomllib.loads(manifest.read_text(encoding="utf-8"))
                if ecosystem == "python":
                    assert data["tool"]["uv"]["sources"]["sample-pkg"] == {"git": "https://github.com/example/upstream.git", "rev": COMMIT}
                    assert data["project"]["dependencies"] == ['sample-pkg[feature]==1.2.3; python_version >= "3.15"']
                else:
                    dep = data["dependencies"]["renamed"]
                    assert dep == {
                        "package": "sample-crate",
                        "version": "=1.2.3",
                        "features": ["extra"],
                        "optional": True,
                        "git": "https://github.com/example/upstream.git",
                        "rev": COMMIT,
                    }
                assert b"\r\n" in manifest.read_bytes()
                assert evidence.read_bytes() == b'{"old":"retained"}\r\n'
                self.policy(ecosystem)
                with pytest.raises(ValueError, match="changed"):
                    apply_source(plan, provider=self.provider)
                with attribute(dependency_workflows, "_resolve_candidate", resolve):
                    published = plan_source(self.root, "upstream", provider=self.provider)
                apply_source(published, provider=self.provider)
                assert COMMIT.encode() not in manifest.read_bytes()
                assert evidence.read_bytes() == b'{"old":"retained"}\r\n'
                check_dependency_policy(self.root, provider=self.provider)

    def test_failed_resolution_concurrent_change_and_publication_failure_preserve_inputs(self) -> None:
        self.python()
        self.policy("python", git=True)
        original = snapshot(self.root)
        with attribute(dependency_workflows, "_resolve_candidate", raises(ValueError("resolution failed"))):
            with pytest.raises(ValueError, match="resolution failed"):
                plan_source(self.root, "upstream", provider=self.provider)
        assert snapshot(self.root) == original
        with attribute(dependency_workflows, "_resolve_candidate", lambda root, verified, **_kwargs: self.python_lock(root=root, git=True)):
            plan = plan_source(self.root, "upstream", provider=self.provider)
        marker = self.root / "concurrent.txt"
        marker.write_bytes(b"user bytes")
        with pytest.raises(ValueError, match="inventory changed"):
            apply_source(plan, provider=self.provider)
        marker.unlink()
        cache_file = self.root / ".uv-cache" / "entry"
        cache_file.parent.mkdir()
        original_cache = b"cache entry created after planning"
        cache_file.write_bytes(original_cache)
        real_replace = files._replace_path
        attempts = 0

        def fail_second(source: Path, target: Path) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise OSError("publication failed")
            real_replace(source, target)

        with attribute(files, "_replace_path", fail_second):
            with pytest.raises(OSError, match="publication failed"):
                apply_source(plan, provider=self.provider)
        assert snapshot(self.root) == original | {".uv-cache/entry": original_cache}
        cache_file.write_bytes(b"updated cache entry")
        apply_source(plan, provider=self.provider)
        assert COMMIT.encode() in (self.root / "uv.lock").read_bytes()

    def retained_run(self) -> tuple[Path, str]:
        path = self.root / "retained-run.json"
        # Generate on disk without allocating a second checkout-sized object.
        with path.open("wb") as stream:
            stream.seek(128 * 1024 * 1024)
            stream.write(b"X")
        with path.open("rb") as stream:
            return path, hashlib.file_digest(stream, "sha256").hexdigest()

    def test_large_ignored_evidence_is_copied_rechecked_and_preserved_on_git_transition(self) -> None:
        from research_repo_tools import cli

        self.python()
        self.policy("python", git=True)
        data, digest = self.retained_run()
        (self.root / ".gitignore").write_bytes(b"retained-run.json\n")
        declarations = {path: path.read_bytes() for path in (self.root / name for name in ("pyproject.toml", "uv.lock", "dependency-sources.toml"))}

        def resolve(root: Path, _verified: VerifiedSource, **_kwargs: object) -> None:
            with (root / data.name).open("rb") as stream:
                assert hashlib.file_digest(stream, "sha256").hexdigest() == digest
            self.python_lock(root=root, git=True)

        with attribute(dependency_workflows, "_resolve_candidate", resolve):
            plan = plan_source(self.root, "upstream", provider=self.provider)
            with data.open("r+b") as stream:
                stream.seek(-1, os.SEEK_END)
                stream.write(b"Y")
            with pytest.raises(ValueError, match="inputs changed"):
                apply_source(plan, provider=self.provider)
            assert {path: path.read_bytes() for path in declarations} == declarations
            with data.open("r+b") as stream:
                stream.seek(-1, os.SEEK_END)
                stream.write(b"X")
            args = ["--root", str(self.root), "deps", "source", "upstream"]
            with attribute(dependency_sources.HttpSourceProvider, "read", staticmethod(self.provider.read)), contextlib.redirect_stdout(io.StringIO()):
                assert cli.main(args) == 0
                assert {path: path.read_bytes() for path in declarations} == declarations
                assert cli.main([*args, "--apply"]) == 0
        assert COMMIT.encode() in (self.root / "uv.lock").read_bytes()
        with data.open("rb") as stream:
            assert hashlib.file_digest(stream, "sha256").hexdigest() == digest

    def test_resolver_metadata_and_inventory_keep_their_limits(self) -> None:
        self.python()
        self.policy("python", git=True)
        manifest = self.root / "pyproject.toml"
        manifest.write_bytes(manifest.read_bytes() + b"#" * 2049)
        before = snapshot(self.root)
        for key, limit in (("MAX_SNAPSHOT_FILE_BYTES", 2048), ("MAX_SNAPSHOT_BYTES", sum(map(len, before.values())) - 1)):
            with attribute(dependency_policy, key, limit), attribute(dependency_workflows, "_resolve_candidate", Recorder()) as resolve:
                with pytest.raises(ValueError, match="byte limit"):
                    plan_source(self.root, "upstream", provider=self.provider)
                assert not resolve.calls
        with attribute(dependency_workflows, "MAX_SNAPSHOT_FILES", 2), pytest.raises(ValueError, match="entry-count limit"):
            plan_source(self.root, "upstream", provider=self.provider)
        assert snapshot(self.root) == before

    def test_disappearing_resolver_config_aborts_source_plan_before_resolution(self) -> None:
        self.python()
        self.policy("python", git=True)
        original = snapshot(self.root)
        config = self.root / "uv.toml"
        config.write_bytes(b"# local resolver settings\n")
        list_files = dependency_workflows._source_files

        def remove_after_inventory(root: Path, manifests: tuple[Path, ...]) -> tuple[Path, ...]:
            paths = list_files(root, manifests)
            assert config in paths
            config.unlink()
            return paths

        with (
            attribute(dependency_workflows, "_source_files", remove_after_inventory),
            attribute(dependency_workflows, "_resolve_candidate", Recorder()) as resolve,
        ):
            with pytest.raises(ValueError, match="dependency inputs changed") as caught:
                plan_source(self.root, "upstream", provider=self.provider)
            assert str(config) in str(caught.value)
            assert not resolve.calls
        assert snapshot(self.root) == original

    def test_source_copy_keeps_declared_workspaces_inside_normally_excluded_directories(self) -> None:
        self.cargo()
        self.policy("cargo", git=True)
        manifest = self.root / "Cargo.toml"
        manifest.write_bytes(manifest.read_bytes() + b'[workspace]\nmembers=["target/support"]\n')
        member = self.root / "target/support"
        member.mkdir(parents=True)
        (member / "Cargo.toml").write_bytes(b'[package]\nname="support"\nversion="0.1.0"\n')
        (member / "source.rs").write_bytes(b"// resolver input\r\n")

        def resolve(root: Path, _verified: VerifiedSource, **_kwargs: object) -> None:
            assert (root / "target/support/source.rs").read_bytes() == b"// resolver input\r\n"
            self.cargo_lock(root=root, git=True)

        with attribute(dependency_workflows, "_resolve_candidate", resolve):
            plan = plan_source(self.root, "upstream", provider=self.provider)
        assert member / "source.rs" in dict(plan.streamed)

    @pytest.mark.parametrize("included", [False, True])
    def test_cargo_proof_rejects_project_lockfile_redirect(self, included):
        self.cargo()
        config = self.root / ".cargo"
        config.mkdir()
        settings = config / "config.toml"
        if included:
            settings.write_bytes(b'include = ["resolver.toml"]\n')
            settings = config / "resolver.toml"
        settings.write_bytes(b'[resolver]\nlockfile-path = "redirect/Cargo.lock"\n')
        with pytest.raises(ValueError, match="lockfile-path"):
            check_dependency_policy(self.root, provider=self.provider)
        assert not self.native.calls

    @pytest.mark.parametrize(
        ("includes", "error"),
        [
            ('"missing.toml"', "required Cargo include"),
            ('{path="missing.toml",optional=true}, "missing.toml"', "required Cargo include"),
            ('"config.toml"', "include cycle"),
            ('"nested.toml"', "include cycle"),
        ],
    )
    def test_cargo_proof_rejects_invalid_includes_before_native_work(self, includes, error):
        self.cargo()
        config = self.root / ".cargo"
        config.mkdir()
        (config / "config.toml").write_bytes(f"include = [{includes}]\n".encode())
        (config / "nested.toml").write_bytes(b'include = ["../.cargo/config.toml"]\n')
        with pytest.raises(ValueError, match=error):
            check_dependency_policy(self.root, provider=self.provider)
        assert not self.native.calls

    def test_cargo_proof_tracks_shared_includes_and_optional_absences(self):
        self.cargo()
        config = self.root / ".cargo"
        config.mkdir()
        (config / "config.toml").write_bytes(b'include = ["left.toml", "right.toml"]\n')
        for name in ("left.toml", "right.toml"):
            (config / name).write_bytes(b'include = ["shared.toml", {path="later.toml",optional=true}]\n')
        shared = config / "shared.toml"
        shared.write_bytes(b"[net]\noffline=true\n")
        graph = dependency_graphs.inspect_project(self.root, DependencyProject("cargo"))
        assert [payload for path, payload in graph.snapshot.files if path == shared] == [shared.read_bytes()]
        later = config / "later.toml"
        assert dict(graph.snapshot.files)[later] is None
        later.write_bytes(b"")
        with pytest.raises(ValueError, match="inputs changed"):
            graph.snapshot.verify()

    @pytest.mark.parametrize("relative", [True, False], ids=["relative", "empty"])
    def test_cargo_proof_checks_home_in_project_context(self, monkeypatch, relative):
        self.cargo()
        home = self.root / "project home" if relative else self.root / "user/.cargo"
        home.mkdir(parents=True)
        (home / "config.toml").write_bytes(b'include=["locks.toml"]\n')
        (home / "locks.toml").write_bytes(b'[resolver]\nlockfile-path="other/Cargo.lock"\n')
        monkeypatch.setenv("CARGO_HOME", home.name if relative else "")
        if not relative:
            monkeypatch.setattr(Path, "home", staticmethod(lambda: home.parent))
        assert not Path.cwd().samefile(self.root)
        with pytest.raises(ValueError, match="lockfile-path"):
            check_dependency_policy(self.root, provider=self.provider)
        assert not self.native.calls

    def test_cargo_proof_rechecks_the_original_home_path_after_a_directory_link_changes(self):
        self.cargo()
        target = self.root / "original"
        target.mkdir()
        (target / "config.toml").write_bytes(b"[net]\noffline=true\n")
        home = self.root / "managed"
        link_directory(home, target)
        with temporary_mapping(os.environ, {"CARGO_HOME": str(home)}):
            graph = dependency_graphs.inspect_project(self.root, DependencyProject("cargo"))
            home.rename(self.root / "previous")
            home.mkdir()
            (home / "config.toml").write_bytes(b'[resolver]\nlockfile-path="other/Cargo.lock"\n')
            with pytest.raises(ValueError, match="inputs changed"):
                graph.snapshot.verify()

    def test_relative_cargo_home_survives_isolated_resolver_working_directories(self):
        self.cargo()
        proof = verify_source(GitCommit("cargo", "sample-crate", "example/upstream", COMMIT), provider=self.provider)
        candidate = self.root / "scratch/checkout"
        project = candidate / "member"
        project.mkdir(parents=True)
        with (
            temporary_mapping(os.environ, {"CARGO_HOME": "managed cargo"}),
            attribute(process, "resolve_executable", returns(Path(sys.executable))),
            attribute(process, "run_command", Recorder(returns(subprocess.CompletedProcess([], 0, str(Path(sys.executable)), "")))) as run,
        ):
            dependency_workflows._resolve_candidate(project, proof, checkout=self.root, candidate_checkout=candidate)
            assert run.calls[-1].kwargs["env"]["CARGO_HOME"] == str(self.root / "member/managed cargo")
            graph = dependency_graphs.inspect_project(self.root, DependencyProject("cargo"))
            run.action = raises(subprocess.CalledProcessError(1, "cargo"))
            with attribute(dependency_graphs, "_resolve_cargo", returns(Path(sys.executable))), pytest.raises(ValueError, match="offline Cargo metadata"):
                dependency_graphs.check_native_graph(graph)
            assert run.calls[-1].kwargs["env"]["CARGO_HOME"] == str(self.root / "managed cargo")

    @pytest.mark.parametrize(
        ("limit", "error"),
        [
            ("MAX_SNAPSHOT_FILE_BYTES", "byte limit"),
            ("MAX_SNAPSHOT_BYTES", "byte limit"),
            ("MAX_SNAPSHOT_FILES", "file-count limit"),
            (None, "regular file"),
        ],
    )
    def test_cargo_resolver_bounds_ancestor_includes_before_launch(self, limit, error):
        cwd = self.root / "temporary"
        cwd.mkdir()
        config = self.root / ".cargo"
        config.mkdir()
        env = {"CARGO_HOME": str(self.root / "home")}
        (config / "config.toml").write_bytes(b'include=["settings.toml"]\n')
        included = config / "settings.toml"
        if limit is None:
            included.mkdir()
        else:
            included.write_bytes(b"#" * (40 if limit == "MAX_SNAPSHOT_BYTES" else 64))
        with (
            attribute(dependency_policy, limit, 3 if limit == "MAX_SNAPSHOT_FILES" else 48) if limit else contextlib.nullcontext(),
            attribute(process, "resolve_executable", Recorder(returns(Path(sys.executable)))) as resolve,
            attribute(process, "run_command", Recorder(returns(subprocess.CompletedProcess([], 0, str(Path(sys.executable)), "")))) as run,
            pytest.raises(ValueError, match=error),
        ):
            dependency_graphs._resolve_cargo(cwd=cwd, environment=env, checkouts=())
        assert not resolve.calls and not run.calls

    def test_cargo_resolver_charges_shared_include_only_once(self):
        config = self.root / ".cargo"
        config.mkdir()
        (config / "config.toml").write_bytes(b'include=["left.toml","right.toml"]\n')
        for name in ("left.toml", "right.toml"):
            (config / name).write_bytes(b'include=["shared.toml"]\n')
        shared = config / "shared.toml"
        shared.write_bytes(b"#" * 128)
        total = sum(path.stat().st_size for path in config.iterdir())
        with (
            attribute(dependency_policy, "MAX_SNAPSHOT_BYTES", total),
            attribute(dependency_policy, "_read_input", Recorder(dependency_policy._read_input)) as read,
            attribute(process, "resolve_executable", returns(Path(sys.executable))),
            attribute(process, "run_command", returns(subprocess.CompletedProcess([], 0, str(Path(sys.executable)), ""))),
        ):
            dependency_graphs._resolve_cargo(cwd=self.root, environment={"CARGO_HOME": str(self.root / "home")}, checkouts=())
        assert sum(call.args[0] == shared for call in read.calls) == 1

    @pytest.mark.parametrize("source", ["home", "ancestor"])
    def test_candidate_rejects_redirects_before_cargo_update(self, source):
        self.cargo()
        original = (self.root / "Cargo.lock").read_bytes()
        proof = verify_source(GitCommit("cargo", "sample-crate", "example/upstream", COMMIT), provider=self.provider)
        candidate = self.root / "scratch/checkout"
        candidate.mkdir(parents=True)
        home = self.root / "managed cargo"
        config = home if source == "home" else candidate.parent / ".cargo"
        config.mkdir()
        (config / "config.toml").write_bytes(b'include = ["resolver.toml"]\n')
        (config / "resolver.toml").write_bytes(f"[resolver]\nlockfile-path = {json.dumps(str(self.root / 'Cargo.lock'))}\n".encode())
        with (
            temporary_mapping(os.environ, {"CARGO_HOME": str(home)}),
            attribute(process, "resolve_executable", returns(Path(sys.executable))),
            attribute(process, "run_command", Recorder(returns(subprocess.CompletedProcess([], 0, str(Path(sys.executable)), "")))) as run,
            pytest.raises(ValueError, match="lockfile-path"),
        ):
            dependency_workflows._resolve_candidate(candidate, proof, checkout=self.root, candidate_checkout=candidate)
        assert not run.calls
        assert (self.root / "Cargo.lock").read_bytes() == original

    def test_resolver_preserves_managed_homes_but_excludes_overrides_and_credentials(self) -> None:
        self.provider.git("cargo")
        proof = verify_source(GitCommit("cargo", "sample-crate", "example/upstream", COMMIT), provider=self.provider)
        settings = {
            "CARGO_HOME": str(self.root / "managed cargo"),
            "RUSTUP_HOME": str(self.root / "managed rustup"),
            "RUSTUP_TOOLCHAIN": "managed-toolchain",
            "CARGO_NET_GIT_FETCH_WITH_CLI": "true",
            "CARGO_BUILD_RUSTC_WRAPPER": "untrusted-wrapper",
            "RUSTFLAGS": "untrusted-flags",
            "GITHUB_TOKEN": "secret",
            "GH_TOKEN": "secret",
            "RRT_GITHUB_LOOKUP_TOKEN": "secret",
            "UV_INDEX_URL": "https://example.invalid",
            "PATH": str(self.root) + os.pathsep + os.environ.get("PATH", ""),
        }
        with (
            temporary_mapping(os.environ, settings),
            attribute(process, "resolve_executable", returns(Path(sys.executable))),
            attribute(process, "run_command", Recorder(returns(subprocess.CompletedProcess([], 0, str(Path(sys.executable)), "")))) as run,
        ):
            dependency_workflows._resolve_candidate(self.root, proof, checkout=self.root, candidate_checkout=self.root)
        environment = run.calls[-1].kwargs["env"]
        assert environment["CARGO_HOME"] == settings["CARGO_HOME"]
        assert environment["RUSTUP_HOME"] == settings["RUSTUP_HOME"]
        assert environment["RUSTUP_TOOLCHAIN"] == settings["RUSTUP_TOOLCHAIN"]
        assert environment["CARGO_NET_GIT_FETCH_WITH_CLI"] == "true"
        assert not set(settings) - {"CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "CARGO_NET_GIT_FETCH_WITH_CLI", "PATH"} & environment.keys()
        assert str(self.root) not in environment["PATH"].split(os.pathsep)

    def test_python_resolver_excludes_checkout_aliases_from_path_and_selection(self, resources, subtests) -> None:
        proof = verify_source(RegistryRelease("python", "sample-pkg", "1.2.3"), provider=self.provider)
        checkout, candidate = self.root / "observed", self.root / "candidate"
        excluded = []
        for root in (checkout, candidate):
            (root / "bin").mkdir(parents=True)
            alias = root.with_name(root.name.upper())
            resources.enter_context(directory_alias(root, alias))
            (alias / "bin").mkdir(exist_ok=True)
            excluded.append(alias / "bin")
        trusted = self.root / "trusted tools"
        trusted.mkdir()
        project = candidate / "project"
        project.mkdir()
        manifest = project / "pyproject.toml"
        manifest.write_bytes(b'[project]\nname="candidate"\nversion="1.0"\n')
        original = manifest.read_bytes()
        with (
            temporary_mapping(os.environ, {"PATH": os.pathsep.join(map(str, (*excluded, trusted)))}),
            attribute(process, "resolve_executable", Recorder(returns(Path(sys.executable)))) as resolve,
            attribute(process, "run_command", Recorder(returns(subprocess.CompletedProcess([], 0, "", "")))) as run,
        ):
            dependency_workflows._resolve_candidate(project, proof, checkout=checkout, candidate_checkout=candidate)
            assert resolve.calls[-1].kwargs["env"]["PATH"] == str(trusted)
            assert run.calls[-1].kwargs["env"]["PATH"] == str(trusted)
            assert run.calls[-1].args[0] == Path(sys.executable)
            assert len(run.calls) == 1
            run.calls.clear()
            for directory in excluded:
                resolve.action = returns(directory / "uv")
                with subtests.test(directory=directory), pytest.raises(ValueError, match="outside the candidate checkout"):
                    dependency_workflows._resolve_candidate(project, proof, checkout=checkout, candidate_checkout=candidate)
                assert not run.calls
        assert manifest.read_bytes() == original

    def test_native_rustup_cargo_selection_rejects_both_checkouts_and_accepts_external_toolchains(self, subtests) -> None:
        self.cargo()
        proof = verify_source(GitCommit("cargo", "sample-crate", "example/upstream", COMMIT), provider=self.provider)
        with tempfile.TemporaryDirectory(prefix="cargo selection café ") as directory:
            arena = Path(directory).resolve()
            candidate = arena / "checkout"
            project = candidate / "project"
            project.mkdir(parents=True)
            (project / "Cargo.toml").write_bytes(b'[package]\nname="consumer"\nversion="0.1.0"\n')
            trusted = arena / "trusted"
            (trusted / "bin").mkdir(parents=True)
            binary_name = "cargo.exe" if sys.platform == "win32" else "cargo"
            binary = trusted / "bin" / binary_name

            # The two launchers must be independent binaries, even when the real tools are hard links.
            wrappers = arena / "wrappers"
            wrappers.mkdir()
            rustup_launcher = wrappers / ("rustup.exe" if sys.platform == "win32" else "rustup")
            for target, tool in ((binary, None), (wrappers / binary_name, "cargo"), (rustup_launcher, "rustup")):
                forward = str(process.resolve_executable(tool, cwd=arena)) if tool else ""
                process.run_command(
                    "rustc",
                    [str(FIXTURES / "rust/toolchain_probe.rs"), "-o", str(target)],
                    cwd=arena,
                    env=os.environ | {"RRT_TEST_FORWARD": forward},
                )
            assert not (wrappers / binary_name).samefile(rustup_launcher)
            assert (wrappers / binary_name).read_bytes() != rustup_launcher.read_bytes()
            for index, toolchain_directory in enumerate((self.root / "toolchain", candidate / "toolchain", trusted)):
                if toolchain_directory != trusted:
                    (toolchain_directory / "bin").mkdir(parents=True)
                    shutil.copy2(binary, toolchain_directory / "bin" / binary_name)
                for wrapped in (False, True):
                    marker = self.root / f"cargo-ran-{index}-{wrapped}"
                    environment = {
                        "RUSTUP_TOOLCHAIN": str(toolchain_directory),
                        "RRT_CARGO_PROBE_MARKER": str(marker),
                        "PATH": str(wrappers) + os.pathsep + os.environ["PATH"] if wrapped else os.environ["PATH"],
                    }
                    with subtests.test(toolchain=toolchain_directory, wrapped=wrapped), temporary_mapping(os.environ, environment):
                        if toolchain_directory == trusted:
                            dependency_workflows._resolve_candidate(project, proof, checkout=self.root, candidate_checkout=candidate)
                            assert marker.read_bytes() == b"selected"
                            marker.unlink()
                        else:
                            with pytest.raises(ValueError, match="outside dependency checkouts"):
                                dependency_workflows._resolve_candidate(project, proof, checkout=self.root, candidate_checkout=candidate)
                            assert not marker.exists()
                            if toolchain_directory.is_relative_to(self.root):
                                graph = dependency_graphs.inspect_project(self.root, DependencyProject("cargo"))
                                with pytest.raises(ValueError, match="outside dependency checkouts"):
                                    dependency_graphs.check_native_graph(graph)
                                assert not marker.exists()

    def test_cli_preview_and_release_gate_share_the_public_policy(self) -> None:
        self.python()
        self.policy("python", git=True)
        before = snapshot(self.root)
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            attribute(dependency_sources, "HttpSourceProvider", returns(self.provider)),
            attribute(dependency_workflows, "_resolve_candidate", lambda root, verified, **_kwargs: self.python_lock(root=root, git=True)),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            assert cli.main(["--root", str(self.root), "deps", "source", "upstream"]) == 0
            assert cli.main(["--root", str(self.root), "release", "dependencies"]) == 1
        assert COMMIT in stdout.getvalue()
        assert "development commit" in stderr.getvalue()
        assert snapshot(self.root) == before

    def test_policy_rejects_competing_or_ambiguous_boundaries(self, subtests) -> None:
        for data in (
            {"schema": 1, "projects": {}},
            {"schema": True, "projects": {"main": {"ecosystem": "cargo"}}},
            {"schema": 1, "projects": {"main": {"ecosystem": "npm"}}},
            {"schema": 1, "projects": {"main": {"ecosystem": "cargo", "release-owned": [".", "."]}}},
            {"schema": 1, "projects": {"one": {"ecosystem": "cargo"}, "two": {"ecosystem": "cargo"}}},
        ):
            with subtests.test(data=data), pytest.raises(ValueError):
                parse_policy(data)
        assert load_policy(self.root) is None

    def test_dependency_policy_replacements_preserve_project_and_source_ownership(self) -> None:
        from dataclasses import replace

        from research_repo_tools.dependency_build_policy import SourceBuildPolicy

        project = DependencyProject("python")
        registry = RegistryRelease("python", "sample-pkg", "1.0")
        selection = dependency_policy.SourceSelection("main", project, registry)
        entries = [selection]
        policy = dependency_policy.DependencyPolicy((project,), entries)  # ty: ignore[invalid-argument-type]  Exercise a caller-owned list.
        entries.clear()
        assert policy.selections == (selection,)
        with pytest.raises(ValueError, match="ecosystem must match"):
            replace(selection, project=DependencyProject("cargo"))
        with pytest.raises(ValueError, match="configured project"):
            replace(policy, projects=(replace(project, directory="other"),))
        with pytest.raises(ValueError, match="competing source"):
            replace(policy, selections=(selection, replace(selection, name="second")))
        with pytest.raises(ValueError, match="array"):
            SourceBuildPolicy("abc", "build")  # ty: ignore[invalid-argument-type]  A string must never select three packages.
        assert replace(policy, selections=()).projects == (project,)
        assert policy.selections == (selection,)

    @pytest.fixture
    def must_not_build(self) -> bytes:
        """Cargo metadata can read the manifest, but rustc must reject this source."""
        return b"Dependency inspection must never compile this file.\n"

    def test_native_standalone_cargo_helpers_bind_enclosing_owner(self, subtests, must_not_build) -> None:
        (self.root / "Cargo.toml").write_bytes(b'[package]\nname="main-crate"\nversion="1.2.3"\nedition="2024"\n')
        (self.root / "Cargo.lock").write_bytes(b'version=4\n[[package]]\nname="main-crate"\nversion="1.2.3"\n')
        helpers = {
            "test-helper": ("tests/fixtures/roundtrip", 'main-crate={path="../../.."}'),
            "benchmark-helper": ("benches/comparison", 'main={package="main-crate",path="../.."}'),
        }
        policy = {"main": {"ecosystem": "cargo"}}
        for name, (directory, dependency) in helpers.items():
            root = self.root / directory
            root.mkdir(parents=True)
            manifest = f'[package]\nname="{name}"\nversion="0.0.0"\nedition="2024"\npublish=false\n[workspace]\n[dependencies]\n{dependency}\n'
            (root / "Cargo.toml").write_bytes(manifest.encode())
            lock = f'version=4\n[[package]]\nname="main-crate"\nversion="1.2.3"\n[[package]]\nname="{name}"\nversion="0.0.0"\ndependencies=["main-crate"]\n'
            (root / "Cargo.lock").write_bytes(lock.encode())
            policy[name] = {"ecosystem": "cargo", "directory": directory, "cargo-owner": "main"}
        for root in (self.root, *(self.root / directory for directory, _ in helpers.values())):
            (root / "src").mkdir()
            (root / "src/lib.rs").write_bytes(must_not_build)

        main, *projects = parse_policy({"schema": 1, "projects": policy}).projects
        root_graph = dependency_graphs.inspect_project(self.root, main)
        assert root_graph.owned == (("main-crate", "1.2.3", self.root),)
        before = snapshot(self.root)
        for project in projects:
            with subtests.test(project=project.directory):
                graph = dependency_graphs.inspect_project(self.root, project)
                assert graph.owned[-1] == root_graph.owned[0]
                assert self.root / "Cargo.toml" in dict(graph.snapshot.files)
                dependency_graphs.check_native_graph(graph)
                assert snapshot(self.root) == before
                with pytest.raises(ValueError, match="external path dependencies"):
                    dependency_graphs.inspect_project(self.root, DependencyProject("cargo", project.directory))
                manifest = graph.root / "Cargo.toml"
                original = manifest.read_bytes()
                for old, new, message in (
                    (b"publish=false", b"publish=true", "standalone unpublished"),
                    (b"main-crate", b"wrong-crate", "directly identify"),
                    (b'path="..', b'path="../..', "external path dependencies"),
                ):
                    manifest.write_bytes(original.replace(old, new))
                    with pytest.raises(ValueError, match=message):
                        dependency_graphs.inspect_project(self.root, project)
                manifest.write_bytes(original)
                lock = graph.root / "Cargo.lock"
                original_lock = lock.read_bytes()
                lock.write_bytes(original_lock.replace(b'version="1.2.3"', b'version="1.2.4"'))
                with pytest.raises(ValueError, match="lock package differs"):
                    dependency_graphs.inspect_project(self.root, project)
                lock.write_bytes(original_lock)
        graph = dependency_graphs.inspect_project(self.root, projects[0])
        owner_manifest = self.root / "Cargo.toml"
        owner_manifest.write_bytes(owner_manifest.read_bytes() + b"\n# changed after verification\n")
        with pytest.raises(ValueError, match="dependency inputs changed"):
            graph.snapshot.verify()

    def test_native_uv_and_cargo_check_locks_without_startup_or_build_hooks(self, subtests, must_not_build) -> None:
        (self.root / "pyproject.toml").write_bytes(b'[project]\nname="consumer"\nversion="0.1.0"\nrequires-python=">=3.15"\n[tool.uv]\npackage=false\n')
        (self.root / "uv.lock").write_bytes(
            b'version=1\nrevision=3\nrequires-python=">=3.15"\n[[package]]\nname="consumer"\nversion="0.1.0"\nsource={virtual="."}\n'
        )
        shutil.copyfile(FIXTURES / "must_not_run.py", self.root / "sitecustomize.py")
        (self.root / "Cargo.toml").write_bytes(b'[package]\nname="consumer"\nversion="0.1.0"\nedition="2024"\n')
        (self.root / "Cargo.lock").write_bytes(b'version=4\n[[package]]\nname="consumer"\nversion="0.1.0"\n')
        (self.root / "src").mkdir()
        (self.root / "src/lib.rs").write_bytes(must_not_build)
        (self.root / "build.rs").write_bytes(must_not_build)
        (self.root / "rust-toolchain.toml").write_bytes(b'[toolchain]\nchannel="must-not-select-checkout-toolchain"\n')
        toolchain = process.run_command("rustup", ["show", "active-toolchain"], cwd=self.root.parent).stdout.strip().split(" (", 1)[0]
        launcher = {
            "UV_RUN_RECURSION_DEPTH": "2",
            "UV_TOOL_BIN_DIR": str(self.root / "tool launchers"),
            "UV_TOOL_DIR": str(self.root / "tool environments"),
            "CARGO_NET_GIT_FETCH_WITH_CLI": "true",
            "RUSTUP_TOOLCHAIN": toolchain,
            "RUSTUP_HOME": os.environ.get("RUSTUP_HOME", str(Path.home() / ".rustup")),
        }
        before = snapshot(self.root)
        for ecosystem in ("python", "cargo"):
            with (
                subtests.test(ecosystem=ecosystem),
                temporary_mapping(os.environ, launcher),
                attribute(process, "run_command", Recorder(process.run_command)) as run,
            ):
                graph = dependency_graphs.inspect_project(self.root, DependencyProject(ecosystem))
                dependency_graphs.check_native_graph(graph)
                assert snapshot(self.root) == before
                if ecosystem == "cargo":
                    assert run.calls[-1].kwargs["env"]["RUSTUP_HOME"] == launcher["RUSTUP_HOME"]
                    assert run.calls[-1].kwargs["env"]["RUSTUP_TOOLCHAIN"] == toolchain
                    assert "--offline" in run.calls[-1].args[1]
                override = (
                    {"UV_INDEX_URL": "https://example.invalid"} if ecosystem == "python" else {"CARGO_REGISTRIES_CRATES_IO_INDEX": "https://example.invalid"}
                )
                with temporary_mapping(os.environ, override), pytest.raises(ValueError, match="environment override"):
                    dependency_graphs.inspect_project(self.root, DependencyProject(ecosystem))

    def test_native_cargo_graph_and_published_archive_detect_cache_tampering(self) -> None:
        self.cargo()
        registry_cache = self.root / "managed Cargo" / "registry"
        index = "index.crates.io-example"
        cached = registry_cache / "src" / index / "sample-crate-1.2.3"
        cached.mkdir(parents=True)
        content = {"Cargo.toml": b'[package]\nname="sample-crate"\nversion="1.2.3"\n', "src/lib.rs": b"// published crate source\r\n"}
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for name, payload in content.items():
                member = tarfile.TarInfo("sample-crate-1.2.3/" + name)
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
                path = cached / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload)
        payload = stream.getvalue()
        digest = hashlib.sha256(payload).hexdigest()
        self.provider.cargo(checksum=digest, crate_size=len(payload))
        url = "https://static.crates.io/crates/sample-crate/sample-crate-1.2.3.crate"
        self.provider.responses[url] = payload
        lock = self.root / "Cargo.lock"
        lock.write_bytes(lock.read_bytes().replace(DIGEST.encode(), digest.encode()))
        graph = dependency_graphs.inspect_project(self.root, DependencyProject("cargo"))
        verified = dependency_graphs.verify_graph(graph, provider=self.provider)
        metadata = {
            "workspace_root": str(self.root),
            "packages": [
                {"id": "consumer", "name": "consumer", "version": "0.1.0", "source": None, "manifest_path": str(self.root / "Cargo.toml")},
                {
                    "id": "upstream",
                    "name": "sample-crate",
                    "version": "1.2.3",
                    "source": dependency_graphs.CRATES_IO,
                    "manifest_path": str(cached / "Cargo.toml"),
                },
            ],
            "resolve": {"nodes": [{"id": "consumer", "dependencies": ["upstream"]}, {"id": "upstream", "dependencies": []}]},
        }
        with (
            attribute(dependency_graphs, "_resolve_cargo", returns(Path(sys.executable))),
            attribute(process, "run_command", Recorder(returns(subprocess.CompletedProcess([], 0, json.dumps(metadata), "")))) as command,
        ):
            self.provider.calls.clear()
            dependency_graphs.check_native_graph(graph, sources=verified, provider=self.provider)
            assert self.provider.calls == [url]
            compressed = registry_cache / "cache" / index / "sample-crate-1.2.3.crate"
            compressed.parent.mkdir(parents=True)
            damaged = bytes((payload[0] ^ 1,)) + payload[1:]
            compressed.write_bytes(damaged)
            self.provider.calls.clear()
            dependency_graphs.check_native_graph(graph, sources=verified, provider=self.provider)
            assert self.provider.calls == [url]
            assert compressed.read_bytes() == damaged
            compressed.write_bytes(payload)
            self.provider.calls.clear()
            with (
                attribute(dependency_sources.HttpSourceProvider, "read", staticmethod(self.provider.read)),
                attribute(self.native, "action", dependency_graphs.check_native_graph),
            ):
                operation = DependencyOperation(self.root, ())
                assert self.provider.calls == [CARGO_API]
                self.provider.cargo(checksum=digest, crate_size=len(payload), yanked=True)
                with pytest.raises(ValueError, match="yanked"):
                    check_dependency_policy(self.root)
                assert self.provider.calls == [CARGO_API, CARGO_API]
            arguments = command.calls[-1].args[1]
            assert "--all-features" in arguments
            assert "--locked" in arguments
            assert "--offline" in arguments
            assert "--filter-platform" not in arguments
            (cached / "src/lib.rs").write_bytes(b"// unpublished change with identical version\n")
            with pytest.raises(ValueError, match="dependency inputs changed"):
                operation.verify()
            before = snapshot(self.root)
            with pytest.raises(ValueError, match="differs from published bytes"):
                dependency_graphs.check_native_graph(graph, sources=verified, provider=self.provider)
            assert snapshot(self.root) == before
            (cached / "src/lib.rs").write_bytes(content["src/lib.rs"])
            (cached / "unpublished.rs").write_bytes(b"// unlisted source\n")
            with pytest.raises(ValueError, match="unpublished files"):
                operation.verify()
            with pytest.raises(ValueError, match="unpublished files"):
                dependency_graphs.check_native_graph(graph, sources=verified, provider=self.provider)
            (cached / "unpublished.rs").unlink()
            (cached / "src/lib.rs").unlink()
            with pytest.raises(ValueError, match="missing Cargo cache input.*lib.rs.*fetch this locked crate"):
                dependency_graphs.check_native_graph(graph, sources=verified, provider=self.provider)

    def test_cargo_archive_accepts_64_mib_expanded_and_rejects_one_more_byte(self, subtests) -> None:
        source = RegistryRelease("cargo", "sample-crate", "1.2.3")
        cache = self.root / "registry cache"
        cache.mkdir()
        member_data = b"\0" * (32 * 1024 * 1024)
        for index in range(2):
            (cache / f"input-{index}").write_bytes(member_data)

        for extra in (False, True):
            with subtests.test(extra=extra):
                output = io.BytesIO()
                with tarfile.open(fileobj=output, mode="w:gz") as archive:
                    for index, data in enumerate((member_data, member_data, b"x") if extra else (member_data, member_data)):
                        member = tarfile.TarInfo(f"sample-crate-1.2.3/input-{index}")
                        member.size = len(data)
                        archive.addfile(member, io.BytesIO(data))
                payload = output.getvalue()
                self.provider.cargo(checksum=hashlib.sha256(payload).hexdigest(), crate_size=len(payload))
                proof = verify_source(source, provider=self.provider, release=True)
                self.provider.responses[proof.artifacts[0].url] = payload
                if extra:
                    with pytest.raises(ValueError, match="sample-crate-1.2.3: Cargo archive exceeds the 67108864-byte expanded limit"):
                        dependency_artifacts.verify_cargo_input(cache, proof, provider=self.provider)
                else:
                    observed = dependency_artifacts.verify_cargo_input(cache, proof, provider=self.provider)
                    assert tuple(path for path, _ in observed.files) == (cache / "input-0", cache / "input-1")

    def test_workspace_ownership_requires_explicit_private_members_and_registry_order(self) -> None:
        self.cargo()
        manifest = self.root / "Cargo.toml"
        manifest.write_bytes(manifest.read_bytes() + b'[workspace]\nmembers=["support"]\n')
        support = self.root / "support"
        support.mkdir()
        (support / "Cargo.toml").write_bytes(b'[package]\nname="support"\nversion="1.0.0"\npublish=false\n')
        with manifest.open("ab") as output:
            output.write(b'[dev-dependencies]\nsupport={path="support",version="1.0.0"}\n')
        graph = dependency_graphs.inspect_project(self.root, DependencyProject("cargo", owned=(".", "support")))
        assert tuple(name for name, _, _ in graph.owned) == ("consumer", "support")
        assert tuple(item.source.package for item in graph.dependencies) == ("sample-crate",)
        before = snapshot(self.root)
        with pytest.raises(ValueError, match="external path"):
            dependency_graphs.inspect_project(self.root, DependencyProject("cargo"))
        assert snapshot(self.root) == before
        (support / "Cargo.toml").write_bytes(b'[package]\nname="support"\nversion="1.0.0"\n')
        with pytest.raises(ValueError, match="upstream-first"):
            dependency_graphs.inspect_project(self.root, DependencyProject("cargo", owned=(".", "support")))

    def test_installed_python_inputs_match_published_wheel_without_importing_package(self, subtests) -> None:
        self.python()
        environment = self.root / ".venv"
        site = environment / ("Lib/site-packages" if os.name == "nt" else "lib/python3.15/site-packages")
        site.mkdir(parents=True)
        (environment / "pyvenv.cfg").write_bytes(b"include-system-site-packages = false\n")
        dist = "sample_pkg-1.2.3.dist-info"
        contents = {
            "sample_pkg/__init__.py": INERT_MODULE,
            f"{dist}/METADATA": b"Metadata-Version: 2.4\nName: sample-pkg\nVersion: 1.2.3\n",
            f"{dist}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        }
        contents[f"{dist}/RECORD"] = "".join(f"{name},,\n" for name in (*contents, f"{dist}/RECORD")).encode()
        resource = environment / "share/sample/info"
        resource.parent.mkdir(parents=True)
        resource.write_bytes(b"installed data\r\n")
        write_site_packages(site, contents)
        payload = zip_bytes({"sample_pkg-1.2.3.data/data/share/sample/info": resource.read_bytes(), **contents}.items())
        digest = hashlib.sha256(payload).hexdigest()
        self.provider.python(digests={"sha256": digest}, size=len(payload))
        lock = self.root / "uv.lock"
        lock.write_bytes(lock.read_bytes().replace(DIGEST.encode(), digest.encode()).replace(b"size=12", f"size={len(payload)}".encode()))
        graph = dependency_graphs.inspect_project(self.root, DependencyProject("python"))

        with (
            attribute(registry, "_json", returns(json.loads(self.provider.responses[PYTHON_API]))),
            attribute(_registry_requests._OPENER, "open", Recorder(raises(http.client.IncompleteRead(payload[:-1], 1)))) as opener,
            attribute(_registry_requests.time, "sleep", returns(None)),
            pytest.raises(registry.TransientRegistryError, match="sample-pkg: .*truncated response body"),
        ):
            dependency_artifacts.verify_python_environment(graph)
        assert len(opener.calls) == 3

        with (
            attribute(registry, "_json", Recorder(returns(json.loads(self.provider.responses[PYTHON_API])))) as metadata,
            attribute(_registry_requests._OPENER, "open", Recorder(lambda *_args, **_kwargs: WheelResponse(PYTHON_URL, payload))) as opener,
        ):
            before = snapshot(self.root)
            dependency_artifacts.verify_python_environment(graph)
            assert snapshot(self.root) == before
            # The local project is outside the published dependency proof. Its
            # RECORD cannot vouch for additions under a dependency's package root.
            with tempfile.TemporaryDirectory(dir=site, suffix=".dist-info") as owned:
                info = Path(owned)
                (info / "METADATA").write_bytes(b"Name: consumer\nVersion: 0.1.0\n")
                (info / "RECORD").write_bytes(f"{info.name}/METADATA,,\nsample_pkg/notes.txt,,\n".encode())
                notes = site / "sample_pkg/notes.txt"
                notes.write_bytes(b"local project notes\n")
                with pytest.raises(ValueError, match="unpublished installed files"):
                    dependency_artifacts.verify_python_environment(graph)
                notes.unlink()
            legacy = (Path(__file__).parent / "fixtures/uv-0.8.0-virtualenv.txt").read_bytes()
            (site / "_virtualenv.py").write_bytes(legacy)
            (site / "_virtualenv.pth").write_bytes(b"import _virtualenv")
            before = snapshot(self.root)
            dependency_artifacts.verify_python_environment(graph)
            assert snapshot(self.root) == before
            for filename, unsafe in (("_virtualenv.py", legacy + b"\n" + INERT_MODULE), ("_virtualenv.pth", b"import arbitrary_hook\n")):
                target = site / filename
                original = target.read_bytes()
                target.write_bytes(unsafe)
                before = snapshot(self.root)
                with subtests.test(filename=filename), pytest.raises(ValueError, match="unrecognized legacy uv startup hooks"):
                    dependency_artifacts.verify_python_environment(graph)
                assert snapshot(self.root) == before
                target.write_bytes(original)
            metadata.calls.clear()
            opener.calls.clear()
            self.provider.calls.clear()
            with (
                attribute(dependency_sources.HttpSourceProvider, "read", staticmethod(self.provider.read)),
                attribute(self.native, "action", dependency_graphs.check_native_graph),
                substitute("research_repo_tools.dependency_provenance._check_lock", returns(None)),
            ):
                operation = DependencyOperation(self.root, ())
                assert self.provider.calls == [PYTHON_API]
                assert not metadata.calls
                assert len(opener.calls) == 1
                assert opener.calls[-1].args[0].full_url == PYTHON_URL
                original_data = resource.read_bytes()
                resource.unlink()
                with pytest.raises(ValueError, match="differs from the authenticated wheel"):
                    operation.check_inputs()
                resource.write_bytes(original_data)
                operation.check_inputs()
                assert len(opener.calls) == 1
                response = json.loads(self.provider.responses[PYTHON_API])
                response["urls"][0]["yanked"] = True
                self.provider.put(PYTHON_API, response)
                with pytest.raises(ValueError, match="yanked"):
                    check_dependency_policy(self.root)
                assert self.provider.calls == [PYTHON_API, PYTHON_API]
                assert len(opener.calls) == 1
            hook = site / "injected.pth"
            hook.write_bytes(b"import unpublished_hook\n")
            with pytest.raises(ValueError, match="startup hooks"):
                dependency_artifacts.verify_python_environment(graph)
            with pytest.raises(ValueError, match="startup hooks"):
                operation.verify()
            hook.unlink()
            installed = site / "sample_pkg/__init__.py"
            installed.write_bytes(b"# same version, unpublished bytes\n")
            with pytest.raises(ValueError, match="installed dependency changed"):
                operation.verify()
            with pytest.raises(ValueError, match="differ from the published wheel"):
                dependency_artifacts.verify_python_environment(graph)
            installed.write_bytes(contents["sample_pkg/__init__.py"])
            (site / dist / "direct_url.json").write_bytes(b'{"url":"https://github.com/example/upstream"}')
            with pytest.raises(ValueError, match="development provenance"):
                dependency_artifacts.verify_python_environment(graph)

    def test_transitive_cargo_commit_patch_has_an_explicit_registry_transition(self) -> None:
        self.cargo()
        manifest = self.root / "Cargo.toml"
        manifest.write_bytes(b'[package]\nname="consumer"\nversion="0.1.0"\n')
        self.policy("cargo", git=True)
        with attribute(dependency_workflows, "_resolve_candidate", lambda root, verified, **_kwargs: self.cargo_lock(root=root, git=True)):
            plan = plan_source(self.root, "upstream", provider=self.provider)
        apply_source(plan, provider=self.provider)
        patch_data = tomllib.loads(manifest.read_text(encoding="utf-8"))["patch"]["crates-io"]["sample-crate"]
        assert patch_data == {"git": "https://github.com/example/upstream.git", "rev": COMMIT, "version": "=1.2.3"}
        self.policy("cargo")
        with attribute(dependency_workflows, "_resolve_candidate", lambda root, verified, **_kwargs: self.cargo_lock(root=root)):
            plan = plan_source(self.root, "upstream", provider=self.provider)
        apply_source(plan, provider=self.provider)
        assert tomllib.loads(manifest.read_text(encoding="utf-8"))["patch"]["crates-io"] == {}
        check_dependency_policy(self.root, provider=self.provider)

    @pytest.mark.parametrize("fetch_config", ["", "[net]\ngit-fetch-with-cli=true\n"], ids=["default", "explicit-cli"])
    def test_native_cargo_resolves_registry_to_git_and_git_to_registry(self, resources, subtests, git_mutations_allowed, must_not_build, fetch_config) -> None:
        upstream = self.root / "upstream"
        vendor = self.root / "vendor/sample-crate"
        consumer = self.root / "consumer"
        cargo_home = self.root / "cargo home"
        payloads = {"Cargo.toml": b'[package]\nname="sample-crate"\nversion="1.2.3"\nedition="2021"\n', "src/lib.rs": must_not_build}
        for directory in (upstream, vendor):
            for name, content in payloads.items():
                target = directory / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
        (vendor / ".cargo-checksum.json").write_bytes(
            json.dumps({"package": DIGEST, "files": {name: hashlib.sha256(value).hexdigest() for name, value in payloads.items()}}).encode()
        )
        consumer.mkdir()
        (consumer / "src").mkdir()
        (consumer / "src/lib.rs").write_bytes(must_not_build)
        manifest = consumer / "Cargo.toml"
        manifest.write_bytes(b'[package]\nname="consumer"\nversion="0.1.0"\nedition="2021"\n[dependencies]\nsample-crate="=1.2.3"\n')
        cargo_home.mkdir()
        # Hermetic registry transport for the native resolver; release-policy
        # tests separately reject this source replacement in real consumers.
        (cargo_home / "config.toml").write_bytes(
            (fetch_config + '[source.crates-io]\nreplace-with="fixture"\n[source.fixture]\ndirectory=' + string_literal(str(vendor.parent)) + "\n").encode()
        )
        git_config = self.root / "gitconfig"
        git_config.write_bytes((f'[url "{upstream.as_uri()}"]\n\tinsteadOf = https://github.com/example/upstream.git\n').encode())
        environment = {
            "CARGO_HOME": str(cargo_home),
            "RUSTUP_TOOLCHAIN": process.run_command("rustup", ["show", "active-toolchain"], cwd=self.root.parent).stdout.strip().split(" (", 1)[0],
            "GIT_CONFIG_GLOBAL": str(git_config),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "file",
        }
        with temporary_mapping(os.environ, environment):
            fixture_git(upstream, "init", "--quiet")
            commit_fixture_tree(upstream, "fixture")
            commit = fixture_git_text(upstream, "rev-parse", "HEAD")
            process.run_command("cargo", ["generate-lockfile", "--manifest-path", str(manifest), "--offline"], cwd=self.root.parent)
            self.provider.git("cargo", commit=commit)
            # A URL rewrite alone doesn't distinguish the Git CLI from libgit2.
            trace = self.root / "git-fetch.jsonl"
            os.environ["GIT_TRACE2_EVENT"] = trace.as_posix()
            selections = (GitCommit("cargo", "sample-crate", "example/upstream", commit), RegistryRelease("cargo", "sample-crate", "1.2.3"))
            for source in selections:
                with subtests.test(source=source):
                    proof = verify_source(source, provider=self.provider)
                    manifest.write_text(dependency_workflows._cargo_selection(manifest.read_text(encoding="utf-8"), proof), encoding="utf-8", newline="\n")
                    try:
                        dependency_workflows._resolve_candidate(consumer, proof, checkout=consumer, candidate_checkout=consumer)
                    except subprocess.CalledProcessError as error:
                        pytest.fail(f"native Cargo transition failed: {error.stderr!r}")
                    packages = tomllib.loads((consumer / "Cargo.lock").read_text(encoding="utf-8"))["package"]
                    locked = next(item for item in packages if item["name"] == "sample-crate")
                    assert locked["version"] == "1.2.3"
                    if isinstance(source, GitCommit):
                        assert locked["source"] == f"git+{source.url}?rev={commit}#{commit}"
                        events = (json.loads(line) for line in trace.read_bytes().splitlines())
                        assert any(event["event"] == "cmd_name" and event["name"] == "fetch" for event in events)
                    else:
                        assert locked["source"] == dependency_graphs.CRATES_IO
                        assert locked["checksum"] == DIGEST
