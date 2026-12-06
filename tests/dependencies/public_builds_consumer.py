"""Native source builds and authenticated receipt regressions, also run installed."""

import base64
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
import zipfile
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, replace
from functools import partial
from importlib.metadata import PathDistribution
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import override
from unittest.mock import Mock, patch

import tomli_w

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research_repo_tools import (
    _dependency_limits,
    _dependency_probe,
    _wheel_archive,
    dependency_build_receipts,
    dependency_builds,
    dependency_graphs,
    dependency_provenance,
    dependency_sources,
)
from research_repo_tools._dependency_limits import NATIVE_INSTALLATION, NATIVE_WHEEL, InstalledLimits
from research_repo_tools._dependency_probe import DistributionSnapshot, distribution_inventory, inspect_distribution, inspect_installation
from research_repo_tools.dependency_artifacts import verify_python_environment
from research_repo_tools.dependency_build_policy import parse_build_policy
from research_repo_tools.dependency_build_receipts import verify_build_receipt
from research_repo_tools.dependency_builds import prepare_dependency_builds
from research_repo_tools.dependency_policy import DependencyProject, load_policy, parse_policy
from research_repo_tools.dependency_provenance import verify_wheel_payload
from research_repo_tools.process import run_safe_command
from tests.fixtures.wheels import fixture_wheel

SOURCE_URL = "https://files.pythonhosted.org/packages/fixture/sample_pkg-1.2.3.tar.gz"
API_URL = "https://pypi.org/pypi/sample-pkg/1.2.3/json"
PAYLOAD = b"native\r\nbytes\xff\x00\n"


def wheel_bytes(tag: str = "py3-none-any") -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("sample_pkg-1.2.3.dist-info/METADATA", "Metadata-Version: 2.4\nName: sample-pkg\nVersion: 1.2.3\n")
        archive.writestr("sample_pkg-1.2.3.dist-info/WHEEL", f"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: {tag}\n")
        archive.writestr("sample_pkg-1.2.3.dist-info/RECORD", "")
        archive.writestr("sample_pkg-1.2.3.data/purelib/sample_pkg.py", b"VALUE = 42\n")
        archive.writestr("_vendor/other-1.0.dist-info/METADATA", b"Name: other\nVersion: 1.0\n")
        archive.writestr("_vendor/other-1.0.dist-info/RECORD", b"vendored record is payload\n")
        archive.writestr("_vendor/assets.data/model.data", PAYLOAD)
        archive.writestr("sample_pkg-1.2.3.data/scripts/native-tool.exe", PAYLOAD)
        archive.writestr("sample_pkg-1.2.3.data/data/share/sample/kernel.json", b'{"argv":["python"]}\n')
    return stream.getvalue()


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


