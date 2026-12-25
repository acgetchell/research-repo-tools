"""Native source builds and authenticated receipt regressions, also run installed."""

import base64
import hashlib
import http.client
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, replace
from email.message import Message
from functools import partial
from importlib.metadata import PathDistribution
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
import tomli_w

from research_repo_tools import (
    _dependency_limits,
    _dependency_probe,
    _registry_requests,
    _wheel_archive,
    dependency_build_receipts,
    dependency_builds,
    dependency_graphs,
    dependency_interpreter,
    dependency_provenance,
    dependency_sources,
)
from research_repo_tools._dependency_limits import NATIVE_INSTALLATION, NATIVE_WHEEL, InstalledLimits
from research_repo_tools._dependency_probe import DistributionSnapshot, distribution_inventory, inspect_distribution, inspect_installation
from research_repo_tools.dependency_artifacts import verify_python_environment
from research_repo_tools.dependency_build_policy import ExternalBuildInput, native_platform, parse_build_policy
from research_repo_tools.dependency_build_receipts import verify_build_receipt
from research_repo_tools.dependency_builds import prepare_dependency_builds
from research_repo_tools.dependency_policy import DependencyProject, load_policy, parse_policy
from research_repo_tools.dependency_provenance import verify_wheel_payload
from research_repo_tools.process import run_safe_command
from tests.doubles import Recorder, attribute, raises, returns, scripted, temporary_mapping
from tests.fixture_environment import uv_environment
from tests.fixtures import FIXTURES, VENV_PYTHON, directory_alias, http_response
from tests.fixtures.archives import INERT_MODULE, fixture_wheel, write_site_packages, zip_bytes

SOURCE_URL = "https://files.pythonhosted.org/packages/fixture/sample_pkg-1.2.3.tar.gz"
API_URL = "https://pypi.org/pypi/sample-pkg/1.2.3/json"
PAYLOAD = b"native\r\nbytes\xff\x00\n"


def wheel_bytes(tag: str = "py3-none-any") -> bytes:
    entries = [
        ("sample_pkg-1.2.3.dist-info/METADATA", b"Metadata-Version: 2.4\nName: sample-pkg\nVersion: 1.2.3\n"),
        ("sample_pkg-1.2.3.dist-info/WHEEL", f"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: {tag}\n".encode()),
        ("sample_pkg-1.2.3.dist-info/RECORD", b""),
        ("sample_pkg-1.2.3.data/purelib/sample_pkg.py", b"VALUE = 42\n"),
        ("_vendor/other-1.0.dist-info/METADATA", b"Name: other\nVersion: 1.0\n"),
        ("_vendor/other-1.0.dist-info/RECORD", b"vendored record is payload\n"),
        ("_vendor/assets.data/model.data", PAYLOAD),
        ("sample_pkg-1.2.3.data/scripts/native-tool.exe", PAYLOAD),
        ("sample_pkg-1.2.3.data/data/share/sample/kernel.json", b'{"argv":["python"]}\n'),
    ]
    return zip_bytes(entries)


class Provider:
    def __init__(self, source: bytes) -> None:
        self.source = source
        self.metadata: dict[str, object] = {}

    def read(self, url: str) -> bytes:
        if url in self.metadata:
            return json.dumps(self.metadata[url]).encode("utf-8")
        if url == SOURCE_URL:
            return self.source
        if url != API_URL:
            raise AssertionError(f"unexpected network lookup: {url}")
        return json.dumps(
            {
                "info": {"name": "sample-pkg", "version": "1.2.3"},
                "urls": [
                    {
                        "filename": "sample_pkg-1.2.3.tar.gz",
                        "url": SOURCE_URL,
                        "size": len(self.source),
                        "digests": {"sha256": hashlib.sha256(self.source).hexdigest()},
                        "yanked": False,
                        "packagetype": "sdist",
                    }
                ],
            }
        ).encode()