class TestSourceBuilds(unittest.TestCase):
    @override
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="source builds caf\u00e9 "))
        self.root = Path(temporary) / "checkout"
        self.root.mkdir()
        self.store = Path(temporary) / "private store"
        self.enterContext(patch.dict(os.environ, {"RESEARCH_REPO_TOOLS_BUILD_STORE": str(self.store)}))
        self.enterContext(patch.dict(os.environ, {key: value for key, value in os.environ.items() if not key.startswith("UV_")}, clear=True))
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
        backend = (
            "from pathlib import Path\n"
            "def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):\n"
            "    name = 'sample_pkg-1.2.3-py3-none-any.whl'\n"
            "    Path(wheel_directory, name).write_bytes(Path('payload.whl').read_bytes())\n"
            "    return name\n"
        ).encode()
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for name, data in {
                "pyproject.toml": b'[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]\n',
                "backend.py": backend,
                "payload.whl": wheel,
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
            python = build_env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            return python, dict(os.environ), {"installed": {}, "fixture": "stdlib-only PEP 517 backend"}

        with patch.object(dependency_builds, "_build_environment", side_effect=isolated):
            return prepare_dependency_builds(self.root, provider=self.provider)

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
                self.assertEqual(args[index_option + 1], "https://pypi.org/simple")
                # Substitute only registry transport. uv handles export, wheel selection and hash validation.
                args = [*args[:index_option], "--no-index", "--find-links", str(wheelhouse), *args[index_option + 2 :]]
            return run_safe_command(command, args, **kwargs)

        with patch.object(dependency_builds, "run_safe_command", side_effect=local_registry):
            original_manifest = manifest.read_bytes()
            manifest.write_bytes(original_manifest.replace(b"[tool.uv.sources]\n", b'[tool.uv.sources]\nbuild-tool={path="../unapproved"}\n'))
            with self.assertRaisesRegex(ValueError, "release source overrides"):
                prepare_dependency_builds(self.root, provider=self.provider)
            self.assertFalse(self.store.exists())
            manifest.write_bytes(original_manifest)
            artifact.write_bytes(fixture_wheel("build-tool", "1.0", "py3-none-any", module=b"DIFFERENT = True\n"))
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                prepare_dependency_builds(self.root, provider=self.provider)
            self.assertIn("hash", failure.exception.stderr.lower())
            self.assertIn(tool_hash, failure.exception.stderr)
            self.assertFalse(self.store.exists())
            artifact.write_bytes(tool)
            wheels = prepare_dependency_builds(self.root, provider=self.provider)
        self.assertEqual([wheel.read_bytes() for wheel in wheels], [self.wheel])
        self.assertEqual(verify_build_receipt(self.root, "sample-pkg", "1.2.3", self.source).payload, self.wheel)
        receipt = json.loads(next(self.store.glob("*.json")).read_bytes())["payload"]
        self.assertEqual(set(receipt["tools"]["installed"]), {"build-tool"})
        self.assertEqual(lock.read_bytes(), original_lock)

    def test_two_python_projects_use_independent_locks_environments_and_receipts(self) -> None:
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
            self.enterContext(patch.dict(os.environ, {"UV_PYTHON_INSTALL_DIR": store}))
            interpreter, support = "3.14", ">=3.14,<3.15"
        manifest = ui / "pyproject.toml"
        manifest.write_bytes(f'[project]\nname="ui"\nversion="1"\nrequires-python="{support}"\n[tool.uv]\npackage=false\n'.encode())
        run_safe_command("uv", ["sync", "--offline", "--no-config", "--no-python-downloads", "--python", interpreter], cwd=ui)
        command = ["--root", str(self.root), "release", "dependencies"]
        self.enterContext(patch.object(dependency_sources.HttpSourceProvider, "read", side_effect=self.provider.read))
        with redirect_stdout(io.StringIO()), redirect_stderr(errors := io.StringIO()):
            self.assertEqual(main(command), 0, errors.getvalue())

        config = ui / ".venv/pyvenv.cfg"
        original = config.read_bytes()
        fields = [line for line in original.splitlines() if line.partition(b"=")[0].strip() != b"version_info"]
        for claim, diagnostic in (
            (b"3", "expected the Python major and minor"),
            (b"3.14.0.final.1", "invalid final Python version"),
            (b"unknown", "invalid Python version"),
        ):
            with self.subTest(claim=claim), redirect_stdout(io.StringIO()), redirect_stderr(errors := io.StringIO()):
                config.write_bytes(b"\n".join([*fields, b"version_info = " + claim, b""]))
                self.assertNotEqual(main(command), 0)
                self.assertIn(diagnostic, errors.getvalue())
        if store not in (None, ""):
            # The nested lock selects 3.14. A copied environment can still
            # claim the verifier's 3.15 installation as its base.
            verifier_home = Path(getattr(sys, "_base_executable", sys.executable)).resolve().parent
            other_fields = [line for line in original.splitlines() if line.partition(b"=")[0].strip() != b"home"]
            config.write_bytes(b"\n".join([*other_fields, f"home = {verifier_home}".encode(), b""]))
            with redirect_stdout(io.StringIO()), redirect_stderr(errors := io.StringIO()):
                self.assertNotEqual(main(command), 0)
                self.assertIn("nested environment and managed base Python differ", errors.getvalue())
        config.write_bytes(original)
        check_lock = dependency_provenance._check_lock

        def change_configuration(root, **kwargs):
            check_lock(root, **kwargs)
            if root.samefile(ui):
                config.write_bytes(original + b"\n")

        try:
            with (
                patch.object(dependency_provenance, "_check_lock", change_configuration),
                redirect_stdout(io.StringIO()),
                redirect_stderr(errors := io.StringIO()),
            ):
                self.assertNotEqual(main(command), 0)
            self.assertIn("dependency inputs changed", errors.getvalue())
        finally:
            config.write_bytes(original)
        python = ui / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        version = run_safe_command(str(python), ["-I", "-S", "-c", "import sys; print('.'.join(map(str, sys.version_info)))"]).stdout.strip()
        config.write_bytes(b"\n".join([*fields, f"version_info = {version}".encode(), b""]))
        try:
            with redirect_stdout(io.StringIO()), redirect_stderr(errors := io.StringIO()):
                self.assertEqual(main(command), 0, errors.getvalue())
        finally:
            config.write_bytes(original)

        # Put the same source-only package in the second lock and environment.
        # Even an identical nested policy cannot authorize the root's receipt.
        (ui / "dependency-sources.toml").write_bytes(policy.read_bytes())
        manifest.write_bytes((self.root / "pyproject.toml").read_bytes().replace(b">=3.15", support.encode()))
        (ui / "uv.lock").write_bytes(root_lock.read_bytes().replace(b">=3.15", support.encode()))
        run_safe_command("uv", ["pip", "install", "--python", str(python), "--no-index", "--find-links", str(wheel.parent), "sample-pkg==1.2.3"], cwd=ui)
        with redirect_stdout(io.StringIO()), redirect_stderr(errors := io.StringIO()):
            self.assertNotEqual(main(command), 0)
        self.assertIn("python:tooling/ui: sample-pkg:", errors.getvalue())
        self.assertIn("configured sdist build receipt", errors.getvalue())

    def test_signing_store_rejects_checkout_aliases_in_both_directions(self) -> None:
        root = self.root.resolve()
        alias = root.with_name(root.name.upper())
        native = alias.exists()
        if native:
            self.assertTrue(alias.samefile(root))
        else:
            alias.mkdir()
        samefile = Path.samefile

        def identity(path, other):
            return (path == alias and Path(other) == root) or (path == root and Path(other) == alias) or samefile(path, other)

        before = {path.name: path.read_bytes() for path in root.iterdir()}
        with (
            nullcontext() if native else patch.object(Path, "samefile", identity),
            patch.object(dependency_build_receipts, "_key", side_effect=AssertionError("signing store must not be opened")),
        ):
            for checkout, store in ((root, alias / "private store"), (root / "nested checkout", alias)):
                with self.subTest(checkout=checkout, store=store), self.assertRaisesRegex(ValueError, "separate from the checkout"):
                    verify_build_receipt(checkout, "sample-pkg", "1.2.3", self.source, directory=store)
        self.assertFalse((alias / "private store").exists())
        self.assertEqual({path.name: path.read_bytes() for path in root.iterdir()}, before)

    def test_real_sdist_build_install_and_tampering_fail_closed(self) -> None:
        wheels = self.build()
        self.assertEqual([path.name for path in wheels], ["sample_pkg-1.2.3-py3-none-any.whl"])
        receipt = verify_build_receipt(self.root, "sample-pkg", "1.2.3", self.source)
        self.assertEqual(receipt.payload, self.wheel)
        scripts = self.root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
        self.assertEqual((scripts / "native-tool.exe").read_bytes(), PAYLOAD)
        self.assertEqual((scripts.parent / "share/sample/kernel.json").read_bytes(), b'{"argv":["python"]}\n')
        verify_python_environment(self.graph)
        site = self.root / ".venv/Lib/site-packages" if os.name == "nt" else next((self.root / ".venv/lib").glob("python*/site-packages"))
        # Model installer bookkeeping taking the live tree over the exact wheel ceiling.
        (site / "sample_pkg-1.2.3.dist-info/uv_cache.json").write_bytes(b" " * len(receipt.payload) + b"{}")
        with (
            patch.object(dependency_build_receipts, "MAX_WHEEL_BYTES", len(receipt.payload)),
            patch.object(dependency_build_receipts, "verify_build_receipt", return_value=receipt),
        ):
            verify_python_environment(self.graph)
        (scripts / "native-tool.exe").write_bytes(PAYLOAD.replace(b"\r\n", b"\n"))
        with self.assertRaisesRegex(ValueError, "installed script differs"):
            verify_python_environment(self.graph)
        (scripts / "native-tool.exe").write_bytes(PAYLOAD)
        data = scripts.parent / "share/sample/kernel.json"
        data.write_bytes(b'{"argv":["untrusted"]}\n')
        with self.assertRaisesRegex(ValueError, "differs"):
            verify_python_environment(self.graph)
        data.write_bytes(b'{"argv":["python"]}\n')
        resource = site / "_vendor/assets.data/model.data"
        self.assertEqual(resource.read_bytes(), PAYLOAD)
        resource.write_bytes(PAYLOAD[::-1])
        with self.assertRaisesRegex(ValueError, "bytes differ"):
            verify_python_environment(self.graph)
        resource.write_bytes(PAYLOAD)
        vendored = site / "_vendor/other-1.0.dist-info/RECORD"
        vendored.write_bytes(b"changed vendored payload\n")
        with self.assertRaisesRegex(ValueError, "bytes differ"):
            verify_python_environment(self.graph)
        vendored.write_bytes(b"vendored record is payload\n")
        wheels[0].write_bytes(b"untrusted wheel")
        with self.assertRaisesRegex(ValueError, "differs from authenticated receipt"):
            verify_build_receipt(self.root, "sample-pkg", "1.2.3", self.source)

    def test_receipt_authentication_and_live_inputs_are_required(self) -> None:
        self.build()
        path = next(self.store.glob("*.json"))
        original = path.read_bytes()
        receipt = json.loads(original)
        receipt["payload"]["tools"] = {"forged": True}
        path.write_text(json.dumps(receipt), encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ValueError, "authentication failed"):
            verify_python_environment(self.graph)
        path.write_bytes(original)
        for filename in ("pyproject.toml", "uv.lock", "dependency-sources.toml"):
            with self.subTest(input=filename):
                target = self.root / filename
                saved = target.read_bytes()
                target.write_bytes(saved + b"\n# changed\n")
                with self.assertRaisesRegex(ValueError, "stale"):
                    verify_build_receipt(self.root, "sample-pkg", "1.2.3", self.source)
                target.write_bytes(saved)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            verify_python_environment(self.graph)

    def test_foreign_build_cannot_replace_an_existing_receipt(self) -> None:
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
            with self.subTest(wheel=candidate.name), self.assertRaisesRegex(ValueError, diagnostic):
                _publish_build_receipt(self.root, "sample-pkg", "1.2.3", record, candidate, build_log=log)
            self.assertEqual(path.read_bytes(), original)
        self.assertEqual(verify_build_receipt(self.root, "sample-pkg", "1.2.3", self.source).wheel, wheel)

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
            patch.object(dependency_sources, "HttpSourceProvider", return_value=self.provider),
            patch.object(
                dependency_provenance, "inspect_selected_installations", side_effect=partial(_dependency_probe.inspect_selected_installations, paths=(site,))
            ),
            patch.object(dependency_provenance.sysconfig, "get_path", return_value=str(scripts)),
            patch.object(dependency_provenance, "_check_lock"),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            arguments = ["--root", str(self.root), "release", "dependencies", "--progress", "none"]
            self.assertEqual(cli.main(arguments), 0, errors.getvalue())
            self.assertIn("Verified 1 published", output.getvalue())
            (site / "sample_pkg.py").write_bytes(b"VALUE = 41\n")
            self.assertEqual(cli.main(arguments), 1)
            self.assertIn("runtime bytes differ", errors.getvalue())
            (site / "sample_pkg.py").write_bytes(b"VALUE = 42\n")
            next(self.store.glob("*.json")).unlink()
            self.assertEqual(cli.main(arguments), 1)
            self.assertIn("source-build evidence is missing", errors.getvalue())

    def test_source_without_locked_size_must_match_registry_before_building(self) -> None:
        lock = self.root / "uv.lock"
        original = lock.read_bytes()
        digest = str(self.source["hash"]).encode()
        self.assertIn(digest, original)
        lock.write_bytes(original.replace(f"size={self.source['size']},".encode(), b"").replace(digest, b"sha256:" + b"0" * 64))
        with (
            patch.object(dependency_sources, "HttpSourceProvider", return_value=self.provider),
            self.assertRaisesRegex(ValueError, "locked source archive differs"),
        ):
            dependency_builds.locked_sdist(self.graph, "sample-pkg")

    def test_runtime_bundle_exports_verified_native_wheel_without_signing_key(self) -> None:
        from contextlib import redirect_stderr

        from research_repo_tools import cli, runtime_policy_build
        from research_repo_tools.runtime_policy import runtime_requirements, verify_runtime
        from research_repo_tools.runtime_policy_build import record_runtime_policy

        self.build()
        destination = self.root.parent / "runtime bundle"
        with patch.object(runtime_policy_build, "_check_lock"):
            policy = record_runtime_policy(self.root, destination, provider=self.provider)
        self.assertEqual(verify_runtime(policy, environment=self.root / ".venv", artifacts=destination), ("sample-pkg",))
        self.assertNotIn("key", {path.name for path in destination.iterdir()})
        self.assertNotIn(str(self.store).encode(), policy.payload)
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
            with self.subTest(target=target.name), redirect_stderr(io.StringIO()) as error:
                self.assertEqual(cli.main([*args, str(target)]), 1)
                self.assertIn("duplicate target paths", error.getvalue())
                self.assertEqual({path: path.read_bytes() for path in destination.iterdir()}, retained)
        output = destination / "exported.txt"
        self.assertEqual(cli.main([*args, str(output)]), 0)
        self.assertEqual(output.read_bytes(), runtime_requirements(policy))
        receipt = next(self.store.glob("*.json"))
        receipt.unlink()
        # The already approved portable bundle needs no machine-local key, but
        # a new recording cannot substitute wheel/version equality for evidence.
        self.assertEqual(len(verify_runtime(policy, environment=self.root / ".venv", artifacts=destination)), 1)
        retained = next(destination.glob("*.receipt.json"))
        retained_bytes = retained.read_bytes()
        retained.unlink()
        with self.assertRaisesRegex(ValueError, "regular file"):
            verify_runtime(policy, environment=self.root / ".venv", artifacts=destination)
        retained.write_bytes(retained_bytes + b" ")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            verify_runtime(policy, environment=self.root / ".venv", artifacts=destination)
        retained.write_bytes(retained_bytes)
        with patch.object(runtime_policy_build, "_check_lock"), self.assertRaisesRegex(ValueError, "missing"):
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

        python = self.root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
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
        with patch.object(runtime_policy_build, "_check_lock"), patch.object(self.provider, "read", side_effect=read):
            policy = runtime_policy_build.record_runtime_policy(self.root, bundle, provider=self.provider, consumer=True)
        packages = {item["name"]: item for item in json.loads(policy.payload)["packages"]}
        self.assertEqual(set(packages), {"research-repo-tools", "sample-pkg"})
        native = packages["sample-pkg"]
        self.assertEqual(native["provenance"]["source"]["sha256"], hashlib.sha256(self.provider.source).hexdigest())
        self.assertEqual(native["sha256"], hashlib.sha256(self.wheel).hexdigest())
        receiving = self.root.parent / "receiver"
        runtime_policy_build.install_runtime(policy, receiving, artifacts=bundle)
        self.assertEqual(verify_runtime(policy, environment=receiving, artifacts=bundle), ("research-repo-tools", "sample-pkg"))
        (bundle / native["filename"]).write_bytes(b"substituted wheel")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            runtime_policy_build.install_runtime(policy, self.root.parent / "rejected", artifacts=bundle)
        self.assertFalse((self.root.parent / "rejected").exists())
        supplier_wheel = wheelhouse / "research_repo_tools-1.0-py3-none-any.whl"
        run_safe_command("uv", ["pip", "install", "--offline", "--no-config", "--no-deps", "--reinstall", "--python", str(python), str(supplier_wheel)])
        untrusted_bundle = self.root.parent / "direct-url-bundle"
        with patch.object(runtime_policy_build, "_check_lock"), self.assertRaisesRegex(ValueError, "requires registry-installed distributions"):
            runtime_policy_build.record_runtime_policy(self.root, untrusted_bundle, provider=self.provider, consumer=True)
        self.assertFalse(untrusted_bundle.exists())
        (self.root / "dependency-sources.toml").write_bytes(b'schema=1\n[projects.nested]\necosystem="python"\ndirectory="nested"\n')
        with self.assertRaisesRegex(ValueError, "requires the declared root Python project"):
            runtime_policy_build.record_runtime_policy(self.root, untrusted_bundle, provider=self.provider, consumer=True)
        self.assertFalse(untrusted_bundle.exists())

    def test_runtime_bundle_rejects_stale_native_build_evidence(self) -> None:
        from research_repo_tools import runtime_policy_build
        from research_repo_tools.runtime_policy_build import record_runtime_policy

        self.build()
        with (self.root / "pyproject.toml").open("ab") as stream:
            stream.write(b"\n# changed build inputs\n")
        with patch.object(runtime_policy_build, "_check_lock"), self.assertRaisesRegex(ValueError, "stale"):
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

        with patch.object(runtime_policy_build, "_check_lock"), patch.object(runtime_policy_build, "read_regular", side_effect=changed_copy):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                runtime_policy_build.record_runtime_policy(self.root, destination, provider=self.provider)
        self.assertFalse(destination.exists())

    def test_bad_source_hash_never_installs_or_issues_receipt(self) -> None:
        self.provider.source += b"tampered"
        with patch.object(dependency_builds, "_build_environment") as build, self.assertRaisesRegex(ValueError, "differs|missing"):
            prepare_dependency_builds(self.root, provider=self.provider)
        build.assert_not_called()
        self.assertFalse(self.store.exists())
        self.assertFalse((self.root / ".venv").exists())

    def test_receipt_store_cannot_overlap_checkout_or_be_relative(self) -> None:
        for path in (Path("relative"), self.root, self.root / "store", self.root.parent):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "absolute|separate"):
                dependency_build_receipts.build_store(self.root, path)


class TestBuildPolicy(unittest.TestCase):
    def test_source_build_ownership_for_nested_python_projects(self) -> None:
        ui = {"ecosystem": "python", "directory": "tooling/ui"}
        docs = {"ecosystem": "python", "directory": "docs"}
        builds = {"packages": ["sample-pkg"], "group": "build"}
        nested = {"schema": 1, "projects": {"ui": ui, "docs": docs}}
        self.assertIsNone(parse_policy(nested).source_builds)
        with self.assertRaisesRegex(ValueError, "require a declared root Python project"):
            parse_policy(nested | {"source-builds": builds})
        for projects in ({"ui": ui}, {"python": {"ecosystem": "python"}, "ui": ui, "docs": docs}):
            with self.subTest(projects=projects):
                policy = parse_policy({"schema": 1, "projects": projects, "source-builds": builds})
                self.assertEqual(policy.source_builds, parse_build_policy(builds))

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
            lookup = nullcontext() if os.name == "nt" else patch.object(dist, "locate_file", side_effect=lambda path: site / str(path).replace("\\", "/"))
            with lookup, patch.object(_dependency_probe, "os", SimpleNamespace(vars(os), sep="\\")):
                snapshot = DistributionSnapshot(dist)
            self.assertEqual(tuple(map(str, snapshot.records)), ("sample/resource.bin", "sample-1.0.dist-info/METADATA"))
            observed = inspect_distribution(snapshot)["files"]
            assert isinstance(observed, dict)
            self.assertEqual(observed["sample/resource.bin"], hashlib.sha256(PAYLOAD).hexdigest())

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
            self.assertTrue(actual.samefile(differently_cased))

            # Model GetFinalPathNameByHandle on a case-insensitive volume.
            with patch.object(Path, "resolve", return_value=actual):
                self.assertEqual(
                    _dependency_probe._windows_record_spelling(site, site, declared, _dependency_probe._link_spellings), PurePosixPath("sample/resource.bin")
                )
                different = site / "other"
                different.write_bytes(PAYLOAD)
                lstat = Path.lstat
                with patch.object(Path, "lstat", lambda path: lstat(different if str(path) == str(differently_cased) else path)):
                    self.assertEqual(_dependency_probe._windows_record_spelling(site, site, declared, _dependency_probe._link_spellings), declared)

            if os.name == "nt" and {p.name for p in package.iterdir()} == {"resource.bin"}:
                info = site / "sample-1.dist-info"
                info.mkdir()
                (info / "METADATA").write_bytes(b"Name: sample\nVersion: 1\n")
                (info / "RECORD").write_bytes(b"sample/RESOURCE.BIN,,\n")
                files = inspect_installation("sample", paths=(site,), limit=InstalledLimits(3, 4096))["files"]
                assert isinstance(files, dict)
                self.assertEqual(set(files), {"sample/resource.bin", "sample-1.dist-info/METADATA", "sample-1.dist-info/RECORD"})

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
                    self.skipTest("Windows symlink privilege unavailable")
                raise
            declared = PurePosixPath("sample/RESOURCE.BIN")
            # On a case-sensitive host, model the native lookup of this one alias.
            declared_path = site / declared
            lstat, is_link = Path.lstat, Path.is_symlink
            with (
                patch.object(Path, "is_symlink", lambda path: is_link(link if str(path) == str(declared_path) else path)),
                patch.object(Path, "lstat", lambda path: lstat(link if str(path) == str(declared_path) else path)),
            ):
                result = _dependency_probe._windows_record_spelling(site, site, declared, _dependency_probe._link_spellings)
            self.assertEqual(result, PurePosixPath("sample/resource.bin"))
            self.assertEqual((site / result).resolve(strict=True), cached)

    def test_invalid_record_rows_fail_before_file_observation(self) -> None:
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
                with self.subTest(row=row):
                    (info / "RECORD").write_bytes(row)
                    with self.assertRaisesRegex(ValueError, "sample: invalid installed RECORD"):
                        distribution_inventory((site,))

            (info / "RECORD").write_bytes(b"sample\x00.py,,\n")
            with self.assertRaisesRegex(ValueError, "sample: installed RECORD contains an unsafe path"):
                distribution_inventory((site,))

            for recorded in (b"", b"sha256=" + base64.urlsafe_b64encode(hashlib.sha256(b"old").digest()).rstrip(b"=")):
                (info / "RECORD").write_bytes(b"sample.py," + recorded + b",3\n")
                files = inspect_installation("sample", paths=(site,))["files"]
                assert isinstance(files, dict)
                self.assertEqual(files["sample.py"], hashlib.sha256(PAYLOAD).hexdigest())

    def test_metadata_and_record_are_read_from_the_selected_regular_file(self) -> None:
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
                    self.subTest(selected=selected),
                    patch.object(os, "open", side_effect=changed),
                    self.assertRaisesRegex(ValueError, "changed before reading"),
                ):
                    distribution_inventory((site,))

    def test_file_backed_metadata_is_rejected_before_reading(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary)
            (site / "sample.egg-info").write_bytes(b"Name: sample\nVersion: 1\n")
            with self.assertRaisesRegex(ValueError, r"sample\.egg-info: installed metadata requires a directory"):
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
                patch.object(Path, "is_junction", lambda path: path == nested),
                self.assertRaisesRegex(ValueError, "sample: .*package directories: sample/nested"),
            ):
                inspect_distribution(snapshot)
            scandir = os.scandir

            def deny_nested(path):
                if path == nested or path == str(nested):
                    raise PermissionError("unreadable nested package directory")
                return scandir(path)

            with patch.object(os, "scandir", deny_nested), self.assertRaisesRegex(PermissionError, "unreadable nested"):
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
                patch.object(Path, "stat", dangling_stat),
                patch.object(Path, "is_symlink", lambda path: path == dangling or original_is_link(path)),
                self.assertRaisesRegex(ValueError, "sample: installed package requires a regular file: sample/unrecorded"),
            ):
                inspect_distribution(snapshot)

    def test_wheel_checks_original_member_names_before_zipfile_normalizes_them(self) -> None:
        for spelling in ("sample/resource\x00suffix", "sample\\resource"):
            with self.subTest(spelling=spelling):
                buffer = io.BytesIO()
                with zipfile.ZipFile(buffer, "w") as archive:
                    for name in ("METADATA", "WHEEL", "RECORD"):
                        archive.writestr("sample-1.dist-info/" + name, b"metadata")
                    member = zipfile.ZipInfo()
                    member.filename = spelling
                    archive.writestr(member, PAYLOAD)
                with zipfile.ZipFile(buffer) as archive:
                    self.assertEqual(archive.infolist()[-1].orig_filename, spelling)
                    files = {member.filename: hashlib.sha256(archive.read(member)).hexdigest() for member in archive.infolist()}
                with self.assertRaisesRegex(ValueError, "archive path"):
                    verify_wheel_payload("sample", buffer.getvalue(), {"files": files})

    def test_environment_inventory_is_linear_and_rechecks_live_identities(self) -> None:
        for damage in (None, "duplicate", "added", "removed", "changed", "unclaimed"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as temporary:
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
                    (site / metadata).mkdir()
                    contents = {
                        f"{name}.py": b'raise RuntimeError("must never import consumer code")\r\n',
                        f"{metadata}/METADATA": f"Name: {name}\nVersion: 1.0\n".encode(),
                        f"{metadata}/WHEEL": b"Wheel-Version: 1.0\nTag: py3-none-any\n",
                    }
                    record = f"{metadata}/RECORD"
                    contents[record] = "".join(f"{path},,\n" for path in (*contents, record)).encode()
                    for path, data in contents.items():
                        (site / path).write_bytes(data)
                    expected[name] = {path: hashlib.sha256(data).hexdigest() for path, data in contents.items()}
                    buffer = io.BytesIO()
                    with zipfile.ZipFile(buffer, "w") as archive:
                        for path, data in contents.items():
                            archive.writestr(path, data)
                    wheels[name] = buffer.getvalue()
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
                    self.assertEqual(observations[0]["files"], expected[name])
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
                    patch.object(_dependency_probe, "_open_regular", counted_open),
                    patch.object(dependency_provenance, "_published_wheel", side_effect=published),
                ):
                    if damage is None:
                        verify_python_environment(graph)
                        self.assertTrue(metadata_reads)
                        self.assertLessEqual(len(metadata_reads), 8 * len(packages), "metadata reads must scale with packages, not packages squared")
                    else:
                        with self.assertRaisesRegex(ValueError, "duplicate installed identities|changed during verification"):
                            verify_python_environment(graph)
                self.assertEqual(verified, packages)

    def test_parsed_distribution_owns_metadata_and_requires_a_fresh_observation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            site = Path(temporary)
            metadata = site / "sample-1.0.dist-info"
            metadata.mkdir()
            identity = metadata / "METADATA"
            identity.write_bytes(b"Name: Sample_Pkg\nVersion: 1.0\n")
            (metadata / "RECORD").write_bytes(b"sample-1.0.dist-info/METADATA,,\nsample-1.0.dist-info/RECORD,,\n")
            parsed = distribution_inventory((site,))["sample-pkg"]
            self.assertEqual((parsed.name, parsed.version), ("sample-pkg", "1.0"))
            self.assertIsInstance(parsed.records, tuple)
            with self.assertRaises(FrozenInstanceError):
                setattr(parsed, "name", "unrelated")
            original = inspect_distribution(parsed)
            identity.write_bytes(b"Name: Sample_Pkg\nVersion: 2.0\n")
            self.assertEqual(parsed.version, "1.0")
            fresh = distribution_inventory((site,))["sample-pkg"]
            self.assertEqual(fresh.version, "2.0")
            self.assertNotEqual(inspect_distribution(fresh), original)
            for invalid in (b"Name: sample\n", b"Name: ../unsafe\nVersion: 1.0\n", b"Name: sample\nVersion: 1\nVersion: 2\n"):
                identity.write_bytes(invalid)
                with self.assertRaisesRegex(ValueError, "requires a package name and version"):
                    distribution_inventory((site,))
            identity.write_bytes(b"Name: sample\nVersion: 1.0\n")
            unsafe = site / "outside.py"
            unsafe.write_bytes(b"untrusted bytes\n")
            # importlib.metadata omits nonexistent RECORD targets. Retain an
            # existing absolute target so the parser actually sees the defect.
            (metadata / "RECORD").write_bytes(f"{unsafe.as_posix()},,\n".encode())
            with self.assertRaisesRegex(ValueError, "unsafe path"):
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
                        self.assertGreaterEqual(size, 0)
                        self.assertLessEqual(size, 4 * 1024 * 1024, "small files must not reserve the whole package allowance")
                        reads.append((path.name, size))
                        return stream.read(size)

                    proxy = Mock(wraps=stream)
                    proxy.read.side_effect = read
                    yield proxy

            expected = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
            total = sum(map(len, contents.values()))
            with patch.object(_dependency_probe, "_open_regular", bounded_open):
                self.assertEqual(inspect_installation("sample", paths=(site,), limit=512 * 1024 * 1024)["files"], expected)
                self.assertEqual(inspect_installation("sample", paths=(site,), limit=total)["files"], expected)
                with self.assertRaisesRegex(ValueError, rf"sample: installed\.bytes limit exceeded \(observed={total}, limit={total - 1}\)"):
                    inspect_installation("sample", paths=(site,), limit=total - 1)
            payload_reads = [size for name, size in reads if name == "sample.bin"]
            self.assertTrue(payload_reads)
            self.assertLess(max(payload_reads), len(contents["sample.bin"]))
            changed = contents["sample.bin"][:-1] + b"!"
            (site / "sample.bin").write_bytes(changed)
            hashes = inspect_installation("sample", paths=(site,))["files"]
            assert isinstance(hashes, dict)
            self.assertEqual(hashes["sample.bin"], hashlib.sha256(changed).hexdigest())

    def test_build_environment_preserves_native_compiler_discovery_and_isolates_configuration(self) -> None:
        for discovery_key in ("ProgramFiles", "PROGRAMFILES", "ProgramFiles(x86)", "PROGRAMFILES(X86)", "ProgramData", "PROGRAMDATA"):
            with self.subTest(key=discovery_key), tempfile.TemporaryDirectory() as directory:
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
                    patch.dict(os.environ, inherited, clear=True),
                    patch.object(dependency_builds, "run_safe_command") as run,
                    patch.object(dependency_builds, "_tool_inventory", return_value={}),
                ):
                    run.return_value.stdout = "# locked build requirements\n"
                    _, environment, _ = dependency_builds._build_environment(root, root, policy, uv)
                self.assertEqual({key.upper(): value for key, value in environment.items()}[discovery_key.upper()], r"C:\Native toolchain")
                self.assertEqual(environment["PATH"], "native-path")
                self.assertEqual(environment["HOME"], str(root / "home"))
                self.assertNotIn("PYTHONPATH", environment)
                self.assertNotIn("UV_INDEX_URL", environment)
                for call in run.call_args_list:
                    self.assertEqual(call.kwargs["env"], environment)

    def test_source_build_selection_is_explicit_and_strict(self) -> None:
        policy = parse_build_policy({"packages": ["sample-pkg"], "group": "build"})
        self.assertEqual(policy.packages if policy else None, ("sample-pkg",))
        for data in (
            {},
            {"packages": []},
            {"packages": ["sample-pkg", "sample-pkg"], "group": "build"},
            {"packages": ["Sample_Pkg"], "group": "build"},
            {"packages": ["sample-pkg"], "group": "../build"},
            {"packages": ["sample-pkg"], "group": "build", "trust-local": True},
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                parse_build_policy(data)

    def test_published_wheel_defaults_do_not_accept_relocation(self) -> None:
        payload = wheel_bytes()
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            files = {name: hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()}
        with self.assertRaisesRegex(ValueError, "relocation"):
            verify_wheel_payload("sample-pkg", payload, {"files": files})

    def test_external_inputs_require_pinned_portable_paths(self) -> None:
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
        self.assertEqual(policy.external[0].member, "native.exe")
        for changes in (
            {"url": "http://github.com/example/tool/releases/download/v1/tool.zip"},
            {"url": "https://example.com/tool.zip"},
            {"sha256": "latest"},
            {"member": "../native.exe"},
            {"wheel-member": "C:\\native.exe"},
            {"package": "unselected"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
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
            self.assertIn("shared/first.py", observed["files"])
            self.assertNotIn("shared/second.py", observed["files"])
            self.assertEqual(inspect_installation("first", paths=(site,), limit=512 * 1024 * 1024, shared_files=shared), observed)
            with self.assertRaisesRegex(ValueError, "first: .*at most 512 MiB"):
                inspect_installation("first", paths=(site,), limit=512 * 1024 * 1024 + 1)
            (site / "shared/unrecorded.py").write_bytes(b"raise RuntimeError('untrusted')\n")
            files = inspect_installation("first", paths=(site,), shared_files=shared)["files"]
            assert isinstance(files, dict)
            self.assertIn("shared/unrecorded.py", files)
            with self.assertRaisesRegex(ValueError, r"installed\.bytes limit exceeded \(observed=9, limit=8\)"):
                inspect_installation("first", paths=(site,), limit=8, shared_files=shared)

    def test_zip64_and_directory_limits_precede_zip_index_allocation(self) -> None:
        files = {"pkg-1.dist-info/METADATA": b"metadata", "pkg-1.dist-info/WHEEL": b"wheel", "pkg-1.dist-info/RECORD": b""}
        observed = {"files": {path: hashlib.sha256(data).hexdigest() for path, data in files.items()}}
        for zip64 in (False, True):
            buffer = io.BytesIO()
            with patch.object(zipfile, "ZIP_FILECOUNT_LIMIT", 2 if zip64 else 65535), zipfile.ZipFile(buffer, "w") as archive:
                archive.comment = b"fixture"
                for path, data in files.items():
                    archive.writestr(path, data)
            data = buffer.getvalue()
            self.assertEqual(b"PK\x06\x07" in data, zip64)
            end = data.rindex(b"PK\x05\x06")
            length, offset = struct.unpack_from("<II", data, end + 12)
            directory = data.index(b"PK\x01\x02")
            if zip64:
                length = data.index(b"PK\x06\x06") - directory
            else:
                self.assertEqual(offset, directory)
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

                    with patch.object(stream, "read", side_effect=short_read), self.assertRaisesRegex(ValueError, f"pkg: {expected_error}"):
                        _wheel_archive.preflight("pkg", stream, limits, float("inf"))
            with self.assertRaisesRegex(ValueError, "ZIP64 end record|inconsistent ZIP central directory"):
                verify(b"#!/usr/bin/env python3\n" + data, limits)
            with self.assertRaisesRegex(ValueError, "CRC-32"):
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
                with self.subTest(zip64=zip64, diagnostic=diagnostic), patch.object(zipfile, "ZipFile", side_effect=AssertionError("allocated ZIP index")):
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        verify(payload, bounds)

    def test_wheel_rejects_nonregular_members_before_hashing(self) -> None:
        for name, mode, content, error in (
            ("link", 0o120777, b"unused", "cannot contain symlinks"),
            ("pipe", 0o010644, b"", "unsupported file type"),
            ("dir/", 0o040755, b"unexpected", "nonempty directory"),
        ):
            buffer = io.BytesIO()
            with self.subTest(name=name), zipfile.ZipFile(buffer, "w") as archive:
                member = zipfile.ZipInfo(name)
                member.create_system = 3
                member.external_attr = mode << 16
                archive.writestr(member, content)
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, error):
                verify_wheel_payload("sample", buffer.getvalue(), {"files": {}})

    def test_member_stream_must_match_its_declared_length(self) -> None:
        member = zipfile.ZipInfo("sample.txt")
        member.file_size = 3
        for content in (b"ab", b"abcd"):
            with self.subTest(content=content):
                archive = Mock(spec=zipfile.ZipFile)
                archive.open.return_value = io.BytesIO(content)
                with self.assertRaisesRegex(ValueError, "expanded wheel member differs from its declared size"):
                    _wheel_archive.member_digest("sample", archive, member, NATIVE_WHEEL, 0, float("inf"))

    def test_empty_member_must_finish_its_final_read_within_the_deadline(self) -> None:
        with zipfile.ZipFile(io.BytesIO(), "w") as archive:
            archive.writestr("sample.dist-info/RECORD", b"")
            member = archive.getinfo("sample.dist-info/RECORD")
            for finish in (1, 3):
                with self.subTest(finish=finish), patch.object(_wheel_archive.time, "monotonic", side_effect=[0, finish]):
                    if finish == 1:
                        self.assertEqual(_wheel_archive.member_digest("sample", archive, member, NATIVE_WHEEL, 0, 2), hashlib.sha256(b"").hexdigest())
                    else:
                        with self.assertRaisesRegex(ValueError, "wheel verification exceeded"):
                            _wheel_archive.member_digest("sample", archive, member, NATIVE_WHEEL, 0, 2)

    def test_member_hashing_bounds_all_reads_and_rechecks_relocated_data(self) -> None:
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
                self.assertGreater(size, 0)
                self.assertLessEqual(size, 97)
                return original(source, size)

            limits = replace(NATIVE_WHEEL, expanded_bytes=2 * len(data) + 8, member_bytes=len(data))

            def verify(bounds):
                dependency_provenance._verify_wheel_stream("sample", buffer, observed, limits=bounds, scripts=root / "bin", relocated_checks=checks)

            with patch.object(_wheel_archive, "CHUNK_BYTES", 97), patch.object(zipfile.ZipExtFile, "read", bounded):
                verify(limits)
                for bounds, diagnostic in (
                    (replace(limits, member_bytes=len(data) - 1), "wheel.member_bytes"),
                    (replace(limits, expanded_bytes=limits.expanded_bytes - 1), "wheel.expanded_bytes"),
                ):
                    with self.assertRaisesRegex(ValueError, diagnostic):
                        verify(bounds)
            buffer.close()
            (check,) = checks
            with patch.object(dependency_provenance.time, "monotonic", return_value=10**12):
                check()
            alternate = root / "alternate"
            alternate.mkdir()
            (alternate / "asset.bin").write_bytes(data)
            for parents in ([alternate], [root.resolve(), alternate]):
                with (
                    self.subTest(parents=parents),
                    patch.object(Path, "resolve", side_effect=parents),
                    self.assertRaisesRegex(ValueError, "differs from the authenticated wheel"),
                ):
                    check()
            (root / "asset.bin").write_bytes(data[:-1] + b"!")
            with self.assertRaisesRegex(ValueError, "differs from the authenticated wheel"):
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
                patch.object(os, "read", side_effect=delayed_read) as observed,
                patch.object(dependency_provenance.time, "monotonic", side_effect=lambda: now),
                self.assertRaisesRegex(ValueError, "sample: wheel verification exceeded"),
            ):
                destination.verify(len(data), hashlib.sha256(data).hexdigest(), deadline=11.0)
            observed.assert_called_once()

    def test_record_and_inventory_budgets_count_ignored_rows_and_live_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            info = root / "sample-1.dist-info"
            info.mkdir()
            (info / "METADATA").write_bytes(b"Name: sample\nVersion: 1\n")
            (root / "a,b").write_bytes(PAYLOAD)
            record = b'"a,b",,\r\nignored.pyc,,\r\n'
            (info / "RECORD").write_bytes(record)
            with patch.object(_dependency_probe, "MAX_RECORD_BYTES", len(record) - 1), self.assertRaisesRegex(ValueError, "sample: installed.record_bytes"):
                distribution_inventory((root,))
            with patch.object(_dependency_probe, "MAX_RECORD_ROWS", 1), self.assertRaisesRegex(ValueError, "installed.record_rows.*observed=2, limit=1"):
                distribution_inventory((root,))
            with patch.object(_dependency_probe, "MAX_RECORD_ROW_BYTES", 4), self.assertRaisesRegex(ValueError, "installed.record_row_bytes"):
                distribution_inventory((root,))
            with _dependency_limits.verification_budget(), patch.object(_dependency_limits, "MAX_TOTAL_RECORDS", 3):
                snapshot = distribution_inventory((root,))["sample"]
                with self.assertRaisesRegex(ValueError, "verification.inventory_entries.*observed=4, limit=3"):
                    distribution_inventory((root,))
            files = inspect_distribution(snapshot, limit=NATIVE_INSTALLATION)["files"]
            self.assertEqual(
                files,
                {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in ("a,b", "sample-1.dist-info/METADATA", "sample-1.dist-info/RECORD")},
            )
            with self.assertRaisesRegex(ValueError, "installed.files.*observed=1, limit=0"):
                inspect_distribution(snapshot, limit=InstalledLimits(0, len(PAYLOAD)))

    def test_archive_destinations_and_metadata_precede_inflation(self) -> None:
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
                    self.subTest(path=path),
                    patch.object(dependency_provenance, "member_digest", side_effect=AssertionError("inflated before preflight")),
                    self.assertRaisesRegex(ValueError, diagnostic),
                ):
                    verify_wheel_payload("sample", buffer.getvalue(), observed, scripts=prefix / "bin")

    def test_metadata_identity_and_directory_work_are_bounded_before_inflation(self) -> None:
        contents = {"sample-1.dist-info/METADATA": b"meta", "sample-1.dist-info/WHEEL": b"tags", "sample-1.dist-info/RECORD": b""}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, content in contents.items():
                archive.writestr(name, content)
        observed = {"files": {path: hashlib.sha256(content).hexdigest() for path, content in contents.items()}}
        with (
            patch.object(dependency_provenance, "ARCHIVE_SECONDS", 0),
            patch.object(zipfile, "ZipFile", side_effect=AssertionError("expired verification allocated the ZIP index")),
            self.assertRaisesRegex(ValueError, "wheel verification exceeded"),
        ):
            verify_wheel_payload("sample", buffer.getvalue(), observed)
        with self.assertRaisesRegex(ValueError, "installed metadata directory"):
            verify_wheel_payload("sample", buffer.getvalue(), observed | {"metadata_root": "other-1.dist-info"})
        with patch.object(_dependency_limits, "MAX_TOTAL_ENTRIES", 2, create=True), _dependency_limits.verification_budget():
            with self.assertRaisesRegex(ValueError, r"verification\.entries.*observed=3, limit=2"):
                verify_wheel_payload("sample", buffer.getvalue(), observed)

    def test_repeated_archive_checks_share_a_content_budget(self) -> None:
        contents = {"sample-1.dist-info/METADATA": b"meta", "sample-1.dist-info/WHEEL": b"tags", "sample-1.dist-info/RECORD": b""}
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, content in contents.items():
                archive.writestr(name, content)
        observed = {"files": {path: hashlib.sha256(content).hexdigest() for path, content in contents.items()}}
        with patch.object(_dependency_limits, "MAX_TOTAL_CONTENT", 15, create=True), _dependency_limits.verification_budget():
            verify_wheel_payload("sample", buffer.getvalue(), observed)
            with self.assertRaisesRegex(ValueError, r"verification\.content_bytes.*observed=16, limit=15"):
                verify_wheel_payload("sample", buffer.getvalue(), observed)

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
        with self.assertRaisesRegex(ValueError, r"engine: wheel\.expanded_bytes limit exceeded .*limit=33554432"):
            verify_wheel_payload("engine", payload, observed)
        verify_wheel_payload("engine", payload, observed, limit=512 * 1024 * 1024)
        with self.assertRaisesRegex(ValueError, "bounded byte limit"):
            verify_wheel_payload("engine", payload, observed, limit=512 * 1024 * 1024 + 1)
        observed["files"]["engine.bin"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "bytes differ"):
            verify_wheel_payload("engine", payload, observed, limit=512 * 1024 * 1024)


if __name__ == "__main__":
    unittest.main()