class TestSourceBuilds:
    @pytest.fixture(autouse=True)
    def prepare_source_builds(self, resources) -> None:
        temporary = resources.enter_context(tempfile.TemporaryDirectory(prefix="source builds caf\u00e9 "))
        self.root = Path(temporary) / "checkout"
        self.root.mkdir()
        self.store = Path(temporary) / "private store"
        env = uv_environment(Path(temporary) / "uv-cache")
        env["RESEARCH_REPO_TOOLS_BUILD_STORE"] = str(self.store)
        resources.enter_context(temporary_mapping(os.environ, env, clear=True))
        (self.root / "pyproject.toml").write_bytes(
            b'[project]\nname="consumer"\nversion="0.1.0"\nrequires-python=">=3.15"\ndependencies=["sample-pkg==1.2.3"]\n'
            b"[tool.uv]\npackage=false\n[dependency-groups]\nbuild=[]\n"
        )
        (self.root / "dependency-sources.toml").write_bytes(
            b'schema=1\n[projects.python]\necosystem="python"\n[source-builds]\npackages=["sample-pkg"]\ngroup="build"\n'
        )
        self.configure_source(wheel_bytes())

    def configure_source(self, wheel: bytes) -> None:
        self.wheel = wheel
        backend = (FIXTURES / "dependency_build_backend.py").read_bytes()
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for name, data in {
                "pyproject.toml": b'[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]\n',
                "backend.py": backend,
                "sample_pkg-1.2.3-py3-none-any.whl": wheel,
            }.items():
                member = tarfile.TarInfo("sample_pkg-1.2.3/" + name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        source = stream.getvalue()
        self.source: dict[str, object] = {"url": SOURCE_URL, "size": len(source), "hash": "sha256:" + hashlib.sha256(source).hexdigest()}
        (self.root / "uv.lock").write_bytes(
            (
                'version=1\nrevision=3\nrequires-python=">=3.15"\n[[package]]\nname="consumer"\nversion="0.1.0"\nsource={virtual="."}\n'
                '[[package]]\nname="sample-pkg"\nversion="1.2.3"\nsource={registry="https://pypi.org/simple"}\n'
                f'sdist={{url="{SOURCE_URL}",size={len(source)},hash="{self.source["hash"]}"}}\n'
            ).encode()
        )
        self.provider = Provider(source)
        policy = load_policy(self.root)
        assert policy is not None
        self.graph = dependency_graphs.inspect_project(self.root, policy.projects[0])

    def build(self) -> tuple[Path, ...]:
        run_safe_command("uv", ["venv", "--no-config", "--no-python-downloads", "--python", sys.executable, str(self.root / ".venv")])

        def isolated(root, temporary, policy, uv):
            # Replace only registry build-tool acquisition: this fixture's backend
            # has no dependencies. uv still builds and installs the actual sdist.
            build_env = temporary / "environment"
            run_safe_command(str(uv), ["venv", "--no-config", "--no-python-downloads", "--python", sys.executable, str(build_env)])
            python = build_env / VENV_PYTHON
            return python, dict(os.environ), {"installed": {}, "fixture": "stdlib-only PEP 517 backend"}

        with attribute(dependency_builds, "_build_environment", isolated):
            return prepare_dependency_builds(self.root, provider=self.provider)

    @pytest.fixture
    def external_asset(self):
        archive = zip_bytes([("tool.exe", PAYLOAD)])
        item = ExternalBuildInput(
            "sample-pkg",
            native_platform(),
            "https://github.com/example/tool/releases/download/v1/tool.zip",
            hashlib.sha256(archive).hexdigest(),
            "tool.exe",
            "sample_pkg-1.2.3.data/scripts/native-tool.exe",
        )
        policy = self.root / "dependency-sources.toml"
        entry = {
            "package": item.package,
            "platform": item.platform,
            "url": item.url,
            "sha256": item.sha256,
            "member": item.member,
            "wheel-member": item.wheel_member,
        }
        policy.write_bytes(policy.read_bytes() + tomli_w.dumps({"source-builds": {"external": [entry]}}).encode())
        return item, archive

    def test_external_asset_timeout_retries_original_download_then_builds(self, external_asset, capsys):
        item, archive = external_asset
        signed = "https://release-assets.githubusercontent.com/a?sig=sensitive"
        unavailable = urllib.error.HTTPError(signed, 503, "sensitive", Message(), io.BytesIO())
        success = http_response(signed, b"HTTP/1.1 200 OK\r\n\r\n" + archive)
        attempts = Recorder(scripted([urllib.error.URLError(TimeoutError("timed out")), unavailable, success]))
        with attribute(urllib.request.OpenerDirector, "open", attempts), attribute(time, "sleep", Recorder()) as sleep:
            self.build()
        assert [call.args[0] for call in attempts.calls] == [item.url] * 3
        assert [call.args[0] for call in sleep.calls] == [1, 2]
        assert unavailable.closed and success.closed
        diagnostic = capsys.readouterr().err
        assert "sample-pkg" in diagnostic and "attempt 2/3" in diagnostic and "attempt 3/3" in diagnostic
        assert "sensitive" not in diagnostic
        assert verify_build_receipt(self.root, "sample-pkg", "1.2.3", self.source).payload == self.wheel

    def test_external_asset_exhaustion_stops_before_build_and_receipt(self, external_asset, capsys):
        attempts = Recorder(scripted([urllib.error.URLError(TimeoutError("timed out")) for _ in range(3)]))
        with (
            attribute(urllib.request.OpenerDirector, "open", attempts),
            attribute(time, "sleep", Recorder()) as sleep,
            pytest.raises(ValueError, match="sample-pkg.*exhausted") as failure,
        ):
            self.build()
        assert len(attempts.calls) == 3 and len(sleep.calls) == 2
        assert "timeout" in str(failure.value)
        assert "Building verified source" not in capsys.readouterr().err
        assert not self.store.exists()

    def test_external_asset_budget_prevents_a_late_retry(self, external_asset, monkeypatch):
        item, _ = external_asset
        monkeypatch.setenv("RRT_REGISTRY_TIMEOUT_SECONDS", "1")
        timeout = Recorder(raises(urllib.error.URLError(TimeoutError("timed out"))))
        with (
            attribute(urllib.request.OpenerDirector, "open", timeout),
            attribute(time, "sleep", raises(AssertionError("backoff would exceed the budget"))),
            pytest.raises(ValueError, match="1-second retry budget"),
        ):
            dependency_builds._external(item)
        assert len(timeout.calls) == 1
        assert 0 < timeout.calls[0].kwargs["timeout"] <= 1

    def test_external_asset_rejects_untrusted_redirect_before_following(self, external_asset):
        item, _ = external_asset
        response = http_response(item.url, b"HTTP/1.1 302 Found\r\nLocation: https://other.example/asset?sig=sensitive\r\n\r\n")
        with (
            attribute(_registry_requests.RegistryHTTPSHandler, "do_open", scripted([response])),
            pytest.raises(ValueError, match="outside GitHub release storage") as failure,
        ):
            dependency_builds._external(item)
        assert "sensitive" not in str(failure.value)
        assert response.closed

    def test_external_asset_discards_truncated_body_before_retry(self, external_asset):
        item, archive = external_asset
        partial = http_response(item.url, b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\npartial")
        full = http_response(item.url, b"HTTP/1.1 200 OK\r\n\r\n" + archive)
        with attribute(urllib.request.OpenerDirector, "open", scripted([partial, full])), attribute(time, "sleep", Recorder()) as sleep:
            assert dependency_builds._external(item)[1] == PAYLOAD
        assert partial.closed and full.closed and len(sleep.calls) == 1

    def test_external_asset_redacts_malformed_response(self, external_asset):
        item, _ = external_asset
        malformed = http.client.BadStatusLine("https://example.org/download?sig=sensitive")
        with (
            attribute(urllib.request.OpenerDirector, "open", scripted([malformed])),
            pytest.raises(ValueError, match="sample-pkg.*invalid HTTP response") as failure,
        ):
            dependency_builds._external(item)
        assert "sensitive" not in str(failure.value)
        assert failure.value.__suppress_context__

    def test_external_asset_rejects_bad_hash_and_permanent_http_errors_without_retry(self, external_asset, subtests):
        item, archive = external_asset
        for response, message in (
            (http_response(item.url, b"HTTP/1.1 206 Partial Content\r\n\r\n" + archive), "unexpected HTTP 206"),
            (http_response(item.url, b"HTTP/1.1 200 OK\r\n\r\nwrong"), "SHA-256"),
            (urllib.error.HTTPError(item.url, 404, "missing", Message(), io.BytesIO()), "HTTP 404"),
        ):
            with (
                subtests.test(message=message),
                attribute(urllib.request.OpenerDirector, "open", scripted([response])),
                attribute(time, "sleep", raises(AssertionError("permanent failure must not retry"))),
                pytest.raises(ValueError, match=message),
            ):
                dependency_builds._external(item)
            assert response.closed

    def test_source_build_with_a_verified_runtime_index_installs_only_locked_build_wheels(self) -> None:
        index = "https://index.example/simple"
        host = "files.example"
        manifest = self.root / "pyproject.toml"
        manifest.write_bytes(
            manifest.read_bytes().replace(b'"sample-pkg==1.2.3"', b'"sample-pkg==1.2.3","accelerator==1.0"').replace(b"build=[]", b'build=["build-tool==1.0"]')
            + f'[tool.uv.sources]\naccelerator={{index="runtime"}}\n[[tool.uv.index]]\nname="runtime"\nurl="{index}"\nexplicit=true\n'.encode()
        )
        policy = self.root / "dependency-sources.toml"
        policy.write_bytes(
            policy.read_bytes()
            + (f'[[projects.python.index-sources]]\npackage="accelerator"\nversion="1.0"\nindex="runtime"\nurl="{index}"\nartifact-hosts=["{host}"]\n').encode()
        )

        tool_filename = "build_tool-1.0-py3-none-any.whl"
        tool = fixture_wheel("build-tool", "1.0", "py3-none-any")
        tool_hash = hashlib.sha256(tool).hexdigest()
        tool_url = "https://files.pythonhosted.org/packages/fixture/" + tool_filename
        runtime_filename = "accelerator-1.0-py3-none-any.whl"
        runtime_url = f"https://{host}/{runtime_filename}"
        runtime_hash = hashlib.sha256(b"runtime wheel outside the build group").hexdigest()
        lock = self.root / "uv.lock"
        locked = tomllib.loads(lock.read_text(encoding="utf-8"))
        locked["revision"] = 5
        project = locked["package"][0]
        project.update(
            dependencies=[{"name": "accelerator"}, {"name": "sample-pkg"}],
            metadata={
                "requires-dist": [{"name": "accelerator", "specifier": "==1.0", "index": index}, {"name": "sample-pkg", "specifier": "==1.2.3"}],
                "requires-dev": {"build": [{"name": "build-tool", "specifier": "==1.0"}]},
            },
        )
        project["dev-dependencies"] = {"build": [{"name": "build-tool"}]}
        for name, registry, url, digest in (("accelerator", index, runtime_url, runtime_hash), ("build-tool", "https://pypi.org/simple", tool_url, tool_hash)):
            locked["package"].append({"name": name, "version": "1.0", "source": {"registry": registry}, "wheels": [{"url": url, "hash": f"sha256:{digest}"}]})
        original_lock = tomli_w.dumps(locked).encode("utf-8")
        lock.write_bytes(original_lock)
        self.provider.metadata = {
            f"{index}/accelerator/": {
                "meta": {"api-version": "1.0"},
                "name": "accelerator",
                "files": [{"filename": runtime_filename, "url": runtime_url, "hashes": {"sha256": runtime_hash}, "yanked": False}],
            },
            "https://pypi.org/pypi/build-tool/1.0/json": {
                "info": {"name": "build-tool", "version": "1.0"},
                "urls": [
                    {
                        "filename": tool_filename,
                        "url": tool_url,
                        "size": len(tool),
                        "digests": {"sha256": tool_hash},
                        "yanked": False,
                        "packagetype": "bdist_wheel",
                    }
                ],
            },
        }
        wheelhouse = self.root.parent / "fixture wheels"
        wheelhouse.mkdir()
        artifact = wheelhouse / tool_filename
        run_safe_command("uv", ["venv", "--no-config", "--no-python-downloads", "--python", sys.executable, str(self.root / ".venv")])

        def local_registry(command, args, **kwargs):
            if args[:2] == ["pip", "install"] and "--index-url" in args:
                index_option = args.index("--index-url")
                assert args[index_option + 1] == "https://pypi.org/simple"
                # Substitute only registry transport. uv handles export, wheel selection and hash validation.
                args = [*args[:index_option], "--no-index", "--find-links", str(wheelhouse), *args[index_option + 2 :]]
            return run_safe_command(command, args, **kwargs)

        with attribute(dependency_builds, "run_safe_command", local_registry):
            original_manifest = manifest.read_bytes()
            manifest.write_bytes(original_manifest.replace(b"[tool.uv.sources]\n", b'[tool.uv.sources]\nbuild-tool={path="../unapproved"}\n'))
            with pytest.raises(ValueError, match="release source overrides"):
                prepare_dependency_builds(self.root, provider=self.provider)
            assert not self.store.exists()
            manifest.write_bytes(original_manifest)
            artifact.write_bytes(fixture_wheel("build-tool", "1.0", "py3-none-any", module=b"DIFFERENT = True\n"))
            with pytest.raises(subprocess.CalledProcessError) as failure:
                prepare_dependency_builds(self.root, provider=self.provider)
            assert "hash" in failure.value.stderr.lower()
            assert tool_hash in failure.value.stderr
            assert not self.store.exists()
            artifact.write_bytes(tool)
            wheels = prepare_dependency_builds(self.root, provider=self.provider)
        assert [wheel.read_bytes() for wheel in wheels] == [self.wheel]
        assert verify_build_receipt(self.root, "sample-pkg", "1.2.3", self.source).payload == self.wheel
        receipt = json.loads(next(self.store.glob("*.json")).read_bytes())["payload"]
        assert set(receipt["tools"]["installed"]) == {"build-tool"}
        assert lock.read_bytes() == original_lock

    def test_two_python_projects_use_independent_locks_environments_and_receipts(self, resources, subtests) -> None:
        from research_repo_tools.cli import main

        ui = self.root / "tooling/ui"
        ui.mkdir(parents=True)
        policy = self.root / "dependency-sources.toml"
        policy.write_bytes(policy.read_bytes().replace(b"[projects.python]", b'[projects.ui]\necosystem="python"\ndirectory="tooling/ui"\n[projects.python]'))
        root_lock = self.root / "uv.lock"
        root_lock.write_bytes(
            root_lock.read_bytes().replace(
                b'[[package]]\nname="sample-pkg"',
                (
                    b'dependencies=[{name="sample-pkg"}]\n[package.metadata]\nrequires-dist=[{name="sample-pkg",specifier="==1.2.3"}]\n'
                    b'[package.metadata.requires-dev]\nbuild=[]\n[[package]]\nname="sample-pkg"'
                ),
            )
        )
        (wheel,) = self.build()
        interpreter, support = sys.executable, ">=3.15"
        if store := os.environ.get("RRT_TEST_NESTED_PYTHON_STORE", ""):
            resources.enter_context(temporary_mapping(os.environ, {"UV_PYTHON_INSTALL_DIR": store}))
            interpreter, support = "3.15", ">=3.15,<3.16"
        manifest = ui / "pyproject.toml"
        manifest.write_bytes(f'[project]\nname="ui"\nversion="1"\nrequires-python="{support}"\n[tool.uv]\npackage=false\n'.encode())
        run_safe_command("uv", ["sync", "--offline", "--no-config", "--no-python-downloads", "--python", interpreter], cwd=ui)
        command = ["--root", str(self.root), "release", "dependencies"]
        resources.enter_context(attribute(dependency_sources.HttpSourceProvider, "read", staticmethod(self.provider.read)))
        with redirect_stdout(io.StringIO()), redirect_stderr(errors := io.StringIO()):
            assert main(command) == 0, errors.getvalue()

        config = ui / ".venv/pyvenv.cfg"
        original = config.read_bytes()
        fields = [line for line in original.splitlines() if line.partition(b"=")[0].strip() != b"version_info"]
        for claim, diagnostic in (
            (b"3", "expected the Python major and minor"),
            (b"3.15.0.final.1", "invalid final Python version"),
            (b"unknown", "invalid Python version"),
        ):
            with subtests.test(claim=claim), redirect_stdout(io.StringIO()), redirect_stderr(errors := io.StringIO()):
                config.write_bytes(b"\n".join([*fields, b"version_info = " + claim, b""]))
                assert main(command) != 0
                assert diagnostic in errors.getvalue()
        if store not in (None, ""):
            # Exercise independent managed-base selection even when both projects
            # use the same Python. A copied venv cannot claim another home.
            other_home = self.root / "other interpreter"
            other_home.mkdir()
            other_fields = [line for line in original.splitlines() if line.partition(b"=")[0].strip() != b"home"]
            config.write_bytes(b"\n".join([*other_fields, f"home = {other_home}".encode(), b""]))
            with (
                attribute(dependency_interpreter, "platform", SimpleNamespace(python_version=lambda: "3.16.0")),
                redirect_stdout(io.StringIO()),
                redirect_stderr(errors := io.StringIO()),
            ):
                assert main(command) != 0
                assert "nested environment and managed base Python differ" in errors.getvalue()
        config.write_bytes(original)
        check_lock = dependency_provenance._check_lock

        def change_configuration(root, **kwargs):
            check_lock(root, **kwargs)
            if root.samefile(ui):
                config.write_bytes(original + b"\n")

        try:
            with (
                attribute(dependency_provenance, "_check_lock", change_configuration),
                redirect_stdout(io.StringIO()),
                redirect_stderr(errors := io.StringIO()),
            ):
                assert main(command) != 0
            assert "dependency inputs changed" in errors.getvalue()
        finally:
            config.write_bytes(original)
        python = ui / ".venv" / VENV_PYTHON
        probe = run_safe_command(str(python), ["-I", "-S", str(FIXTURES / "consumer_environment.py"), "interpreter"])
        version = ".".join(map(str, json.loads(probe.stdout)["version"]))
        config.write_bytes(b"\n".join([*fields, f"version_info = {version}".encode(), b""]))
        try:
            with redirect_stdout(io.StringIO()), redirect_stderr(errors := io.StringIO()):
                assert main(command) == 0, errors.getvalue()
        finally:
            config.write_bytes(original)

        # Put the same source-only package in the second lock and environment.
        # Even an identical nested policy cannot authorize the root's receipt.
        (ui / "dependency-sources.toml").write_bytes(policy.read_bytes())
        manifest.write_bytes((self.root / "pyproject.toml").read_bytes().replace(b">=3.15", support.encode()))
        (ui / "uv.lock").write_bytes(root_lock.read_bytes().replace(b">=3.15", support.encode()))
        run_safe_command("uv", ["pip", "install", "--python", str(python), "--no-index", "--find-links", str(wheel.parent), "sample-pkg==1.2.3"], cwd=ui)
        with redirect_stdout(io.StringIO()), redirect_stderr(errors := io.StringIO()):
            assert main(command) != 0
        assert "python:tooling/ui: sample-pkg:" in errors.getvalue()
        assert "configured sdist build receipt" in errors.getvalue()

    def test_signing_store_rejects_checkout_aliases_in_both_directions(self, subtests) -> None:
        root = self.root.resolve()
        alias = root.with_name(root.name.upper())
        before = {path.name: path.read_bytes() for path in root.iterdir()}
        with (
            directory_alias(root, alias),
            attribute(dependency_build_receipts, "_key", raises(AssertionError("signing store must not be opened"))),
        ):
            for checkout, store in ((root, alias / "private store"), (root / "nested checkout", alias)):
                with subtests.test(checkout=checkout, store=store), pytest.raises(ValueError, match="separate from the checkout"):
                    verify_build_receipt(checkout, "sample-pkg", "1.2.3", self.source, directory=store)
        assert not (alias / "private store").exists()
        assert {path.name: path.read_bytes() for path in root.iterdir()} == before

    def test_real_sdist_build_install_and_tampering_fail_closed(self) -> None:
        wheels = self.build()
        assert [path.name for path in wheels] == ["sample_pkg-1.2.3-py3-none-any.whl"]
        receipt = verify_build_receipt(self.root, "sample-pkg", "1.2.3", self.source)
        assert receipt.payload == self.wheel
        scripts = self.root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
        assert (scripts / "native-tool.exe").read_bytes() == PAYLOAD
        assert (scripts.parent / "share/sample/kernel.json").read_bytes() == b'{"argv":["python"]}\n'
        verify_python_environment(self.graph)
        site = self.root / ".venv/Lib/site-packages" if os.name == "nt" else next((self.root / ".venv/lib").glob("python*/site-packages"))
        # Model installer bookkeeping taking the live tree over the exact wheel ceiling.
        (site / "sample_pkg-1.2.3.dist-info/uv_cache.json").write_bytes(b" " * len(receipt.payload) + b"{}")
        with (
            attribute(dependency_build_receipts, "MAX_WHEEL_BYTES", len(receipt.payload)),
            attribute(dependency_build_receipts, "verify_build_receipt", returns(receipt)),
        ):
            verify_python_environment(self.graph)
        (scripts / "native-tool.exe").write_bytes(PAYLOAD.replace(b"\r\n", b"\n"))
        with pytest.raises(ValueError, match="installed script differs"):
            verify_python_environment(self.graph)
        (scripts / "native-tool.exe").write_bytes(PAYLOAD)
        data = scripts.parent / "share/sample/kernel.json"
        data.write_bytes(b'{"argv":["untrusted"]}\n')
        with pytest.raises(ValueError, match="differs"):
            verify_python_environment(self.graph)
        data.write_bytes(b'{"argv":["python"]}\n')
        resource = site / "_vendor/assets.data/model.data"
        assert resource.read_bytes() == PAYLOAD
        resource.write_bytes(PAYLOAD[::-1])
        with pytest.raises(ValueError, match="bytes differ"):
            verify_python_environment(self.graph)
        resource.write_bytes(PAYLOAD)
        vendored = site / "_vendor/other-1.0.dist-info/RECORD"
        vendored.write_bytes(b"changed vendored payload\n")
        with pytest.raises(ValueError, match="bytes differ"):
            verify_python_environment(self.graph)
        vendored.write_bytes(b"vendored record is payload\n")
        wheels[0].write_bytes(b"untrusted wheel")
        with pytest.raises(ValueError, match="differs from authenticated receipt"):
            verify_build_receipt(self.root, "sample-pkg", "1.2.3", self.source)

    def test_failed_signing_key_creation_can_be_retried(self) -> None:
        with attribute(os, "fsync", raises(OSError("signing store unavailable"))), pytest.raises(OSError, match="signing store unavailable"):
            dependency_build_receipts._key(self.store, create=True)
        assert list(self.store.iterdir()) == []
        key = dependency_build_receipts._key(self.store, create=True)
        assert len(key) == 32
        assert dependency_build_receipts._key(self.store) == key

    def test_first_signers_share_one_complete_key(self) -> None:
        generate = dependency_build_receipts.secrets.token_bytes
        winner = []

        def competing_signer(size):
            if size == 32:
                with attribute(dependency_build_receipts.secrets, "token_bytes", generate):
                    winner.append(dependency_build_receipts._key(self.store, create=True))
            return generate(size)

        with attribute(dependency_build_receipts.secrets, "token_bytes", competing_signer):
            key = dependency_build_receipts._key(self.store, create=True)
        assert winner == [key]
        assert dependency_build_receipts._key(self.store) == key

    def test_receipt_authentication_and_live_inputs_are_required(self, subtests) -> None:
        self.build()
        path = next(self.store.glob("*.json"))
        original = path.read_bytes()
        receipt = json.loads(original)
        receipt["payload"]["tools"] = {"forged": True}
        path.write_text(json.dumps(receipt), encoding="utf-8", newline="\n")
        with pytest.raises(ValueError, match="authentication failed"):
            verify_python_environment(self.graph)
        path.write_bytes(original)
        for filename in ("pyproject.toml", "uv.lock", "dependency-sources.toml"):
            with subtests.test(input=filename):
                target = self.root / filename
                saved = target.read_bytes()
                target.write_bytes(saved + b"\n# changed\n")
                with pytest.raises(ValueError, match="stale"):
                    verify_build_receipt(self.root, "sample-pkg", "1.2.3", self.source)
                target.write_bytes(saved)
        path.unlink()
        with pytest.raises(ValueError, match="missing"):
            verify_python_environment(self.graph)

    def test_failed_receipt_preserves_another_checkouts_shared_wheel_and_log(self) -> None:
        other = self.root.parent / "other checkout"
        shutil.copytree(self.root, other)
        wheel = self.root / "sample_pkg-1.2.3-py3-none-any.whl"
        wheel.write_bytes(self.wheel)
        log = b"successful build"
        record: dict[str, object] = {
            "source": self.source,
            "tools": {"builder": "fixture"},
            "external": [],
            "build_log_sha256": hashlib.sha256(log).hexdigest(),
        }
        first = self.store.resolve() / (dependency_build_receipts._entry(self.root, "sample-pkg") + ".json")

        def publish(root):
            return dependency_build_receipts._publish_build_receipt(root, "sample-pkg", "1.2.3", record, wheel, build_log=log, directory=self.store)

        rename = Path.replace

        def interleave_receipts(source, destination):
            if destination == first:
                publish(other)
                raise OSError("first receipt unavailable")
            return rename(source, destination)

        with attribute(Path, "replace", interleave_receipts), pytest.raises(OSError, match="first receipt unavailable"):
            publish(self.root)
        assert not first.exists()
        assert verify_build_receipt(other, "sample-pkg", "1.2.3", self.source, directory=self.store).payload == self.wheel
        assert publish(self.root).payload == self.wheel

    def test_foreign_build_cannot_replace_an_existing_receipt(self, subtests) -> None:
        from research_repo_tools.dependency_build_receipts import _publish_build_receipt

        (wheel,) = self.build()
        path = next(self.store.glob("*.json"))
        original = path.read_bytes()
        payload = json.loads(original)["payload"]
        record = {key: payload[key] for key in ("source", "tools", "external", "build_log_sha256")}
        log = (self.store / (record["build_log_sha256"] + ".log")).read_bytes()
        foreign = self.root / "sample_pkg-1.2.3-cp39-cp39-win32.whl"
        foreign.write_bytes(wheel.read_bytes())
        mislabeled = self.root / wheel.name
        mislabeled.write_bytes(wheel_bytes("cp39-cp39-win32"))
        other = self.root / wheel.name.replace("sample_pkg", "other_pkg")
        other.write_bytes(wheel.read_bytes())
        ambiguous = self.root / wheel.name.replace("-py3-", "-1-py3-")
        ambiguous.write_bytes(wheel.read_bytes())
        with zipfile.ZipFile(ambiguous, "a") as archive:
            archive.writestr("other-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
        for candidate, diagnostic in ((foreign, "incompatible"), (mislabeled, "WHEEL tags"), (other, "wheel identity differs"), (ambiguous, "ambiguous")):
            with subtests.test(wheel=candidate.name), pytest.raises(ValueError, match=diagnostic):
                _publish_build_receipt(self.root, "sample-pkg", "1.2.3", record, candidate, build_log=log)
            assert path.read_bytes() == original
        assert verify_build_receipt(self.root, "sample-pkg", "1.2.3", self.source).wheel == wheel

    def test_release_checks_selected_installed_tool_against_its_sdist_build_receipt(self) -> None:
        from research_repo_tools import cli
        from research_repo_tools._venv_config import environment_site_packages

        stream = io.BytesIO(self.wheel)
        with zipfile.ZipFile(stream, "a") as archive:
            archive.writestr("sample_pkg_data/model.bin", bytes(33 * 1024 * 1024), compress_type=zipfile.ZIP_DEFLATED)
        self.configure_source(stream.getvalue())
        manifest = self.root / "pyproject.toml"
        manifest.write_bytes(manifest.read_bytes() + b'\n[tool.research-repo-tools.release]\npublished-dependencies=["sample-pkg"]\n')
        lock = self.root / "uv.lock"
        lock.write_bytes(lock.read_bytes().replace(f"size={self.source['size']},".encode(), b""))
        self.build()
        environment = self.root / ".venv"
        site = environment_site_packages(environment)
        scripts = environment / ("Scripts" if os.name == "nt" else "bin")
        with (
            attribute(dependency_sources, "HttpSourceProvider", returns(self.provider)),
            attribute(dependency_provenance, "inspect_selected_installations", partial(_dependency_probe.inspect_selected_installations, paths=(site,))),
            attribute(dependency_provenance.sysconfig, "get_path", returns(str(scripts))),
            attribute(dependency_provenance, "_check_lock", returns(None)),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            arguments = ["--root", str(self.root), "release", "dependencies", "--progress", "none"]
            assert cli.main(arguments) == 0, errors.getvalue()
            assert "Verified 1 published" in output.getvalue()
            (site / "sample_pkg.py").write_bytes(b"VALUE = 41\n")
            assert cli.main(arguments) == 1
            assert "runtime bytes differ" in errors.getvalue()
            (site / "sample_pkg.py").write_bytes(b"VALUE = 42\n")
            next(self.store.glob("*.json")).unlink()
            assert cli.main(arguments) == 1
            assert "source-build evidence is missing" in errors.getvalue()

    def test_source_without_locked_size_must_match_registry_before_building(self) -> None:
        lock = self.root / "uv.lock"
        original = lock.read_bytes()
        digest = str(self.source["hash"]).encode()
        assert digest in original
        lock.write_bytes(original.replace(f"size={self.source['size']},".encode(), b"").replace(digest, b"sha256:" + b"0" * 64))
        with (
            attribute(dependency_sources, "HttpSourceProvider", returns(self.provider)),
            pytest.raises(ValueError, match="locked source archive differs"),
        ):
            dependency_builds.locked_sdist(self.graph, "sample-pkg")

    def test_runtime_bundle_exports_verified_native_wheel_without_signing_key(self, subtests) -> None:
        from contextlib import redirect_stderr

        from research_repo_tools import cli, runtime_policy_build
        from research_repo_tools.runtime_policy import runtime_requirements, verify_runtime
        from research_repo_tools.runtime_policy_build import record_runtime_policy

        self.build()
        destination = self.root.parent / "runtime bundle"
        with attribute(runtime_policy_build, "_check_lock", returns(None)):
            policy = record_runtime_policy(self.root, destination, provider=self.provider)
        assert verify_runtime(policy, environment=self.root / ".venv", artifacts=destination) == ("sample-pkg",)
        assert "key" not in {path.name for path in destination.iterdir()}
        assert str(self.store).encode() not in policy.payload
        args = [
            "--root",
            str(self.root),
            "release",
            "runtime",
            "requirements",
            "--policy",
            str(destination / "runtime.json"),
            "--sha256",
            policy.digest,
            "--output",
        ]
        retained = {path: path.read_bytes() for path in destination.iterdir()}
        for suffix in ("*.receipt.json", "*.log"):
            (target,) = destination.glob(suffix)
            with subtests.test(target=target.name), redirect_stderr(io.StringIO()) as error:
                assert cli.main([*args, str(target)]) == 1
                assert "duplicate target paths" in error.getvalue()
                assert {path: path.read_bytes() for path in destination.iterdir()} == retained
        output = destination / "exported.txt"
        assert cli.main([*args, str(output)]) == 0
        assert output.read_bytes() == runtime_requirements(policy)
        receipt = next(self.store.glob("*.json"))
        receipt.unlink()
        # The already approved portable bundle needs no machine-local key, but
        # a new recording cannot substitute wheel/version equality for evidence.
        assert len(verify_runtime(policy, environment=self.root / ".venv", artifacts=destination)) == 1
        retained = next(destination.glob("*.receipt.json"))
        retained_bytes = retained.read_bytes()
        retained.unlink()
        with pytest.raises(ValueError, match="regular file"):
            verify_runtime(policy, environment=self.root / ".venv", artifacts=destination)
        retained.write_bytes(retained_bytes + b" ")
        with pytest.raises(ValueError, match="SHA-256"):
            verify_runtime(policy, environment=self.root / ".venv", artifacts=destination)
        retained.write_bytes(retained_bytes)
        with attribute(runtime_policy_build, "_check_lock", returns(None)), pytest.raises(ValueError, match="missing"):
            record_runtime_policy(self.root, self.root.parent / "missing receipt bundle", provider=self.provider)

    def test_consumer_runtime_retains_only_the_supplier_and_its_locked_source_only_dependency(self) -> None:
        from research_repo_tools import runtime_policy_build
        from research_repo_tools.runtime_policy import verify_runtime

        manifest = self.root / "pyproject.toml"
        manifest.write_bytes(manifest.read_bytes() + b'tooling=["research-repo-tools==1.0","dev-tool==1.0"]\n')
        lock = self.root / "uv.lock"
        wheelhouse = self.root.parent / "published"
        wheelhouse.mkdir()
        artifacts: dict[str, bytes] = {}
        for name in ("research-repo-tools", "dev-tool"):
            filename = f"{name.replace('-', '_')}-1.0-py3-none-any.whl"
            wheel = fixture_wheel(name, "1.0", "py3-none-any", requires=("sample-pkg==1.2.3",) if name == "research-repo-tools" else ())
            (wheelhouse / filename).write_bytes(wheel)
            url = "https://files.pythonhosted.org/packages/fixture/" + filename
            digest = hashlib.sha256(wheel).hexdigest()
            with lock.open("ab") as stream:
                stream.write(
                    (
                        f'[[package]]\nname="{name}"\nversion="1.0"\nsource={{registry="https://pypi.org/simple"}}\n'
                        f'wheels=[{{url="{url}",hash="sha256:{digest}",size={len(wheel)}}}]\n'
                    ).encode()
                )
            self.provider.metadata[f"https://pypi.org/pypi/{name}/1.0/json"] = {
                "info": {"name": name, "version": "1.0"},
                "urls": [{"filename": filename, "url": url, "size": len(wheel), "digests": {"sha256": digest}, "yanked": False, "packagetype": "bdist_wheel"}],
            }
            artifacts[url] = wheel
        self.build()
        read_registry = self.provider.read

        def read(url: str) -> bytes:
            return artifacts[url] if url in artifacts else read_registry(url)

        python = self.root / ".venv" / VENV_PYTHON
        run_safe_command(
            "uv",
            [
                "pip",
                "install",
                "--offline",
                "--no-index",
                "--no-deps",
                "--no-config",
                "--python",
                str(python),
                "--find-links",
                str(wheelhouse),
                "research-repo-tools==1.0",
                "dev-tool==1.0",
            ],
        )
        bundle = self.root.parent / "runtime-bundle"
        with attribute(runtime_policy_build, "_check_lock", returns(None)), attribute(self.provider, "read", read):
            policy = runtime_policy_build.record_runtime_policy(self.root, bundle, provider=self.provider, consumer=True)
        packages = {item["name"]: item for item in json.loads(policy.payload)["packages"]}
        assert set(packages) == {"research-repo-tools", "sample-pkg"}
        native = packages["sample-pkg"]
        assert native["provenance"]["source"]["sha256"] == hashlib.sha256(self.provider.source).hexdigest()
        assert native["sha256"] == hashlib.sha256(self.wheel).hexdigest()
        receiving = self.root.parent / "receiver"
        runtime_policy_build.install_runtime(policy, receiving, artifacts=bundle)
        assert verify_runtime(policy, environment=receiving, artifacts=bundle) == ("research-repo-tools", "sample-pkg")
        (bundle / native["filename"]).write_bytes(b"substituted wheel")
        with pytest.raises(ValueError, match="SHA-256"):
            runtime_policy_build.install_runtime(policy, self.root.parent / "rejected", artifacts=bundle)
        assert not (self.root.parent / "rejected").exists()
        supplier_wheel = wheelhouse / "research_repo_tools-1.0-py3-none-any.whl"
        run_safe_command("uv", ["pip", "install", "--offline", "--no-config", "--no-deps", "--reinstall", "--python", str(python), str(supplier_wheel)])
        untrusted_bundle = self.root.parent / "direct-url-bundle"
        with attribute(runtime_policy_build, "_check_lock", returns(None)), pytest.raises(ValueError, match="requires registry-installed distributions"):
            runtime_policy_build.record_runtime_policy(self.root, untrusted_bundle, provider=self.provider, consumer=True)
        assert not untrusted_bundle.exists()
        (self.root / "dependency-sources.toml").write_bytes(b'schema=1\n[projects.nested]\necosystem="python"\ndirectory="nested"\n')
        with pytest.raises(ValueError, match="requires the declared root Python project"):
            runtime_policy_build.record_runtime_policy(self.root, untrusted_bundle, provider=self.provider, consumer=True)
        assert not untrusted_bundle.exists()

    def test_runtime_bundle_rejects_stale_native_build_evidence(self) -> None:
        from research_repo_tools import runtime_policy_build
        from research_repo_tools.runtime_policy_build import record_runtime_policy

        self.build()
        with (self.root / "pyproject.toml").open("ab") as stream:
            stream.write(b"\n# changed build inputs\n")
        with attribute(runtime_policy_build, "_check_lock", returns(None)), pytest.raises(ValueError, match="stale"):
            record_runtime_policy(self.root, self.root.parent / "stale runtime bundle", provider=self.provider)

    def test_runtime_bundle_authenticates_the_copied_build_log_bytes(self) -> None:
        from research_repo_tools import runtime_policy_build

        self.build()
        destination = self.root.parent / "changed log bundle"
        original = runtime_policy_build.read_regular

        def changed_copy(path, limit):
            payload = original(path, limit)
            # The receipt verifier read the real authenticated log. Model a
            # changed observation at the subsequent retained-byte read only.
            return payload + b"changed between reads" if path.suffix == ".log" else payload

        with attribute(runtime_policy_build, "_check_lock", returns(None)), attribute(runtime_policy_build, "read_regular", changed_copy):
            with pytest.raises(ValueError, match="SHA-256"):
                runtime_policy_build.record_runtime_policy(self.root, destination, provider=self.provider)
        assert not destination.exists()

    def test_bad_source_hash_never_installs_or_issues_receipt(self) -> None:
        self.provider.source += b"tampered"
        with attribute(dependency_builds, "_build_environment", Recorder()) as build, pytest.raises(ValueError, match="differs|missing"):
            prepare_dependency_builds(self.root, provider=self.provider)
        assert not build.calls
        assert not self.store.exists()
        assert not (self.root / ".venv").exists()

    def test_receipt_store_cannot_overlap_checkout_or_be_relative(self, subtests) -> None:
        for path in (Path("relative"), self.root, self.root / "store", self.root.parent):
            with subtests.test(path=path), pytest.raises(ValueError, match="absolute|separate"):
                dependency_build_receipts.build_store(self.root, path)


class TestBuildPolicy:
    def test_source_build_ownership_for_nested_python_projects(self, subtests) -> None:
        ui = {"ecosystem": "python", "directory": "tooling/ui"}
        docs = {"ecosystem": "python", "directory": "docs"}
        builds = {"packages": ["sample-pkg"], "group": "build"}
        nested = {"schema": 1, "projects": {"ui": ui, "docs": docs}}
        assert parse_policy(nested).source_builds is None
        with pytest.raises(ValueError, match="require a declared root Python project"):
            parse_policy(nested | {"source-builds": builds})
        for projects in ({"ui": ui}, {"python": {"ecosystem": "python"}, "ui": ui, "docs": docs}):
            with subtests.test(projects=projects):
                policy = parse_policy({"schema": 1, "projects": projects, "source-builds": builds})
                assert policy.source_builds == parse_build_policy(builds)

    def test_windows_record_separators_preserve_installed_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary)
            info = site / "sample-1.0.dist-info"
            info.mkdir()
            (info / "METADATA").write_bytes(b"Name: sample\nVersion: 1.0\n")
            package = site / "sample"
            package.mkdir()
            (package / "resource.bin").write_bytes(PAYLOAD)
            (info / "RECORD").write_bytes(b"sample\\resource.bin,,\nsample-1.0.dist-info/METADATA,,\n")
            dist = PathDistribution(info)
            # Model native path lookup for importlib.metadata on POSIX. Windows
            # uses the actual distribution and filesystem without substitutions.
            lookup = nullcontext() if os.name == "nt" else attribute(dist, "locate_file", Recorder(lambda path: site / str(path).replace("\\", "/")))
            with lookup, attribute(_dependency_probe, "os", SimpleNamespace(vars(os), sep="\\")):
                snapshot = DistributionSnapshot(dist)
            assert tuple(map(str, snapshot.records)) == ("sample/resource.bin", "sample-1.0.dist-info/METADATA")
            observed = inspect_distribution(snapshot)["files"]
            assert isinstance(observed, dict)
            assert observed["sample/resource.bin"] == hashlib.sha256(PAYLOAD).hexdigest()

    def test_windows_record_spelling_requires_one_native_file_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary).resolve()
            package = site / "sample"
            package.mkdir()
            actual = package / "resource.bin"
            actual.write_bytes(PAYLOAD)
            declared = PurePosixPath("sample/RESOURCE.BIN")
            differently_cased = site / declared
            if not differently_cased.exists():
                os.link(actual, differently_cased)
            assert actual.samefile(differently_cased)

            # Model GetFinalPathNameByHandle on a case-insensitive volume.
            with attribute(Path, "resolve", returns(actual)):
                assert _dependency_probe._windows_record_spelling(site, site, declared, _dependency_probe._link_spellings) == PurePosixPath(
                    "sample/resource.bin"
                )
                different = site / "other"
                different.write_bytes(PAYLOAD)
                lstat = Path.lstat
                with attribute(Path, "lstat", lambda path: lstat(different if str(path) == str(differently_cased) else path)):
                    assert _dependency_probe._windows_record_spelling(site, site, declared, _dependency_probe._link_spellings) == declared

            if os.name == "nt" and {p.name for p in package.iterdir()} == {"resource.bin"}:
                info = site / "sample-1.dist-info"
                info.mkdir()
                (info / "METADATA").write_bytes(b"Name: sample\nVersion: 1\n")
                (info / "RECORD").write_bytes(b"sample/RESOURCE.BIN,,\n")
                files = inspect_installation("sample", paths=(site,), limit=InstalledLimits(3, 4096))["files"]
                assert isinstance(files, dict)
                assert set(files) == {"sample/resource.bin", "sample-1.dist-info/METADATA", "sample-1.dist-info/RECORD"}

    def test_windows_record_spelling_keeps_the_link_name_for_an_external_cache_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            site = root / "site"
            package = site / "sample"
            package.mkdir(parents=True)
            cached = root / "installer-cache.bin"
            cached.write_bytes(PAYLOAD)
            link = package / "resource.bin"
            try:
                link.symlink_to(cached)
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    pytest.skip("Windows symlink privilege unavailable")
                raise
            declared = PurePosixPath("sample/RESOURCE.BIN")
            # On a case-sensitive host, model the native lookup of this one alias.
            declared_path = site / declared
            lstat, is_link = Path.lstat, Path.is_symlink
            with (
                attribute(Path, "is_symlink", lambda path: is_link(link if str(path) == str(declared_path) else path)),
                attribute(Path, "lstat", lambda path: lstat(link if str(path) == str(declared_path) else path)),
            ):
                result = _dependency_probe._windows_record_spelling(site, site, declared, _dependency_probe._link_spellings)
            assert result == PurePosixPath("sample/resource.bin")
            assert (site / result).resolve(strict=True) == cached

    def test_invalid_record_rows_fail_before_file_observation(self, subtests) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary)
            info = site / "sample-1.dist-info"
            info.mkdir()
            (info / "METADATA").write_bytes(b"Name: sample\nVersion: 1\n")
            file = site / "sample.py"
            file.write_bytes(PAYLOAD)
            for row in (
                b",,\n",
                b"sample.py\n",
                b"sample.py,\n",
                b"name,bad-hash,1\n",
                b"name,sha256=,1\n",
                b"name,sha256=AA,1\n",
                b"name,unknown=AA,1\n",
                b"name,sha256=??,1\n",
                b"name,,not-a-size\n",
                b'"unterminated\n',
            ):
                with subtests.test(row=row):
                    (info / "RECORD").write_bytes(row)
                    with pytest.raises(ValueError, match="sample: invalid installed RECORD"):
                        distribution_inventory((site,))

            (info / "RECORD").write_bytes(b"sample\x00.py,,\n")
            with pytest.raises(ValueError, match="sample: installed RECORD contains an unsafe path"):
                distribution_inventory((site,))

            for recorded in (b"", b"sha256=" + base64.urlsafe_b64encode(hashlib.sha256(b"old").digest()).rstrip(b"=")):
                (info / "RECORD").write_bytes(b"sample.py," + recorded + b",3\n")
                files = inspect_installation("sample", paths=(site,))["files"]
                assert isinstance(files, dict)
                assert files["sample.py"] == hashlib.sha256(PAYLOAD).hexdigest()

    def test_metadata_and_record_are_read_from_the_selected_regular_file(self, subtests) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary)
            metadata = site / "sample-1.dist-info"
            metadata.mkdir()
            (metadata / "METADATA").write_bytes(b"Name: sample\nVersion: 1\n")
            (metadata / "RECORD").write_bytes(b"")
            replacement = site / "other"
            replacement.write_bytes(b"")
            open_file = os.open
            for selected in (metadata / "METADATA", metadata / "RECORD"):

                def changed(path, flags):
                    return open_file(replacement if path == selected else path, flags)

                with (
                    subtests.test(selected=selected),
                    attribute(os, "open", changed),
                    pytest.raises(ValueError, match="changed before reading"),
                ):
                    distribution_inventory((site,))

    def test_file_backed_metadata_is_rejected_before_reading(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary)
            (site / "sample.egg-info").write_bytes(b"Name: sample\nVersion: 1\n")
            with pytest.raises(ValueError, match=r"sample\.egg-info: installed metadata requires a directory"):
                distribution_inventory((site,))

    def test_inventory_fails_when_it_cannot_read_a_whole_package(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary)
            info = site / "sample-1.0.dist-info"
            info.mkdir()
            (info / "METADATA").write_bytes(b"Name: sample\nVersion: 1.0\n")
            (info / "RECORD").write_bytes(b"sample/recorded.py,,\n")
            package = site / "sample"
            package.mkdir()
            (package / "recorded.py").write_bytes(PAYLOAD)
            nested = package / "nested"
            nested.mkdir()
            snapshot = distribution_inventory((site,))["sample"]
            with (
                attribute(Path, "is_junction", lambda path: path == nested),
                pytest.raises(ValueError, match="sample: .*package directories: sample/nested"),
            ):
                inspect_distribution(snapshot)
            scandir = os.scandir

            def deny_nested(path):
                if path == nested or path == str(nested):
                    raise PermissionError("unreadable nested package directory")
                return scandir(path)

            with attribute(os, "scandir", deny_nested), pytest.raises(PermissionError, match="unreadable nested"):
                inspect_distribution(snapshot)

            # Model a dangling file link even on Windows hosts without symlink privileges.
            dangling = package / "unrecorded"
            dangling.touch()
            original_stat, original_is_link = Path.stat, Path.is_symlink

            def dangling_stat(path, **kwargs):
                if path == dangling and kwargs.get("follow_symlinks", True):
                    raise FileNotFoundError(path)
                return original_stat(path, **kwargs)

            with (
                attribute(Path, "stat", dangling_stat),
                attribute(Path, "is_symlink", lambda path: path == dangling or original_is_link(path)),
                pytest.raises(ValueError, match="sample: installed package requires a regular file: sample/unrecorded"),
            ):
                inspect_distribution(snapshot)

    def test_wheel_checks_original_member_names_before_zipfile_normalizes_them(self, subtests) -> None:
        metadata = [("sample-1.dist-info/" + name, b"metadata") for name in ("METADATA", "WHEEL", "RECORD")]
        for spelling in ("sample/resource\x00suffix", "sample\\resource"):
            with subtests.test(spelling=spelling):
                payload = zip_bytes([*metadata, (spelling, PAYLOAD)])
                with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                    assert archive.infolist()[-1].orig_filename == spelling
                    files = {member.filename: hashlib.sha256(archive.read(member)).hexdigest() for member in archive.infolist()}
                with pytest.raises(ValueError, match="archive path"):
                    verify_wheel_payload("sample", payload, {"files": files})

    def test_environment_inventory_is_linear_and_rechecks_live_identities(self, subtests) -> None:
        for damage in (None, "duplicate", "added", "removed", "changed", "unclaimed"):
            with subtests.test(damage=damage), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                environment = root / ".venv"
                site = environment / ("Lib/site-packages" if os.name == "nt" else "lib/python3.15/site-packages")
                site.mkdir(parents=True)
                (environment / "pyvenv.cfg").write_bytes(b"include-system-site-packages = false\n")
                packages = [f"sample{index}" for index in range(8)]
                dependencies = ",".join(f'"{name}==1.0"' for name in packages)
                (root / "pyproject.toml").write_bytes(
                    f'[project]\nname="consumer"\nversion="1.0"\nrequires-python=">=3.15"\ndependencies=[{dependencies}]\n'.encode()
                )
                lock = 'version=1\n[[package]]\nname="consumer"\nversion="1.0"\nsource={virtual="."}\n'
                expected = {}
                wheels = {}
                for name in packages:
                    lock += f'[[package]]\nname="{name}"\nversion="1.0"\nsource={{registry="https://pypi.org/simple"}}\n'
                    metadata = f"{name}-1.0.dist-info"
                    contents = {
                        f"{name}.py": INERT_MODULE,
                        f"{metadata}/METADATA": f"Name: {name}\nVersion: 1.0\n".encode(),
                        f"{metadata}/WHEEL": b"Wheel-Version: 1.0\nTag: py3-none-any\n",
                    }
                    record = f"{metadata}/RECORD"
                    contents[record] = "".join(f"{path},,\n" for path in (*contents, record)).encode()
                    write_site_packages(site, contents)
                    expected[name] = {path: hashlib.sha256(data).hexdigest() for path, data in contents.items()}
                    wheels[name] = zip_bytes(contents.items())
                    digest = hashlib.sha256(wheels[name]).hexdigest()
                    lock += (
                        f'wheels=[{{url="https://files.pythonhosted.org/fixture/{name}-1.0-py3-none-any.whl",'
                        f'hash="sha256:{digest}",size={len(wheels[name])}}}]\n'
                    )
                (root / "uv.lock").write_bytes(lock.encode())
                graph = dependency_graphs.inspect_project(root, DependencyProject("python"))
                if damage == "unclaimed":
                    owned = site / "consumer-1.0.dist-info"
                    owned.mkdir()
                    (owned / "METADATA").write_bytes(b"Name: consumer\nVersion: 1.0\n")
                    (owned / "RECORD").write_bytes(b"consumer-1.0.dist-info/METADATA,,\nassets/payload,,\n")
                    (site / "assets").mkdir()
                    (site / "assets/payload").write_bytes(b"project-owned")
                original_open = _dependency_probe._open_regular
                metadata_reads = []
                verified = []

                def counted_open(path, *args, **kwargs):
                    if path.name == "METADATA":
                        metadata_reads.append(path)
                    return original_open(path, *args, **kwargs)

                def published(name, version, locked, observations, **kwargs):
                    assert observations[0]["files"] == expected[name]
                    verify_wheel_payload(name, wheels[name], observations[0])
                    verified.append(name)
                    if len(verified) != len(packages):
                        return
                    if damage in {"duplicate", "added"}:
                        extra = site / "extra-1.0.dist-info"
                        extra.mkdir()
                        (extra / "METADATA").write_bytes(f"Name: {'sample0' if damage == 'duplicate' else 'extra'}\nVersion: 1.0\n".encode())
                        (extra / "RECORD").write_bytes(b"extra-1.0.dist-info/METADATA,,\nextra-1.0.dist-info/RECORD,,\n")
                    elif damage == "removed":
                        shutil.rmtree(site / "sample0-1.0.dist-info")
                    elif damage == "changed":
                        (site / "sample0.py").write_bytes(b"unpublished bytes\n")
                    elif damage == "unclaimed":
                        (site / "consumer-1.0.dist-info/RECORD").write_bytes(b"consumer-1.0.dist-info/METADATA,,\n")

                with (
                    attribute(_dependency_probe, "_open_regular", counted_open),
                    attribute(dependency_provenance, "_published_wheel", published),
                ):
                    if damage is None:
                        verify_python_environment(graph)
                        assert metadata_reads
                        assert len(metadata_reads) <= 8 * len(packages), "metadata reads must scale with packages, not packages squared"
                    else:
                        with pytest.raises(ValueError, match="duplicate installed identities|changed during verification"):
                            verify_python_environment(graph)
                assert verified == packages

    def test_parsed_distribution_owns_metadata_and_requires_a_fresh_observation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary)
            metadata = site / "sample-1.0.dist-info"
            metadata.mkdir()
            identity = metadata / "METADATA"
            identity.write_bytes(b"Name: Sample_Pkg\nVersion: 1.0\n")
            (metadata / "RECORD").write_bytes(b"sample-1.0.dist-info/METADATA,,\nsample-1.0.dist-info/RECORD,,\n")
            parsed = distribution_inventory((site,))["sample-pkg"]
            assert (parsed.name, parsed.version) == ("sample-pkg", "1.0")
            assert isinstance(parsed.records, tuple)
            with pytest.raises(FrozenInstanceError):
                setattr(parsed, "name", "unrelated")
            original = inspect_distribution(parsed)
            identity.write_bytes(b"Name: Sample_Pkg\nVersion: 2.0\n")
            assert parsed.version == "1.0"
            fresh = distribution_inventory((site,))["sample-pkg"]
            assert fresh.version == "2.0"
            assert inspect_distribution(fresh) != original
            for invalid in (b"Name: sample\n", b"Name: ../unsafe\nVersion: 1.0\n", b"Name: sample\nVersion: 1\nVersion: 2\n"):
                identity.write_bytes(invalid)
                with pytest.raises(ValueError, match="requires a package name and version"):
                    distribution_inventory((site,))
            identity.write_bytes(b"Name: sample\nVersion: 1.0\n")
            unsafe = site / "outside.py"
            unsafe.write_bytes(b"untrusted bytes\n")
            # importlib.metadata omits nonexistent RECORD targets. Retain an
            # existing absolute target so the parser actually sees the defect.
            (metadata / "RECORD").write_bytes(f"{unsafe.as_posix()},,\n".encode())
            with pytest.raises(ValueError, match="unsafe path"):
                distribution_inventory((site,))

    def test_installed_hashes_stream_exact_bytes_with_a_cumulative_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary)
            metadata = site / "sample-1.0.dist-info"
            metadata.mkdir()
            contents = {
                "sample.bin": b"native\r\n\xff\x00" * 250000,
                "empty.bin": b"",
                "sample-1.0.dist-info/METADATA": b"Name: sample\nVersion: 1.0\n",
            }
            record = "sample-1.0.dist-info/RECORD"
            contents[record] = "".join(f"{name},,\n" for name in (*contents, record)).encode()
            for name, data in contents.items():
                (site / name).write_bytes(data)
            original_open = _dependency_probe._open_regular
            reads = []

            @contextmanager
            def bounded_open(path, *args, **kwargs):
                with original_open(path, *args, **kwargs) as stream:

                    def read(size=-1):
                        assert size >= 0
                        assert size <= 4 * 1024 * 1024, "small files must not reserve the whole package allowance"
                        reads.append((path.name, size))
                        return original_read(size)

                    original_read = stream.read
                    with attribute(stream, "read", read):
                        yield stream

            expected = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
            total = sum(map(len, contents.values()))
            with attribute(_dependency_probe, "_open_regular", bounded_open):
                assert inspect_installation("sample", paths=(site,), limit=512 * 1024 * 1024)["files"] == expected
                assert inspect_installation("sample", paths=(site,), limit=total)["files"] == expected
                with pytest.raises(ValueError, match=rf"sample: installed\.bytes limit exceeded \(observed={total}, limit={total - 1}\)"):
                    inspect_installation("sample", paths=(site,), limit=total - 1)
            payload_reads = [size for name, size in reads if name == "sample.bin"]
            assert payload_reads
            assert max(payload_reads) < len(contents["sample.bin"])
            changed = contents["sample.bin"][:-1] + b"!"
            (site / "sample.bin").write_bytes(changed)
            hashes = inspect_installation("sample", paths=(site,))["files"]
            assert isinstance(hashes, dict)
            assert hashes["sample.bin"] == hashlib.sha256(changed).hexdigest()

    def test_build_environment_preserves_native_compiler_discovery_and_isolates_configuration(self, subtests) -> None:
        for discovery_key in ("ProgramFiles", "PROGRAMFILES", "ProgramFiles(x86)", "PROGRAMFILES(X86)", "ProgramData", "PROGRAMDATA"):
            with subtests.test(key=discovery_key), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                uv = root / "uv.exe"
                uv.write_bytes(b"native executable fixture")
                inherited = {
                    discovery_key: r"C:\Native toolchain",
                    "PATH": "native-path",
                    "PYTHONPATH": "untrusted",
                    "UV_INDEX_URL": "untrusted",
                    "HOME": "ambient",
                }
                policy = parse_build_policy({"packages": ["sample-pkg"], "group": "build"})
                assert policy is not None
                with (
                    temporary_mapping(os.environ, inherited, clear=True),
                    attribute(
                        dependency_builds, "run_safe_command", Recorder(returns(subprocess.CompletedProcess([], 0, "# locked build requirements\n")))
                    ) as run,
                    attribute(dependency_builds, "_tool_inventory", returns({})),
                ):
                    _, environment, _ = dependency_builds._build_environment(root, root, policy, uv)
                assert {key.upper(): value for key, value in environment.items()}[discovery_key.upper()] == r"C:\Native toolchain"
                assert environment["PATH"] == "native-path"
                assert environment["HOME"] == str(root / "home")
                assert "PYTHONPATH" not in environment
                assert "UV_INDEX_URL" not in environment
                for call in run.calls:
                    assert call.kwargs["env"] == environment

    def test_source_build_selection_is_explicit_and_strict(self, subtests) -> None:
        policy = parse_build_policy({"packages": ["sample-pkg"], "group": "build"})
        assert (policy.packages if policy else None) == ("sample-pkg",)
        for data in (
            {},
            {"packages": []},
            {"packages": ["sample-pkg", "sample-pkg"], "group": "build"},
            {"packages": ["Sample_Pkg"], "group": "build"},
            {"packages": ["sample-pkg"], "group": "../build"},
            {"packages": ["sample-pkg"], "group": "build", "trust-local": True},
        ):
            with subtests.test(data=data), pytest.raises(ValueError):
                parse_build_policy(data)

    def test_published_wheel_defaults_do_not_accept_relocation(self) -> None:
        payload = wheel_bytes()
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            files = {name: hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()}
        with pytest.raises(ValueError, match="relocation"):
            verify_wheel_payload("sample-pkg", payload, {"files": files})

    def test_external_inputs_require_pinned_portable_paths(self, subtests) -> None:
        baseline = {
            "package": "sample-pkg",
            "platform": "win32-x86_64",
            "url": "https://github.com/example/tool/releases/download/v1/tool.zip",
            "sha256": "a" * 64,
            "member": "native.exe",
            "wheel-member": "sample_pkg-1.2.3.data/scripts/native.exe",
        }
        policy = parse_build_policy({"packages": ["sample-pkg"], "group": "build", "external": [baseline]})
        assert policy is not None
        assert policy.external[0].member == "native.exe"
        for changes in (
            {"url": "http://github.com/example/tool/releases/download/v1/tool.zip"},
            {"url": "https://example.com/tool.zip"},
            {"sha256": "latest"},
            {"member": "../native.exe"},
            {"wheel-member": "C:\\native.exe"},
            {"package": "unselected"},
        ):
            with subtests.test(changes=changes), pytest.raises(ValueError):
                parse_build_policy({"packages": ["sample-pkg"], "group": "build", "external": [{**baseline, **changes}]})

    def test_namespace_ownership_does_not_hide_unrecorded_files_and_limits_remain_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary)
            (site / "shared").mkdir()
            for package in ("first", "second"):
                metadata = site / f"{package}-1.0.dist-info"
                metadata.mkdir()
                (metadata / "METADATA").write_bytes(f"Name: {package}\nVersion: 1.0\n".encode())
                (metadata / "RECORD").write_bytes(f"shared/{package}.py,,\n{package}-1.0.dist-info/METADATA,,\n{package}-1.0.dist-info/RECORD,,\n".encode())
                (site / "shared" / f"{package}.py").write_bytes(b"value = 1\n")
            shared = frozenset({"shared/first.py", "shared/second.py"})
            observed = inspect_installation("first", paths=(site,), shared_files=shared)
            assert isinstance(observed["files"], dict)
            assert "shared/first.py" in observed["files"]
            assert "shared/second.py" not in observed["files"]
            assert inspect_installation("first", paths=(site,), limit=512 * 1024 * 1024, shared_files=shared) == observed
            with pytest.raises(ValueError, match="first: .*at most 512 MiB"):
                inspect_installation("first", paths=(site,), limit=512 * 1024 * 1024 + 1)
            shutil.copyfile(FIXTURES / "must_not_run.py", site / "shared/unrecorded.py")
            files = inspect_installation("first", paths=(site,), shared_files=shared)["files"]
            assert isinstance(files, dict)
            assert "shared/unrecorded.py" in files
            with pytest.raises(ValueError, match=r"installed\.bytes limit exceeded \(observed=9, limit=8\)"):
                inspect_installation("first", paths=(site,), limit=8, shared_files=shared)

    def test_zip64_and_directory_limits_precede_zip_index_allocation(self, subtests) -> None:
        files = {"pkg-1.dist-info/METADATA": b"metadata", "pkg-1.dist-info/WHEEL": b"wheel", "pkg-1.dist-info/RECORD": b""}
        observed = {"files": {path: hashlib.sha256(data).hexdigest() for path, data in files.items()}}
        for zip64 in (False, True):
            buffer = io.BytesIO()
            with attribute(zipfile, "ZIP_FILECOUNT_LIMIT", 2 if zip64 else 65535), zipfile.ZipFile(buffer, "w") as archive:
                archive.comment = b"fixture"
                for path, data in files.items():
                    archive.writestr(path, data)
            data = buffer.getvalue()
            assert (b"PK\x06\x07" in data) == zip64
            end = data.rindex(b"PK\x05\x06")
            length, offset = struct.unpack_from("<II", data, end + 12)
            directory = data.index(b"PK\x01\x02")
            if zip64:
                length = data.index(b"PK\x06\x06") - directory
            else:
                assert offset == directory
            limits = replace(NATIVE_WHEEL, directory_bytes=length, entries=3)

            def verify(payload, bounds):
                dependency_provenance._verify_wheel_stream("pkg", io.BytesIO(payload), observed, limits=bounds, scripts=None, relocated_checks=None)

            verify(data, limits)
            if zip64:
                for length_to_shorten, expected_error in ((20, "truncated ZIP64 locator"), (56, "truncated ZIP64 end record")):
                    stream = io.BytesIO(data)
                    read = stream.read

                    def short_read(size: int = -1) -> bytes:
                        result = read(size)
                        return result[:-1] if size == length_to_shorten else result

                    with attribute(stream, "read", short_read), pytest.raises(ValueError, match=f"pkg: {expected_error}"):
                        _wheel_archive.preflight("pkg", stream, limits, float("inf"))
            with pytest.raises(ValueError, match="ZIP64 end record|inconsistent ZIP central directory"):
                verify(b"#!/usr/bin/env python3\n" + data, limits)
            with pytest.raises(ValueError, match="CRC-32"):
                verify(data.replace(b"metadata", b"corrupt!", 1), limits)
            cases = [(data, replace(limits, directory_bytes=length - 1), "wheel.central_directory_bytes"), (data, replace(limits, entries=2), "wheel.entries")]
            if not zip64:
                for field, value, diagnostic in ((4, 1, "multidisk"), (16, offset + 1, "inconsistent ZIP")):
                    damaged = bytearray(data)
                    struct.pack_into("<H" if field == 4 else "<I", damaged, end + field, value)
                    cases.append((damaged, limits, diagnostic))
                damaged = bytearray(data)
                struct.pack_into("<HH", damaged, end + 8, 2, 2)
                cases.append((damaged, replace(limits, entries=2), "wheel.entries.*observed=3, limit=2"))
                cases.append((damaged, limits, "entry count differs"))
                damaged = bytearray(data)
                struct.pack_into("<H", damaged, directory + 28, 65535)
                cases.append((damaged, limits, "central header"))
            else:
                damaged = bytearray(data)
                struct.pack_into("<I", damaged, end - 4, 2)
                cases.append((damaged, limits, "ZIP64 locator"))
            for payload, bounds, diagnostic in cases:
                with subtests.test(zip64=zip64, diagnostic=diagnostic), attribute(zipfile, "ZipFile", raises(AssertionError("allocated ZIP index"))):
                    with pytest.raises(ValueError, match=diagnostic):
                        verify(payload, bounds)

    def test_wheel_rejects_nonregular_members_before_hashing(self, subtests) -> None:
        for name, mode, content, error in (
            ("link", 0o120777, b"unused", "cannot contain symlinks"),
            ("pipe", 0o010644, b"", "unsupported file type"),
            ("dir/", 0o040755, b"unexpected", "nonempty directory"),
        ):
            buffer = io.BytesIO()
            with subtests.test(name=name), zipfile.ZipFile(buffer, "w") as archive:
                member = zipfile.ZipInfo(name)
                member.create_system = 3
                member.external_attr = mode << 16
                archive.writestr(member, content)
            with subtests.test(name=name), pytest.raises(ValueError, match=error):
                verify_wheel_payload("sample", buffer.getvalue(), {"files": {}})

    def test_member_stream_must_match_its_declared_length(self, subtests) -> None:
        member = zipfile.ZipInfo("sample.txt")
        member.file_size = 3
        for content in (b"ab", b"abcd"):
            with subtests.test(content=content):
                with (
                    zipfile.ZipFile(io.BytesIO(), "w") as archive,
                    attribute(archive, "open", returns(io.BytesIO(content))),
                    pytest.raises(ValueError, match="expanded wheel member differs from its declared size"),
                ):
                    _wheel_archive.member_digest("sample", archive, member, NATIVE_WHEEL, 0, float("inf"))

    def test_empty_member_must_finish_its_final_read_within_the_deadline(self, subtests) -> None:
        with zipfile.ZipFile(io.BytesIO(), "w") as archive:
            archive.writestr("sample.dist-info/RECORD", b"")
            member = archive.getinfo("sample.dist-info/RECORD")
            for finish in (1, 3):
                with subtests.test(finish=finish), attribute(_wheel_archive.time, "monotonic", scripted([0, finish])):
                    if finish == 1:
                        assert _wheel_archive.member_digest("sample", archive, member, NATIVE_WHEEL, 0, 2) == hashlib.sha256(b"").hexdigest()
                    else:
                        with pytest.raises(ValueError, match="wheel verification exceeded"):
                            _wheel_archive.member_digest("sample", archive, member, NATIVE_WHEEL, 0, 2)

    def test_member_hashing_bounds_all_reads_and_rechecks_relocated_data(self, subtests) -> None:
        data = PAYLOAD * 1000
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "asset.bin").write_bytes(data)
            buffer = io.BytesIO()
            contents = {"sample-1.dist-info/METADATA": b"meta", "sample-1.dist-info/WHEEL": b"tags", "sample-1.dist-info/RECORD": b"", "sample.bin": data}
            with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for path, content in contents.items():
                    archive.writestr(path, content)
                archive.writestr("sample-1.data/data/asset.bin", data)
            observed = {"files": {path: hashlib.sha256(content).hexdigest() for path, content in contents.items()}}
            checks = []
            original = zipfile.ZipExtFile.read

            def bounded(source, size=-1):
                assert size > 0
                assert size <= 97
                return original(source, size)

            limits = replace(NATIVE_WHEEL, expanded_bytes=2 * len(data) + 8, member_bytes=len(data))

            def verify(bounds):
                dependency_provenance._verify_wheel_stream("sample", buffer, observed, limits=bounds, scripts=root / "bin", relocated_checks=checks)

            with attribute(_wheel_archive, "CHUNK_BYTES", 97), attribute(zipfile.ZipExtFile, "read", bounded):
                verify(limits)
                for bounds, diagnostic in (
                    (replace(limits, member_bytes=len(data) - 1), "wheel.member_bytes"),
                    (replace(limits, expanded_bytes=limits.expanded_bytes - 1), "wheel.expanded_bytes"),
                ):
                    with pytest.raises(ValueError, match=diagnostic):
                        verify(bounds)
            buffer.close()
            (check,) = checks
            with attribute(dependency_provenance.time, "monotonic", returns(10**12)):
                check()
            alternate = root / "alternate"
            alternate.mkdir()
            (alternate / "asset.bin").write_bytes(data)
            for parents in ([alternate], [root.resolve(), alternate]):
                with (
                    subtests.test(parents=parents),
                    attribute(Path, "resolve", scripted(parents)),
                    pytest.raises(ValueError, match="differs from the authenticated wheel"),
                ):
                    check()
            (root / "asset.bin").write_bytes(data[:-1] + b"!")
            with pytest.raises(ValueError, match="differs from the authenticated wheel"):
                check()

    def test_relocated_file_stops_between_reads_when_archive_deadline_expires(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / "asset.bin"
            data = b"x" * (2 * 1024 * 1024)
            target.write_bytes(data)
            destination = dependency_provenance._RelocatedWheelPath("sample", root, target, target.relative_to(root))
            read = os.read
            now = 10.0

            def delayed_read(fd: int, size: int) -> bytes:
                nonlocal now
                result = read(fd, size)
                now += 2
                return result

            with (
                attribute(os, "read", Recorder(delayed_read)) as observed,
                attribute(dependency_provenance.time, "monotonic", lambda: now),
                pytest.raises(ValueError, match="sample: wheel verification exceeded"),
            ):
                destination.verify(len(data), hashlib.sha256(data).hexdigest(), deadline=11.0)
            assert len(observed.calls) == 1

    def test_record_and_inventory_budgets_count_ignored_rows_and_live_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            info = root / "sample-1.dist-info"
            info.mkdir()
            (info / "METADATA").write_bytes(b"Name: sample\nVersion: 1\n")
            (root / "a,b").write_bytes(PAYLOAD)
            record = b'"a,b",,\r\nignored.pyc,,\r\n'
            (info / "RECORD").write_bytes(record)
            with attribute(_dependency_probe, "MAX_RECORD_BYTES", len(record) - 1), pytest.raises(ValueError, match="sample: installed.record_bytes"):
                distribution_inventory((root,))
            with attribute(_dependency_probe, "MAX_RECORD_ROWS", 1), pytest.raises(ValueError, match="installed.record_rows.*observed=2, limit=1"):
                distribution_inventory((root,))
            with attribute(_dependency_probe, "MAX_RECORD_ROW_BYTES", 4), pytest.raises(ValueError, match="installed.record_row_bytes"):
                distribution_inventory((root,))
            with _dependency_limits.verification_budget(), attribute(_dependency_limits, "MAX_TOTAL_RECORDS", 3):
                snapshot = distribution_inventory((root,))["sample"]
                with pytest.raises(ValueError, match="verification.inventory_entries.*observed=4, limit=3"):
                    distribution_inventory((root,))
            files = inspect_distribution(snapshot, limit=NATIVE_INSTALLATION)["files"]
            assert files == {
                name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in ("a,b", "sample-1.dist-info/METADATA", "sample-1.dist-info/RECORD")
            }
            with pytest.raises(ValueError, match="installed.files.*observed=1, limit=0"):
                inspect_distribution(snapshot, limit=InstalledLimits(0, len(PAYLOAD)))

    def test_archive_destinations_and_metadata_precede_inflation(self, subtests) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            prefix = Path(temporary)
            site = prefix / "site"
            site.mkdir()
            (site / "sample.bin").write_bytes(PAYLOAD)
            contents = {"sample-1.dist-info/METADATA": b"meta", "sample-1.dist-info/WHEEL": b"tags", "sample-1.dist-info/RECORD": b"", "sample.bin": PAYLOAD}
            observed = {"files": {path: hashlib.sha256(data).hexdigest() for path, data in contents.items()}, "location": str(site)}
            for path, method, diagnostic in (
                ("sample-1.data/data/site/sample.bin", zipfile.ZIP_STORED, "duplicate archive path"),
                ("late.bin", zipfile.ZIP_BZIP2, "unsupported wheel compression"),
            ):
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w") as archive:
                    for name, data in contents.items():
                        archive.writestr(name, data)
                    archive.writestr(path, PAYLOAD, compress_type=method)
                with (
                    subtests.test(path=path),
                    attribute(dependency_provenance, "member_digest", raises(AssertionError("inflated before preflight"))),
                    pytest.raises(ValueError, match=diagnostic),
                ):
                    verify_wheel_payload("sample", buffer.getvalue(), observed, scripts=prefix / "bin")

    @pytest.fixture
    def metadata_archive(self):
        contents = {"sample-1.dist-info/METADATA": b"meta", "sample-1.dist-info/WHEEL": b"tags", "sample-1.dist-info/RECORD": b""}
        observed = {"files": {path: hashlib.sha256(content).hexdigest() for path, content in contents.items()}}
        return zip_bytes(contents.items()), observed

    def test_metadata_identity_and_directory_work_are_bounded_before_inflation(self, metadata_archive) -> None:
        payload, observed = metadata_archive
        with (
            attribute(dependency_provenance, "ARCHIVE_SECONDS", 0),
            attribute(zipfile, "ZipFile", raises(AssertionError("expired verification allocated the ZIP index"))),
            pytest.raises(ValueError, match="wheel verification exceeded"),
        ):
            verify_wheel_payload("sample", payload, observed)
        with pytest.raises(ValueError, match="installed metadata directory"):
            verify_wheel_payload("sample", payload, observed | {"metadata_root": "other-1.dist-info"})
        with attribute(_dependency_limits, "MAX_TOTAL_ENTRIES", 2, raising=False), _dependency_limits.verification_budget():
            with pytest.raises(ValueError, match=r"verification\.entries.*observed=3, limit=2"):
                verify_wheel_payload("sample", payload, observed)

    def test_repeated_archive_checks_share_a_content_budget(self, metadata_archive) -> None:
        payload, observed = metadata_archive
        with attribute(_dependency_limits, "MAX_TOTAL_CONTENT", 15, raising=False), _dependency_limits.verification_budget():
            verify_wheel_payload("sample", payload, observed)
            with pytest.raises(ValueError, match=r"verification\.content_bytes.*observed=16, limit=15"):
                verify_wheel_payload("sample", payload, observed)

    def test_wheel_limits_retain_small_default_and_allow_bounded_native_payloads(self) -> None:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("engine-1.0.dist-info/METADATA", b"Name: engine\nVersion: 1.0\n")
            archive.writestr("engine-1.0.dist-info/WHEEL", b"Wheel-Version: 1.0\nTag: py3-none-any\n")
            archive.writestr("engine-1.0.dist-info/RECORD", b"")
            archive.writestr("engine.bin", b"x" * (32 * 1024 * 1024))
        payload = stream.getvalue()
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            observed = {"files": {name: hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()}}
        with pytest.raises(ValueError, match=r"engine: wheel\.expanded_bytes limit exceeded .*limit=33554432"):
            verify_wheel_payload("engine", payload, observed)
        verify_wheel_payload("engine", payload, observed, limit=512 * 1024 * 1024)
        with pytest.raises(ValueError, match="bounded byte limit"):
            verify_wheel_payload("engine", payload, observed, limit=512 * 1024 * 1024 + 1)
        observed["files"]["engine.bin"] = "0" * 64
        with pytest.raises(ValueError, match="bytes differ"):
            verify_wheel_payload("engine", payload, observed, limit=512 * 1024 * 1024)
