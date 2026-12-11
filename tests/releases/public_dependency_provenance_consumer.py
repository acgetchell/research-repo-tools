"""Upstream tooling policy exercised from source and installed distributions."""

import contextlib
import hashlib
import http.client
import io
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.error
import venv
import zipfile
from importlib.machinery import PathFinder
from importlib.metadata import PathDistribution
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, cast
from unittest.mock import Mock, patch

import pytest

from research_repo_tools import (
    _dependency_limits,
    _dependency_probe,
    _registry_requests,
    _wheel_archive,
    cli,
    config,
    dependency_build_receipts,
    dependency_provenance,
    dependency_sources,
    process,
    python_baseline,
    python_tools,
    registry,
)
from research_repo_tools._dependency_observation import DependencyOperation
from research_repo_tools.dependency_provenance import check_development_dependency, check_release_dependencies
from tests.fixtures import snapshot

PACKAGE = "research-repo-tools"
VERSION = "0.2.6"
COMMIT = "a" * 40
URL = "https://github.com/example/tool.git"
WHEEL = "research_repo_tools-0.2.6-py3-none-any.whl"
DIST = "research_repo_tools-0.2.6.dist-info"
FILE_URL = "https://files.pythonhosted.org/packages/fixture/"


class Response(io.BytesIO):
    headers: dict[str, str] | http.client.HTTPMessage = {}
    status = 200
    url = FILE_URL + WHEEL


class TestDependencyProvenance:
    @pytest.fixture(autouse=True)
    def prepare_dependency_provenance(self, resources):
        resources.enter_context(patch.dict(os.environ, RRT_REGISTRY_TIMEOUT_SECONDS="60"))
        temporary = tempfile.TemporaryDirectory(prefix="dependency café ")
        resources.callback(temporary.cleanup)
        self.root = Path(temporary.name)
        self.installed = self.root / "installed"
        self.installed.mkdir()
        self.contents = {
            "research_repo_tools/__init__.py": b'__version__ = "0.2.6"\r\n# caf\xc3\xa9\n',
            "research_repo_tools/dependency_provenance.py": b"# synthetic installed checker location\n",
            f"{DIST}/METADATA": b"Metadata-Version: 2.4\nName: research-repo-tools\nVersion: 0.2.6\nRequires-Python: >=3.15\n",
            f"{DIST}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        }
        self.contents[f"{DIST}/RECORD"] = "".join(f"{name},,\n" for name in (*self.contents, f"{DIST}/RECORD")).encode()
        for name, data in self.contents.items():
            path = self.installed / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for name, data in self.contents.items():
                archive.writestr(name, data)
        self.wheel = stream.getvalue()
        self.digest = hashlib.sha256(self.wheel).hexdigest()
        self.manifest = (
            '[project]\nname="consumer"\nversion="1.0.0"\nrequires-python=">=3.15"\n'
            '[dependency-groups]\ndev=["research-repo-tools[python-tools]==0.2.6"]\n'
            "[tool.uv]\npackage=false\n"
            '[tool.research-repo-tools.release]\npublished-dependencies=["research-repo-tools"]\n'
        )
        self.lock = (
            'version=1\n[[package]]\nname="research-repo-tools"\nversion="0.2.6"\nsource={registry="https://pypi.org/simple"}\n'
            f'sdist={{url="{FILE_URL}research_repo_tools-0.2.6.tar.gz",hash="sha256:{"b" * 64}",size=10}}\n'
            f'wheels=[{{url="{FILE_URL}{WHEEL}",hash="sha256:{self.digest}",size={len(self.wheel)}}}]\n'
        )
        (self.root / "pyproject.toml").write_bytes(self.manifest.encode())
        (self.root / "uv.lock").write_bytes(self.lock.encode())
        (self.root / "dependency-sources.toml").write_bytes(b'schema=1\n[projects.python]\necosystem="python"\n')
        (self.root / ".python-version").write_bytes(b"3.15\n")
        self.inventory: dict[str, Any] = {
            "info": {"name": PACKAGE, "version": VERSION},
            "urls": [
                {
                    "filename": WHEEL,
                    "url": FILE_URL + WHEEL,
                    "size": len(self.wheel),
                    "digests": {"sha256": self.digest},
                    "yanked": False,
                    "packagetype": "bdist_wheel",
                },
                {
                    "filename": "research_repo_tools-0.2.6.tar.gz",
                    "url": FILE_URL + "research_repo_tools-0.2.6.tar.gz",
                    "size": 10,
                    "digests": {"sha256": "b" * 64},
                    "yanked": False,
                    "packagetype": "sdist",
                },
            ],
        }
        self.runtime_path = [str(self.installed)]
        resources.enter_context(patch.object(_dependency_probe, "sys", SimpleNamespace(path=self.runtime_path, meta_path=[PathFinder])))
        # Model the executing checker as belonging to this synthetic distribution.
        # A separate regression overrides this location to exercise source shadowing.
        resources.enter_context(patch.object(dependency_provenance, "__file__", str(self.installed / "research_repo_tools/dependency_provenance.py")))
        self.network = resources.enter_context(patch.object(registry, "_json", return_value=self.inventory))
        resources.enter_context(patch.object(_registry_requests._OPENER, "open", side_effect=lambda *_args, **_kwargs: Response(self.wheel)))
        self.command = resources.enter_context(patch.object(process, "run_command", return_value=subprocess.CompletedProcess([], 0, "", "")))
        self.source_lookup = resources.enter_context(
            patch.object(dependency_sources.HttpSourceProvider, "read", side_effect=lambda _url: json.dumps(self.inventory).encode())
        )

    def git(self):
        (self.root / "pyproject.toml").write_bytes((self.manifest + f'[tool.uv.sources]\nresearch-repo-tools={{git="{URL}",rev="{COMMIT}"}}\n').encode())
        (self.root / "uv.lock").write_bytes(self.lock.replace('registry="https://pypi.org/simple"', f'git="{URL}?rev={COMMIT}#{COMMIT}"').encode())
        self.direct({"url": URL, "vcs_info": {"vcs": "git", "requested_revision": COMMIT, "commit_id": COMMIT}})

    def direct(self, value):
        (self.installed / DIST / "direct_url.json").write_bytes(json.dumps(value).encode())

    def test_published_pin_checks_artifacts_and_installed_bytes_without_mutation(self):
        before = snapshot(self.root)
        (identity,) = check_release_dependencies(self.root)
        self.network.assert_called_once()
        self.source_lookup.assert_called_once()
        assert (identity.name, identity.version, identity.source, identity.revision) == (PACKAGE, VERSION, dependency_provenance.INDEX, None)
        assert snapshot(self.root) == before
        assert "--check" in self.command.call_args.args[1]
        assert "--offline" in self.command.call_args.args[1]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert cli.main(["--root", str(self.root), "release", "dependencies"]) == 0
        assert "Verified 1 published" in output.getvalue()

    def run_cli(self, *arguments, expected=0):
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as errors:
            assert cli.main(["--root", str(self.root), *arguments]) == expected, errors.getvalue()
        return (output if expected == 0 else errors).getvalue()

    def test_wheel_only_installed_runtime_and_sdist_only_without_receipt(self):
        wheel, sdist = self.inventory["urls"]
        lock = self.root / "uv.lock"
        lock.write_bytes(self.lock.replace(next(line for line in self.lock.splitlines() if line.startswith("sdist=")), "").encode())
        self.inventory["urls"] = [wheel]
        assert "Verified 1 published" in self.run_cli("release", "dependencies")
        lock.write_bytes(self.lock.split("wheels=")[0].encode())
        self.inventory["urls"] = [sdist]
        assert "sdist build receipt" in self.run_cli("release", "dependencies", expected=1)

    def test_unchanged_operation_refresh_fits_the_entry_budget_and_still_checks_bytes(self):
        measured = []
        check = _dependency_limits.check_limit

        def measure(package, resource, observed, limit):
            if resource == "verification.content_bytes":
                measured.append(observed)
            check(package, resource, observed, limit)

        with patch.object(_dependency_limits, "check_limit", side_effect=measure):
            operation = DependencyOperation(self.root, (PACKAGE,))
        entry_cost = max(measured)
        assert entry_cost > 0
        with patch.object(_dependency_limits, "MAX_TOTAL_CONTENT", entry_cost):
            operation.refresh()
            assert self.network.call_count == 2
            (self.installed / "research_repo_tools/__init__.py").write_bytes(b"changed")
            with pytest.raises(ValueError, match="changed"):
                operation.refresh()
            assert self.network.call_count == 2
        with patch.object(_dependency_limits, "MAX_TOTAL_CONTENT", 1), pytest.raises(ValueError, match="verification.content_bytes"):
            operation.check_inputs()

    def test_source_build_controller_checks_relocated_published_wheel_script(self):
        policy = self.root / "dependency-sources.toml"
        with policy.open("ab") as stream:
            stream.write(f'\n[source-builds]\npackages=["{PACKAGE}"]\ngroup="build"\n'.encode())
        scripts = self.root / "controller" / ("Scripts" if os.name == "nt" else "bin")
        scripts.mkdir(parents=True)
        script = scripts / "tool"
        script.write_bytes(b"controller script\r\n")
        payload = io.BytesIO(self.wheel)
        with zipfile.ZipFile(payload, "a") as archive:
            archive.writestr(f"{DIST.removesuffix('.dist-info')}.data/scripts/tool", script.read_bytes())
        self.wheel = payload.getvalue()
        digest = hashlib.sha256(self.wheel).hexdigest()
        upload = self.inventory["urls"][0]
        lock = self.lock.replace(self.digest, digest).replace(f"size={upload['size']}}}", f"size={len(self.wheel)}}}")
        (self.root / "uv.lock").write_bytes(lock.encode())
        upload.update(size=len(self.wheel), digests={"sha256": digest})
        with patch.object(dependency_provenance.sysconfig, "get_path", return_value=str(scripts)):
            assert "Verified 1 published" in self.run_cli("release", "dependencies")
            operation = DependencyOperation(self.root, (PACKAGE,))
            operation.check_inputs()
            self.network.reset_mock()
            script.write_bytes(b"Controller script\r\n")
            with pytest.raises(ValueError, match="installed script differs"):
                operation.check_inputs()
            self.network.assert_not_called()
            script.write_bytes(b"controller script\n")
            assert "installed script differs" in self.run_cli("release", "dependencies", expected=1)

    def test_incompatible_installed_wheel_tags_cannot_select_a_foreign_wheel(self):
        foreign = "cp39-cp39-unknown_platform"
        filename = WHEEL.replace("py3-none-any", foreign)
        wheel = self.installed / DIST / "WHEEL"
        self.contents[f"{DIST}/WHEEL"] = wheel.read_bytes().replace(b"py3-none-any", foreign.encode())
        wheel.write_bytes(self.contents[f"{DIST}/WHEEL"])
        path = self.root / filename
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in self.contents.items():
                archive.writestr(name, data)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        size = path.stat().st_size
        lock = self.lock.replace(WHEEL, filename).replace(self.digest, digest).replace(f"size={len(self.wheel)}", f"size={size}")
        (self.root / "uv.lock").write_bytes(lock.encode())
        self.inventory["urls"][0].update(filename=filename, url=FILE_URL + filename, digests={"sha256": digest}, size=size)
        assert digest in self.run_cli("deps", "verify-artifact", PACKAGE, VERSION, filename)
        assert "incompatible" in self.run_cli("release", "dependencies", expected=1)

    def test_controller_requires_build_receipt_when_lock_has_only_foreign_wheels(self, resources):
        store = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="empty receipt store ")))
        dependency_build_receipts._key(store, create=True)
        resources.enter_context(patch.dict(os.environ, {"RESEARCH_REPO_TOOLS_BUILD_STORE": str(store)}))
        with (self.root / "dependency-sources.toml").open("ab") as stream:
            stream.write(f'\n[source-builds]\npackages=["{PACKAGE}"]\ngroup="build"\n'.encode())
        foreign = WHEEL.replace("py3-none-any", "cp39-cp39-unknown_platform")
        self.inventory["urls"][0].update(filename=foreign, url=FILE_URL + foreign)
        (self.root / "uv.lock").write_bytes(self.lock.replace(WHEEL, foreign).encode())
        assert "source-build evidence is missing" in self.run_cli("release", "dependencies", expected=1)

    def test_selected_archive_replaced_during_registry_lookup_is_rejected(self):
        archive = self.root / WHEEL
        replacement = self.root / "replacement"
        archive.write_bytes(self.wheel)
        replacement.write_bytes(self.wheel)
        assert not archive.samefile(replacement)

        def registry_lookup(_url):
            replacement.replace(archive)
            return json.dumps(self.inventory).encode()

        self.source_lookup.side_effect = registry_lookup
        assert "selected archive changed" in self.run_cli("deps", "verify-artifact", PACKAGE, VERSION, WHEEL, expected=1)

    def test_selected_archive_must_still_match_the_opened_file_after_hashing(self, subtests):
        archive = self.root.resolve() / WHEEL
        other = self.root / "other"
        archive.write_bytes(self.wheel)
        other.write_bytes(self.wheel)
        assert not archive.samefile(other)
        file_digest, lstat = hashlib.file_digest, Path.lstat
        for change in ("path", "metadata"):
            with subtests.test(change=change):
                hashed = False

                def digest(stream, algorithm):
                    nonlocal hashed
                    result = file_digest(stream, algorithm)
                    hashed = True
                    if change == "metadata":
                        before = os.fstat(stream.fileno())
                        os.utime(archive, ns=(before.st_atime_ns, before.st_mtime_ns - 2_000_000_000))
                        assert os.fstat(stream.fileno()).st_mtime_ns != before.st_mtime_ns
                    return result

                def lookup(path):
                    # Model the renamed entry without requiring Windows delete-sharing on the open handle.
                    return lstat(other if change == "path" and hashed and path == archive else path)

                with patch.object(hashlib, "file_digest", side_effect=digest), patch.object(Path, "lstat", lookup):
                    assert "archive changed during verification" in self.run_cli("deps", "verify-artifact", PACKAGE, VERSION, WHEEL, expected=1)

    def test_archive_selection_requires_one_matching_lock_record_before_lookup(self, subtests):
        archive = self.root / WHEEL
        args = ("deps", "verify-artifact", PACKAGE, VERSION, WHEEL)
        archive.mkdir()
        assert "regular file" in self.run_cli(*args, expected=1)
        archive.rmdir()
        archive.write_bytes(self.wheel)
        header = self.lock.split("sdist=")[0]
        record = f'{{url="{FILE_URL}{WHEEL}",hash="sha256:{self.digest}"}}'
        other = record.replace("/fixture/", "/other/")
        for records, error in (
            ("wheels=[]", "no locked wheel or sdist"),
            ('wheels="not an array"', "expected a wheels array"),
            ('wheels=["not a table"]', "locked artifact must be a table"),
            (f'wheels=[{{filename="other.whl",{record[1:]}]', "filename differs from its URL"),
            (f"sdist={record}", "wrong wheel or sdist extension"),
            (f"wheels=[{record.replace(WHEEL, 'other.whl')}]", "selected filename is missing or ambiguous"),
            (f"wheels=[{record},{other}]", "selected filename is missing or ambiguous"),
        ):
            with subtests.test(records=records):
                (self.root / "uv.lock").write_bytes((header + records + "\n").encode())
                assert error in self.run_cli(*args, expected=1)
        self.source_lookup.assert_not_called()

    def test_archive_selection_rejects_conflicting_registry_evidence(self, subtests):
        (self.root / WHEEL).write_bytes(self.wheel)
        upload = self.inventory["urls"][0]
        for change, error in (
            ({"url": FILE_URL + "other.whl"}, "published filename"),
            ({"yanked": "false"}, "invalid availability"),
            ({"packagetype": "bdist_egg"}, "unsupported type"),
        ):
            with subtests.test(change=change), patch.dict(upload, change):
                assert error in self.run_cli("deps", "verify-artifact", PACKAGE, VERSION, WHEEL, expected=1)

    def test_installed_wheel_requires_one_matching_published_build(self):
        upload = self.inventory["urls"][0]
        second = WHEEL.replace("-py3-", "-1-py3-")
        self.inventory["urls"].append(upload | {"filename": second, "url": FILE_URL + second})
        lock = self.lock.replace("}]", f'}},{{url="{FILE_URL}{second}",hash="sha256:{self.digest}"}}]')
        (self.root / "uv.lock").write_bytes(lock.encode())
        assert "exactly one matching locked published wheel, found 2" in self.run_cli("release", "dependencies", expected=1)

    def test_selected_archives_authenticate_bytes_and_require_unique_evidence(self, subtests):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            contents = b'raise RuntimeError("archive verification must never run setup.py")\n'
            member = tarfile.TarInfo(f"{PACKAGE}-{VERSION}/setup.py")
            member.size = len(contents)
            tar.addfile(member, io.BytesIO(contents))
        sdist = self.inventory["urls"][1]["filename"]
        assert "regular file" in self.run_cli("deps", "verify-artifact", PACKAGE, VERSION, sdist, expected=1)
        self.source_lookup.assert_not_called()
        for kind, filename, payload in (
            ("wheel", WHEEL, self.wheel),
            ("sdist", sdist, archive.getvalue()),
            ("crate", f"{PACKAGE}-{VERSION}.crate", archive.getvalue()),
        ):
            with subtests.test(kind=kind):
                path = self.root / filename
                path.write_bytes(payload)
                digest = hashlib.sha256(payload).hexdigest()
                release: dict[str, Any]
                if kind == "crate":
                    api = f"https://crates.io/api/v1/crates/{PACKAGE}/{VERSION}"
                    release = {"version": {"crate": PACKAGE, "num": VERSION, "crate_size": len(payload), "checksum": digest, "yanked": False}}
                    lock = self.root / "Cargo.lock"
                    entry = f'[[package]]\nname="{PACKAGE}"\nversion="{VERSION}"\nsource="registry+https://github.com/rust-lang/crates.io-index"\nchecksum="{digest}"\n'
                else:
                    api = f"https://pypi.org/pypi/{PACKAGE}/{VERSION}/json"
                    upload = dict(self.inventory["urls"][0 if kind == "wheel" else 1], size=len(payload), digests={"sha256": digest})
                    release = {"info": self.inventory["info"], "urls": [upload]}
                    lock = self.root / "uv.lock"
                    record = f'{{url="{FILE_URL}{filename}",hash="sha256:{digest}"}}'
                    entry = self.lock.split("sdist=")[0] + (f"wheels=[{record}]\n" if kind == "wheel" else f"sdist={record}\nwheels=[]\n")
                lock.write_bytes(entry.encode())
                self.source_lookup.side_effect = lambda url: json.dumps(release).encode() if url == api else pytest.fail(f"unexpected GET {url}")
                args = ("deps", "verify-artifact", PACKAGE, VERSION, filename)
                assert digest in self.run_cli(*args)
                if kind == "crate":
                    other = self.root / "other.crate"
                    other.write_bytes(payload)
                    assert f"expected crates.io filename {filename}" in self.run_cli(*args[:-1], other.name, expected=1)
                if kind != "crate":
                    upload = release["urls"][0]
                    sibling = self.inventory["urls"][1 if kind == "wheel" else 0]
                    release["urls"].append(sibling | {"yanked": True})
                    both = self.lock
                    if kind == "sdist":
                        both = both.replace("b" * 64, digest).replace("size=10}", f"size={len(payload)}}}")
                    lock.write_bytes(both.encode())
                    assert digest in self.run_cli(*args)
                    release["urls"].append(upload)
                    assert "ambiguous" in self.run_cli(*args, expected=1)
                    release["urls"].pop()
                    upload["yanked"] = True
                    assert "yanked" in self.run_cli(*args, expected=1)
                    upload["yanked"] = False
                registry_host = "github.com/rust-lang/crates.io-index" if kind == "crate" else "pypi.org/simple"
                lock.write_bytes(entry.replace(registry_host, "example.invalid").encode())
                assert "registry" in self.run_cli(*args, expected=1)
                lock.write_bytes(entry.encode())
                path.write_bytes(bytes([payload[0] ^ 1]) + payload[1:])
                failure = self.run_cli(*args, expected=1)
                assert f"{PACKAGE} {VERSION} {kind} {filename}" in failure
                assert "archive SHA-256" in failure
                path.write_bytes(payload[:-1])
                assert "byte size" in self.run_cli(*args, expected=1)
                path.write_bytes(payload)
                duplicate = entry + entry[entry.index("[[package]]") :]
                for broken in (entry.replace(PACKAGE, "another"), entry.replace(VERSION, "1.0.0"), duplicate):
                    lock.write_bytes(broken.encode())
                    assert "missing or ambiguous" in self.run_cli(*args, expected=1)
                lock.write_bytes(entry.replace(digest, "0" * 64).encode())
                assert "SHA-256" in self.run_cli(*args, expected=1)
                lock.write_bytes(entry.encode())
                if kind == "crate":
                    release["version"]["crate"] = "different"
                else:
                    release["info"] = {"name": "different", "version": VERSION}
                assert "identity differs" in self.run_cli(*args, expected=1)
                self.command.assert_not_called()

    def test_equivalent_python_pins_retain_one_locked_identity(self):
        manifest = self.manifest.replace("==0.2.6", "==0.2.6.0.0").replace("[tool.uv]", 'tools=["research-repo-tools==0.2.6"]\n[tool.uv]')
        (self.root / "pyproject.toml").write_bytes(manifest.encode())
        (self.root / "uv.lock").write_bytes(self.lock.replace('version="0.2.6"', 'version="0.2.6.0"').encode())
        before = snapshot(self.root)
        (identity,) = check_release_dependencies(self.root)
        assert (identity.name, identity.version, identity.source) == (PACKAGE, "0.2.6.0", dependency_provenance.INDEX)
        assert snapshot(self.root) == before

    def test_exact_git_pin_preserves_baseline_and_tools_without_claiming_publication(self):
        self.git()
        before = snapshot(self.root)
        authority = python_baseline.PythonBaseline(">=3.15", "3.15", VERSION)
        with patch.object(python_baseline, "baseline", return_value=authority), patch.object(python_tools, "version", return_value=VERSION):
            python_baseline.check(self.root)
            python_baseline.check_minimum(self.root)
            python_tools.check_declarations(tomllib.loads((self.root / "pyproject.toml").read_text(encoding="utf-8")))
        identity = check_development_dependency(self.root)
        assert identity is not None
        assert identity.revision == COMMIT
        self.network.assert_not_called()
        self.command.assert_not_called()
        assert snapshot(self.root) == before
        with pytest.raises(ValueError, match="published registry dependency"):
            check_release_dependencies(self.root)
        self.network.assert_not_called()

    def test_development_rejects_floating_lock_and_installed_commit_drift(self, subtests):
        self.git()
        paths = (self.root / "pyproject.toml", self.root / "uv.lock", self.installed / DIST / "direct_url.json")
        for path in paths:
            original = path.read_bytes()
            for replacement in (b"main", b"c" * 40):
                with subtests.test(path=path.name, replacement=replacement):
                    path.write_bytes(original.replace(COMMIT.encode(), replacement))
                    before = snapshot(self.root)
                    with pytest.raises(ValueError):
                        check_development_dependency(self.root)
                    assert snapshot(self.root) == before
                path.write_bytes(original)
        self.network.assert_not_called()

    def test_release_rejects_all_source_overrides_before_any_network_or_commands(self, subtests):
        for source in (
            '{git="https://github.com/example/tool.git",rev="' + COMMIT + '"}',
            '{path="../tool"}',
            '{path="../tool",editable=true}',
            "{workspace=true}",
            '{url="https://example.invalid/tool.whl"}',
            '[{index="other",marker="sys_platform == \'win32\'"}]',
        ):
            with subtests.test(source=source):
                (self.root / "pyproject.toml").write_bytes((self.manifest + f"[tool.uv.sources]\nresearch-repo-tools={source}\n").encode())
                with pytest.raises(ValueError, match="Publish the supplying upstream version"):
                    check_release_dependencies(self.root)
        self.command.assert_not_called()
        self.network.assert_not_called()

    def test_requirement_lock_and_runtime_failures_are_closed(self, subtests):
        cases = (
            ("pyproject.toml", self.manifest.replace("==0.2.6", " @ https://example.invalid/tool.whl")),
            ("pyproject.toml", self.manifest.replace("==0.2.6", ">=0.2.6")),
            ("pyproject.toml", self.manifest.replace("==0.2.6", "==0.2.6; sys_platform == 'win32'")),
            ("pyproject.toml", self.manifest.replace("package=false", 'package=false\noverride-dependencies=["research-repo-tools==0.2.6"]')),
            ("uv.lock", self.lock.replace('version="0.2.6"', 'version="0.2.5"')),
            ("uv.lock", self.lock + self.lock[self.lock.index("[[package]]") :]),
            ("uv.lock", self.lock.replace('registry="https://pypi.org/simple"', 'editable="."')),
            ("uv.lock", self.lock.replace('registry="https://pypi.org/simple"', 'registry="https://private.invalid/simple"')),
            ("uv.lock", self.lock.replace("sha256:", "md5:")),
        )
        for name, data in cases:
            with subtests.test(name=name, data=data[:160]):
                (self.root / "pyproject.toml").write_bytes(self.manifest.encode())
                (self.root / "uv.lock").write_bytes(self.lock.encode())
                (self.root / name).write_bytes(data.encode())
                with pytest.raises(ValueError):
                    check_release_dependencies(self.root)
        self.network.assert_not_called()
        self.command.assert_not_called()

    def test_same_version_direct_installs_and_missing_provenance_are_rejected(self):
        for origin in (
            {"url": URL, "vcs_info": {"vcs": "git", "commit_id": COMMIT}},
            {"url": "file:///tmp/tool", "dir_info": {"editable": True}},
            {"url": FILE_URL + WHEEL, "archive_info": {"hashes": {"sha256": self.digest}}},
            {},
            "malformed",
        ):
            self.direct(origin)
            with pytest.raises(ValueError, match="direct_url.json"):
                check_release_dependencies(self.root)
        self.network.assert_not_called()
        (self.installed / DIST / "direct_url.json").unlink()
        (self.installed / DIST / "RECORD").unlink()
        with pytest.raises(ValueError, match="RECORD is missing"):
            check_release_dependencies(self.root)

    def test_same_version_modified_installed_bytes_do_not_prove_publication(self):
        (self.installed / "research_repo_tools/__init__.py").write_bytes(b"# unreleased source with identical package version\n")
        with pytest.raises(ValueError, match="runtime bytes differ"):
            check_release_dependencies(self.root)

    def test_unrecorded_distribution_metadata_is_compared(self):
        (self.installed / DIST / "entry_points.txt").write_bytes(b"[sample]\n")
        with pytest.raises(ValueError, match="unpublished installed files"):
            check_release_dependencies(self.root)

    def test_selected_lookup_validates_claimed_identities_only(self, subtests):
        extra = self.installed / "other-1.dist-info"
        extra.mkdir()
        metadata = extra / "METADATA"
        for paths in (None, (self.installed,)):
            with subtests.test(paths=paths):
                metadata.unlink(missing_ok=True)
                assert _dependency_probe.inspect_installation(PACKAGE, paths=paths)["version"] == VERSION
                metadata.write_bytes(b"Name: other\nVersion: 1\nVersion: 2\n")
                assert _dependency_probe.inspect_installation(PACKAGE, paths=paths)["version"] == VERSION
                metadata.write_bytes(f"Name: {PACKAGE}\nVersion: {VERSION}\n".encode())
                with pytest.raises(ValueError, match="expected exactly one installed distribution, found 2"):
                    _dependency_probe.inspect_installation(PACKAGE, paths=paths)

    def test_discovery_ignores_description_bodies_but_bounds_selected_metadata(self, subtests):
        directory = self.installed / "helper-1.dist-info"
        directory.mkdir()
        metadata = directory / "METADATA"
        for newline in (b"\n", b"\r\n", b"\r"):
            with subtests.test(newline=newline), patch.object(_dependency_probe, "MIB", 16384):
                # The first CRLF can straddle a discovery read boundary.
                header = b"Name: helper" + newline + b"X-Padding: "
                header += b"x" * (8191 - len(header))
                body = b"Name: " + PACKAGE.encode() + newline + b"d" * 20000
                metadata.write_bytes(header + newline * 2 + body)
                assert _dependency_probe.inspect_installation(PACKAGE)["version"] == VERSION
                with pytest.raises(ValueError, match="installed.METADATA_bytes"):
                    _dependency_probe.inspect_installation("helper")
                metadata.write_bytes(b"Name: " + PACKAGE.encode() + newline * 2 + body)
                with pytest.raises(ValueError, match="found 2"):
                    _dependency_probe.inspect_installation(PACKAGE)

    def test_selected_lookup_checks_legacy_file_identity_within_metadata_budget(self, subtests):
        legacy = self.installed / "helper.egg-info"
        for paths in (None, (self.installed,)):
            with subtests.test(paths=paths):
                legacy.write_bytes(b"Name: helper\nVersion: 1\n")
                assert _dependency_probe.inspect_installation(PACKAGE, paths=paths)["version"] == VERSION
                with pytest.raises(ValueError, match="helper.egg-info: installed metadata requires a directory"):
                    _dependency_probe.inspect_installation("helper", paths=paths)
                legacy.write_bytes(f"Name: {PACKAGE}\nVersion: {VERSION}\n".encode())
                with pytest.raises(ValueError, match="expected exactly one installed distribution, found 2"):
                    _dependency_probe.inspect_installation(PACKAGE, paths=paths)
                legacy.write_bytes(b"Name: helper\nVersion: 1\n" + b"x" * 4096)
                with (
                    patch.object(_dependency_probe, "MIB", 2048),
                    pytest.raises(ValueError, match=r"installed\.helper\.egg-info_bytes limit exceeded \(observed=2049, limit=2048\)"),
                ):
                    _dependency_probe.inspect_installation(PACKAGE, paths=paths)

    def test_selected_site_enforces_entry_limit_before_hashing(self, subtests):
        for paths in (None, (self.installed,)):
            with (
                subtests.test(paths=paths),
                patch.object(_dependency_probe, "MAX_SITE_ENTRIES", 1),
                pytest.raises(ValueError, match=r"installed\.site_entries.*observed=2, limit=1"),
            ):
                _dependency_probe.inspect_installation(PACKAGE, paths=paths)

    def test_runtime_zip_metadata_can_exclude_but_cannot_supply_selected_identity(self, subtests):
        path = self.root / "helpers.zip"
        self.runtime_path.append(str(path))
        for prefix, name, allowed in (("helper-1", "helper", True), ("helper-1", PACKAGE, False), ("research_repo_tools-1", "helper", False)):
            with subtests.test(prefix=prefix, name=name):
                with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    archive.writestr(f"{prefix}.dist-info/METADATA", f"Name: {name}\nVersion: 1\n")
                    archive.writestr("helper/resources.bin", b"unrelated data", compress_type=zipfile.ZIP_BZIP2)
                if allowed:
                    assert _dependency_probe.inspect_installation(PACKAGE)["version"] == VERSION
                else:
                    with pytest.raises(ValueError, match="requires filesystem distribution metadata"):
                        _dependency_probe.inspect_installation(PACKAGE)

    def test_runtime_zip_subdirectory_checks_only_its_own_distribution_metadata(self, subtests):
        archive_path = self.root / "runtime.zip"
        self.runtime_path.extend([str(self.root / "missing" / "lib"), str(archive_path / "lib")])
        for name in ("helper", PACKAGE):
            with subtests.test(name=name):
                with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_BZIP2) as archive:
                    archive.writestr("library/other-1.dist-info/METADATA", f"Name: {PACKAGE}\n")
                    archive.writestr("lib/helper-1.dist-info/METADATA", f"Name: {name}\n")
                if name == PACKAGE:
                    with pytest.raises(ValueError, match=r"runtime\.zip/lib/helper-1\.dist-info"):
                        _dependency_probe.inspect_installation(PACKAGE)
                else:
                    assert _dependency_probe.inspect_installation(PACKAGE)["version"] == VERSION

    def test_runtime_zip_application_uses_physical_offsets_for_identity_discovery(self, subtests):
        path = self.root / "tools.pyz"
        self.runtime_path.append(str(path))
        for zip64 in (False, True):
            for name in ("helper", PACKAGE):
                with subtests.test(zip64=zip64, name=name):
                    payload = io.BytesIO()
                    with patch.object(zipfile, "ZIP_FILECOUNT_LIMIT", 1 if zip64 else 65535), zipfile.ZipFile(payload, "w") as archive:
                        archive.writestr("__main__.py", b"")
                        archive.writestr("helper-1.dist-info/METADATA", f"Name: {name}\nVersion: 1\n")
                    assert (b"PK\x06\x07" in payload.getvalue()) == zip64
                    path.write_bytes(b"#!/usr/bin/env python3\n" + payload.getvalue())
                    if name == PACKAGE:
                        with pytest.raises(ValueError, match="requires filesystem distribution metadata"):
                            _dependency_probe.inspect_installation(PACKAGE)
                    else:
                        assert _dependency_probe.inspect_installation(PACKAGE)["version"] == VERSION

    def test_windows_launcher_inspects_its_embedded_zip_with_trailing_resource_padding(self, subtests):
        path = self.root / "pytest.exe"
        self.runtime_path.append(str(path))
        for name in ("helper", PACKAGE):
            with subtests.test(name=name):
                stream = io.BytesIO()
                with zipfile.ZipFile(stream, "w") as archive:
                    archive.writestr("__main__.py", b"")
                    archive.writestr("helper-1.dist-info/METADATA", f"Name: {name}\n")
                path.write_bytes(b"MZ launcher fixture" + stream.getvalue() + bytes(32))
                with zipfile.ZipFile(path) as archive:
                    assert archive.read("__main__.py") == b""
                if name == PACKAGE:
                    with pytest.raises(ValueError, match="requires filesystem distribution metadata"):
                        _dependency_probe.inspect_installation(PACKAGE)
                else:
                    assert _dependency_probe.inspect_installation(PACKAGE)["version"] == VERSION
                with path.open("rb") as source, pytest.raises(ValueError, match="ZIP end record"):
                    _wheel_archive.preflight(PACKAGE, source, _dependency_limits.NATIVE_WHEEL, float("inf"))

    def test_runtime_zip_snapshot_is_independent_of_its_live_source_and_charged(self):
        path = self.root / "helpers.zip"
        self.runtime_path.append(str(path))
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("helper-1.dist-info/METADATA", b"Name: helper\nVersion: 1\n")
        original = path.read_bytes()
        with (
            patch.object(_dependency_limits, "MAX_TOTAL_CONTENT", len(original) - 1),
            pytest.raises(ValueError, match=r"helpers\.zip: verification\.content_bytes"),
        ):
            _dependency_probe.inspect_installation(PACKAGE)
        inspect = _dependency_probe._check_zip_identities

        def update_live(site, requested, stream, deadline, prefix):
            # The reader must keep using its snapshot if the live ZIP is rewritten.
            site.write_bytes(b"updated runtime archive")
            stream.seek(0)
            assert stream.read(len(original)) == original
            return inspect(site, requested, stream, deadline, prefix)

        with patch.object(_dependency_probe, "_check_zip_identities", side_effect=update_live), pytest.raises(ValueError, match="changed while reading"):
            _dependency_probe.inspect_installation(PACKAGE)

    def test_runtime_zip_classification_propagates_read_errors_and_checks_the_last_member_deadline(self):
        site = self.root / "runtime.zip"
        with zipfile.ZipFile(site, "w") as archive:
            archive.writestr("helper-1.dist-info/METADATA", b"Name: helper\nVersion: 1\n")
        original = _dependency_probe._open_regular

        @contextlib.contextmanager
        def unreadable(path, diagnostic):
            with original(path, diagnostic) as source:
                reader = Mock(wraps=source)
                reader.read.side_effect = OSError("runtime ZIP read failed")
                yield reader

        with patch.object(_dependency_probe, "_open_regular", unreadable), pytest.raises(OSError, match="runtime ZIP read failed"):
            _dependency_probe._check_runtime_zip(site, frozenset({PACKAGE}))

        now = 0.0
        read = zipfile.ZipExtFile.read

        def late_read(source, size):
            nonlocal now
            result = read(source, size)
            now = _dependency_limits.ARCHIVE_SECONDS + 1.0
            return result

        with (
            patch.object(_dependency_probe.time, "monotonic", side_effect=lambda: now),
            patch.object(zipfile.ZipExtFile, "read", late_read),
            pytest.raises(ValueError, match="runtime.zip: wheel verification exceeded"),
        ):
            _dependency_probe._check_runtime_zip(site, frozenset({PACKAGE}))

    def test_unreadable_runtime_directory_cannot_prove_a_unique_selected_identity(self):
        hidden = self.root / "unreadable"
        hidden.mkdir()
        self.runtime_path.append(str(hidden))
        scan = os.scandir

        def unreadable(path):
            if Path(path) == hidden:
                raise PermissionError("cannot inspect runtime search root")
            return scan(path)

        with patch.object(os, "scandir", side_effect=unreadable), pytest.raises(PermissionError, match="cannot inspect runtime search root"):
            _dependency_probe.inspect_installation(PACKAGE)

    def test_backport_filesystem_finder_shares_the_bounded_runtime_scan(self):
        class BackportFinder:
            def find_distributions(self, context):
                raise AssertionError("duplicate unbounded filesystem scan")

        with (
            patch.dict(sys.modules, {"importlib_metadata": SimpleNamespace(MetadataPathFinder=BackportFinder)}),
            patch.object(_dependency_probe.sys, "meta_path", [PathFinder, BackportFinder()]),
        ):
            assert (
                _dependency_probe.inspect_installation(PACKAGE)["version"]
                == _dependency_probe.inspect_installation(PACKAGE, paths=(self.installed,))["version"]
            )

    def test_runtime_finder_contributes_to_duplicate_identity_checks(self):
        dist = PathDistribution(self.installed / DIST)
        provider = SimpleNamespace(find_distributions=lambda _context: [dist])
        with patch.object(_dependency_probe.sys, "meta_path", [PathFinder, provider]), pytest.raises(ValueError, match="found 2"):
            _dependency_probe.inspect_installation(PACKAGE)

    def test_wheel_tag_expansion_is_bounded_before_selection(self):
        metadata = self.installed / DIST / "WHEEL"
        metadata.write_bytes(metadata.read_bytes() + b"Tag: py2.py3-none-any\n")
        with patch.object(_dependency_limits, "MAX_WHEEL_TAGS", 2, create=True), pytest.raises(ValueError, match=r"wheel\.tags.*observed=3, limit=2"):
            check_release_dependencies(self.root)

    def test_extra_installed_package_code_is_not_publication_evidence(self, subtests):
        relative = "research_repo_tools/unreleased_feature.py"
        (self.installed / relative).write_bytes(b"# same-version extra code\n")
        record = self.installed / DIST / "RECORD"
        for recorded in (False, True):
            with subtests.test(recorded=recorded):
                if recorded:
                    record.write_bytes(record.read_bytes() + f"{relative},,\n".encode())
                with pytest.raises(ValueError, match="unpublished installed files"):
                    check_release_dependencies(self.root)

    def test_executing_checker_cannot_shadow_a_valid_installed_distribution(self):
        shadow = self.root / "source checkout" / "dependency_provenance.py"
        shadow.parent.mkdir()
        shadow.write_bytes(b"# same version, separately imported implementation\n")
        with patch.object(dependency_provenance, "__file__", str(shadow)):
            with pytest.raises(ValueError, match="executing checker"):
                check_release_dependencies(self.root)
        self.network.assert_not_called()

    def test_registry_failures_and_hash_mismatch_are_not_accepted(self):
        for inventory in ({}, {"info": {"name": PACKAGE, "version": "0.2.5"}, "urls": []}, {"info": self.inventory["info"], "urls": []}):
            with patch.object(registry, "_json", return_value=inventory), pytest.raises(ValueError):
                check_release_dependencies(self.root)
        self.inventory["urls"][0]["yanked"] = True
        with pytest.raises(ValueError, match="yanked"):
            check_release_dependencies(self.root)
        self.inventory["urls"][0]["yanked"] = False
        with (
            patch.object(_registry_requests._OPENER, "open", return_value=Response(b"different bytes")),
            pytest.raises(ValueError, match="wheel bytes differ"),
        ):
            check_release_dependencies(self.root)

    def test_download_authenticates_before_zip_and_releases_temporary_file(self, subtests):
        original = tempfile.TemporaryFile
        spools = []

        def temporary(*args, **kwargs):
            stream = original(*args, **kwargs)
            spools.append(stream)
            return stream

        for damaged in (False, True):
            body = self.wheel[:-1] + bytes([self.wheel[-1] ^ 1]) if damaged else self.wheel
            response = Response(body)
            reads = []
            read = response.read1

            def bounded(size):
                assert size > 0
                assert size <= 19
                reads.append(size)
                return read(size)

            with (
                subtests.test(damaged=damaged),
                patch.object(_registry_requests, "_CHUNK_SIZE", 19),
                patch.object(response, "read1", side_effect=bounded),
                patch.object(_registry_requests._OPENER, "open", return_value=response) as get,
                patch.object(tempfile, "TemporaryFile", side_effect=temporary),
                patch.object(_wheel_archive, "preflight", wraps=_wheel_archive.preflight) as preflight,
            ):
                if damaged:
                    with pytest.raises(ValueError, match="SHA-256"):
                        check_release_dependencies(self.root)
                    preflight.assert_not_called()
                else:
                    check_release_dependencies(self.root)
                    assert preflight.call_args.args[1] is spools[-1]
                get.assert_called_once()
                assert response.closed
                assert spools[-1].closed
                assert len(reads) > 1

    def test_download_limits_headers_and_restarts_spool_after_partial_read(self, subtests):
        url = FILE_URL + WHEEL
        payload = b"0123456789"
        digest = hashlib.sha256(payload).hexdigest()

        def download(stream, *, size=None, limit=10, custom_index=True):
            _registry_requests.download_wheel(url, stream, package=PACKAGE, size=size, digest=digest, limit=limit, custom_index=custom_index)

        for body, declared, locked, limit, error, message in (
            (payload, "11", None, 10, ValueError, r"wheel\.download_bytes.*observed=11, limit=10"),
            (payload + b"!", None, None, 10, ValueError, r"wheel\.download_bytes.*observed=11, limit=10"),
            (payload, "invalid", None, 10, ValueError, "invalid wheel Content-Length"),
            (payload, "9", None, 10, ValueError, "received=10, expected at most 9"),
            (payload, "9", 10, 10, ValueError, "Content-Length=9, expected=10"),
            (payload[:-1], "10", 10, 10, registry.TransientRegistryError, "configured-index wheel download was truncated at 9 bytes"),
            (payload[:-1], None, 10, 10, ValueError, "received=9, expected=10"),
        ):
            response = Response(body)
            response.headers = {} if declared is None else {"Content-Length": declared}
            with subtests.test(message=message), tempfile.TemporaryFile() as stream, patch.object(_registry_requests._OPENER, "open", return_value=response):
                with pytest.raises(error, match=message):
                    download(stream, size=locked, limit=limit)
                assert response.closed

        response = Response(payload)
        response.headers = {"Content-Length": " \t10 \t"}
        with tempfile.TemporaryFile() as stream, patch.object(_registry_requests._OPENER, "open", return_value=response):
            download(stream, size=len(payload))
            assert stream.read() == payload

        response = Response(payload)
        lengths = http.client.HTTPMessage()
        lengths.add_header("Content-Length", "10")
        lengths.add_header("Content-Length", "10")
        response.headers = lengths
        with tempfile.TemporaryFile() as stream, patch.object(_registry_requests._OPENER, "open", return_value=response):
            with pytest.raises(ValueError, match="ambiguous wheel Content-Length"):
                download(stream)
            assert stream.tell() == 0

        first, second = Response(b""), Response(payload)
        with (
            tempfile.TemporaryFile() as stream,
            patch.object(first, "read1", side_effect=[b"stale", ConnectionResetError()]),
            patch.object(_registry_requests.time, "sleep"),
            patch.object(_registry_requests._OPENER, "open", side_effect=[first, second]) as get,
        ):
            download(stream, size=len(payload), custom_index=False)
            assert get.call_count == 2
            assert first.closed and second.closed
            assert stream.read() == payload

        with (
            _dependency_limits.verification_budget(),
            patch.object(_dependency_limits, "MAX_TOTAL_DOWNLOAD", 19),
            patch.object(_registry_requests._OPENER, "open", side_effect=lambda *args, **kwargs: Response(payload)),
            tempfile.TemporaryFile() as stream,
        ):
            download(stream)
            with pytest.raises(ValueError, match=r"verification\.download_bytes.*observed=20, limit=19"):
                download(stream)

        for operation in ("write", "flush"):
            with (
                subtests.test(operation=operation),
                tempfile.TemporaryFile() as stream,
                patch.object(_registry_requests._OPENER, "open", return_value=Response(payload)) as get,
                patch.object(stream, operation, side_effect=OSError("disk full")),
                pytest.raises(ValueError, match="temporary wheel storage failed at 10 bytes: disk full"),
            ):
                download(stream, custom_index=False)
            get.assert_called_once()

    def test_public_wheel_recovers_only_authenticated_ranges_within_one_budget(self, subtests):
        payload = b"0123456789"
        url = FILE_URL + WHEEL
        tag = '"v1"'

        def response(body, status=200, **headers):
            item = Response(body)
            item.status = status
            item.headers = headers
            return item

        def full(body):
            return response(body, **{"ETag": tag, "Content-Length": "10"})

        def suffix(body, extent, **headers):
            return response(body, status=206, **{"Content-Range": extent, **headers})

        def run(parts, expected_requests, *, expected_error=None, budget=10, locked_size=10):
            with (
                subtests.test(parts=[item.status for item in parts], error=expected_error),
                tempfile.TemporaryFile() as spool,
                _dependency_limits.verification_budget(),
                patch.object(_dependency_limits, "MAX_TOTAL_DOWNLOAD", budget),
                patch.object(_registry_requests.time, "sleep"),
                patch.object(_registry_requests._OPENER, "open", side_effect=parts) as get,
            ):

                def download():
                    _registry_requests.download_wheel(
                        url, cast(BinaryIO, spool), package=PACKAGE, size=locked_size, digest=hashlib.sha256(payload).hexdigest(), limit=10, custom_index=False
                    )

                if expected_error is None:
                    download()
                    assert spool.read() == payload
                else:
                    with pytest.raises(ValueError, match=expected_error):
                        download()
                actual = []
                for call in get.call_args_list:
                    request = call.args[0]
                    assert request.full_url == url
                    actual.append((request.get_header("Range"), request.get_header("If-range")))
                assert actual == [(None, None) if offset is None else (f"bytes={offset}-", tag) for offset in expected_requests]
                assert all(item.closed for item in parts)

        run([full(payload[:3]), suffix(payload[3:6], "bytes 3-9/10"), suffix(payload[6:], "bytes 6-9/10")], [None, 3, 6])
        run([full(payload[:3]), suffix(payload[3:6], "bytes 3-5/10"), suffix(payload[6:], "bytes 6-9/10")], [None, 3, 6])
        run([response(payload, **{"Content-Range": "bytes 0-9/10"})], [None], expected_error="unexpected wheel Content-Range")
        run([full(payload[:3]), suffix(payload[3:], "bytes 3-9/10", **{"Content-Encoding": "gzip"})], [None, 3], expected_error="encoded wheel response")
        run([full(payload[:3]), full(payload)], [None, 3], budget=13)
        run([full(payload[:3]), full(payload)], [None, 3], expected_error="verification.download_bytes", budget=12)
        run([response(payload[:3], **{"Content-Length": "10", "ETag": 'W/"weak"'}), full(payload)], [None, None], budget=13)
        wire = Mock()
        wire.makefile.return_value = io.BytesIO(b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nETag: "v1"\r\n\r\n3\r\n012\r')
        interrupted = http.client.HTTPResponse(wire)
        interrupted.url = url
        interrupted.begin()
        run([interrupted, suffix(payload[3:], "bytes 3-9/10")], [None, 3], budget=len(payload))

        unknown = response(b"", ETag=tag)
        with patch.object(unknown, "read1", side_effect=[payload[:3], http.client.IncompleteRead(b"", 1)]):
            run([unknown, suffix(payload[3:], "bytes 3-9/10")], [None, 3], locked_size=None)

        run([full(payload[:3]), suffix(payload[3:], "bytes 3-9/11")], [None, 3], expected_error="wheel.download_bytes")
        run([response(payload[:3])], [None], expected_error="received=3, expected=10")
        for extent in ("bytes 2-8/10", "bytes */10"):
            run([full(payload[:3]), suffix(payload[3:], extent)], [None, 3], expected_error="range or validator|invalid wheel Content-Range")
        run([full(payload[:3]), suffix(payload[3:], "bytes 3-9/10", ETag='"v2"')], [None, 3], expected_error="range or validator")
        run([full(payload[:3]), suffix(b"changed", "bytes 3-9/10")], [None, 3], expected_error="SHA-256")
        run([full(payload[:3]), suffix(payload[3:], "bytes 3-9/10", **{"Content-Length": "8"})], [None, 3], expected_error="Content-Length differs")
        run([suffix(payload, "bytes 0-9/10")], [None], expected_error="unexpected status")

    def test_refused_range_uses_remaining_attempt_for_a_full_download(self):
        payload = b"0123456789"
        url = FILE_URL + WHEEL
        first, last = Response(payload[:3]), Response(payload)
        first.headers = {"Content-Length": "10", "ETag": '"v1"'}
        error_body = io.BytesIO()
        refusal = urllib.error.HTTPError(url, 416, "Range Not Satisfiable", http.client.HTTPMessage(), error_body)
        with (
            tempfile.TemporaryFile() as spool,
            patch.object(_registry_requests._OPENER, "open", side_effect=[first, refusal, last]) as get,
            patch.object(_registry_requests.time, "sleep"),
        ):
            _registry_requests.download_wheel(
                url, cast(BinaryIO, spool), package=PACKAGE, size=10, digest=hashlib.sha256(payload).hexdigest(), limit=10, custom_index=False
            )
            assert spool.read() == payload
            assert [call.args[0].get_header("Range") for call in get.call_args_list] == [None, "bytes=3-", None]
        assert first.closed and last.closed and error_body.closed

    def test_native_download_keeps_its_deadline_and_classifies_header_timeouts(self):
        payload = b"wheel"
        budgets = []

        def response(*args, **kwargs):
            remaining = _registry_requests._remaining.get()
            assert remaining is not None
            budgets.append(remaining())
            return Response(payload)

        def download(timeout):
            _registry_requests.download_wheel(
                FILE_URL + WHEEL,
                stream,
                package=PACKAGE,
                size=len(payload),
                digest=hashlib.sha256(payload).hexdigest(),
                limit=len(payload),
                custom_index=True,
                timeout_seconds=timeout,
            )

        with (
            io.BytesIO() as stream,
            patch.dict(os.environ, RRT_REGISTRY_TIMEOUT_SECONDS="180"),
            patch.object(_registry_requests.time, "monotonic", return_value=1.0),
        ):
            with patch.object(_registry_requests._OPENER, "open", side_effect=response):
                download(_dependency_limits.NATIVE_WHEEL.download_seconds)
                download(None)
            assert budgets == [1800, 180]
            for failure in (TimeoutError(), urllib.error.URLError(TimeoutError())):
                with patch.object(_registry_requests._OPENER, "open", side_effect=failure) as get:
                    with pytest.raises(registry.TransientRegistryError, match="total budget=1800s") as caught:
                        download(_dependency_limits.NATIVE_WHEEL.download_seconds)
                    assert caught.value.__cause__ is failure
                    get.assert_called_once()

    def test_stale_lock_check_precedes_registry_and_has_recovery_guidance(self):
        self.command.side_effect = subprocess.CalledProcessError(1, ["uv", "lock", "--check"], stderr="lock would change")
        with pytest.raises(ValueError, match="resolve and sync uv.lock"):
            check_release_dependencies(self.root)
        self.network.assert_not_called()

    def test_truncated_registry_responses_recommend_retrying_the_same_pins(self, subtests):
        before = snapshot(self.root)
        for stage in ("metadata", "wheel"):
            failure = http.client.IncompleteRead(b"partial", 42)
            self.network.side_effect = failure if stage == "metadata" else None
            fault = patch.object(Response, "read1", side_effect=failure) if stage == "wheel" else contextlib.nullcontext()
            with (
                subtests.test(stage=stage),
                fault,
                patch.object(_registry_requests._OPENER, "open", wraps=_registry_requests._OPENER.open) as opener,
                patch.object(_registry_requests.time, "sleep"),
            ):
                with pytest.raises(registry.TransientRegistryError, match="same checkout and pins") as caught:
                    check_release_dependencies(self.root)
                assert "truncated response body" in str(caught.value)
                with contextlib.redirect_stderr(io.StringIO()) as errors:
                    assert cli.main(["--root", str(self.root), "release", "dependencies"]) == 1
                assert "same checkout and pins" in errors.getvalue()
                assert "resolve and sync" not in errors.getvalue()
                assert "Traceback" not in errors.getvalue()
                if stage == "metadata":
                    opener.assert_not_called()
                else:
                    assert opener.call_count == 6  # API and CLI each exhaust three transport attempts.
        assert snapshot(self.root) == before

    def test_transient_dns_retries_read_only_and_exhaustion_blocks_evidence_creation(self):
        failure = urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "private resolver detail"))
        before = snapshot(self.root)
        with patch.dict(os.environ, RRT_REGISTRY_TIMEOUT_SECONDS="60"), patch("research_repo_tools._registry_requests.time.sleep") as wait:
            with patch.object(_registry_requests._OPENER, "open", side_effect=[failure, Response(self.wheel)]) as download:
                assert check_release_dependencies(self.root)[0].version == VERSION
            assert download.call_count == 2
            wait.assert_called_once_with(1)

            with patch.object(_registry_requests._OPENER, "open", side_effect=failure) as download:
                with pytest.raises(registry.TransientRegistryError, match="temporary DNS lookup failure") as rejected:
                    check_release_dependencies(self.root)
                assert "same checkout and pins" in str(rejected.value)
                assert "replace development" not in str(rejected.value)
                assert "private resolver detail" not in str(rejected.value)
                assert download.call_count == 3

            stdout, stderr = io.StringIO(), io.StringIO()
            output, github_output = self.root / "evidence.json", self.root / "github-output.txt"
            with (
                patch.object(_registry_requests._OPENER, "open", side_effect=failure) as download,
                patch("research_repo_tools.release_interfaces.create_evidence_manifest") as manifest,
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                arguments = [
                    "--root",
                    str(self.root),
                    "release",
                    "evidence",
                    "create",
                    "evidence.toml",
                    "--checkout",
                    str(self.root),
                    "--commit",
                    COMMIT,
                    "--version",
                    "1.0.0",
                    "--output",
                    str(output),
                    "--github-output",
                    str(github_output),
                    "--run-id",
                    "123",
                    "--attempt",
                    "2",
                ]
                assert cli.main(arguments) == 1
                manifest.assert_not_called()
            assert download.call_count == 3
            assert stdout.getvalue() == ""
            assert "commit, run and attempt" in stderr.getvalue()
        assert not output.exists()
        assert not github_output.exists()
        assert snapshot(self.root) == before

    def test_selected_packages_share_discovery_and_final_guard_rediscovers_identities(self):
        helper = self.installed / "helper-1.dist-info"
        helper.mkdir()
        (helper / "METADATA").write_bytes(f"Name: helper\nVersion: {VERSION}\n".encode())
        (helper / "RECORD").write_bytes(b"")
        other = self.installed / "other.egg-info"
        other.write_bytes(b"Name: other\nVersion: 1\n\n" + b"x" * 8000)
        manifest = self.manifest.replace("dev=[", f'dev=["helper=={VERSION}",')
        (self.root / "pyproject.toml").write_bytes(manifest.encode())
        package = self.lock[self.lock.index("[[package]]") :].replace(PACKAGE, "helper").replace("research_repo_tools", "helper")
        (self.root / "uv.lock").write_bytes((self.lock + package).encode())
        with (
            patch.object(_dependency_limits, "MAX_TOTAL_METADATA", 24000),
            patch.object(dependency_provenance, "_policy_identities", return_value=()),
            patch.object(dependency_provenance, "_published_wheel") as verify,
        ):
            identities = check_release_dependencies(self.root, packages=("helper",))
            assert {identity.name for identity in identities} == {"helper", PACKAGE}
            assert verify.call_count == 2

            def add_claim(*_args):
                other.write_bytes(b"Name: helper\nVersion: 1\n")

            verify.side_effect = add_claim
            with pytest.raises(ValueError, match="helper: expected exactly one installed distribution, found 2"):
                check_release_dependencies(self.root, packages=("helper",))

    def test_changed_manifest_during_proof_is_rejected(self):
        def download(*_args, **_kwargs):
            (self.root / "pyproject.toml").write_bytes(self.manifest.replace("==0.2.6", "==0.2.7").encode())
            return Response(self.wheel)

        with patch.object(_registry_requests._OPENER, "open", side_effect=download), pytest.raises(ValueError, match="changed during verification"):
            check_release_dependencies(self.root)

    def test_policy_is_selected_upstream_only_and_cannot_be_disabled_by_empty_override(self):
        with pytest.raises(ValueError, match="duplicate"):
            config.parse({"release": {"published-dependencies": [PACKAGE, "Research_Repo_Tools"]}}, root=self.root)
        (self.root / "pyproject.toml").write_bytes(self.manifest.replace('name="consumer"', f'name="{PACKAGE}"').encode())
        with pytest.raises(ValueError, match="package being released"):
            check_release_dependencies(self.root, packages=())
        (self.root / "pyproject.toml").write_bytes(
            self.manifest.replace('published-dependencies=["research-repo-tools"]', "published-dependencies=[]").encode()
        )
        (identity,) = check_release_dependencies(self.root)
        assert identity.name == PACKAGE
        self.network.assert_not_called()

    def test_release_intent_fails_before_reading_campaign_configuration(self, subtests):
        self.git()
        before = snapshot(self.root)
        for command in (
            ("release", "dependencies"),
            ("performance", "prepare", "missing.toml", "--release-intent"),
            ("performance", "release", "missing.toml", "--release-intent"),
            ("performance", "measure", "missing.toml", "--payload", "x", "--manifest", "y", "--release-intent"),
        ):
            with subtests.test(command=command), contextlib.redirect_stderr(io.StringIO()) as errors:
                assert cli.main(["--root", str(self.root), *command]) == 1
                assert "published registry dependency" in errors.getvalue()
        assert snapshot(self.root) == before
        self.network.assert_not_called()

    def test_release_entry_points_reject_development_before_policy_io_or_effects(self, subtests):
        self.git()
        common = ("--checkout", str(self.root), "--commit", COMMIT, "--version", "1.0.0", "--output", "result.json")
        commands = [
            ("release", "evidence", "verify", "missing.toml", *common),
            ("release", "evidence", "published", "missing.toml", *common, "--expected", "approved.json"),
            ("release", "evidence", "create", "missing.toml", *common, "--attempt", "1", "--run-id", "1"),
            (
                "release",
                "evidence",
                "candidate",
                "missing.toml",
                "--checkout",
                str(self.root),
                "--acquisition-sha256",
                "b" * 64,
                "--manifest",
                "manifest.json",
                "--output",
                "result.json",
                "--payload",
                "payload.json",
                "--policy",
                "candidate.json",
            ),
            ("release", "assets", "preflight", "missing.toml", "--checkout", str(self.root), "--commit", COMMIT, "--tag", "v1.0.0", "--output", "target.json"),
        ]
        before = snapshot(self.root)
        for command in commands:
            with subtests.test(command=command), contextlib.redirect_stderr(io.StringIO()) as errors:
                assert cli.main(["--root", str(self.root), *command]) == 1
                assert "published registry dependency" in errors.getvalue()
        assert snapshot(self.root) == before
        self.command.assert_not_called()
        self.network.assert_not_called()

    def test_candidate_usage_errors_precede_dependency_observation_and_policy_io(self, subtests):
        base = [
            "--root",
            str(self.root),
            "release",
            "evidence",
            "candidate",
            "missing.toml",
            "--checkout",
            str(self.root),
            "--acquisition-sha256",
            "b" * 64,
            "--manifest",
            "manifest.json",
            "--output",
            "result.json",
            "--payload",
            "payload.json",
            "--policy",
            "candidate.json",
        ]
        cases = (
            (["--attachment", "attachment.json"], "approval revalidation requires"),
            (["--target", "target.json"], "approval revalidation requires"),
            (["--attachment", "attachment.json", "--target", "target.json"], "approval revalidation requires"),
            (["--commit", COMMIT], "final commit requires --policy-output"),
            (["--output", "candidate.json"], "duplicate target paths"),
            (["--native-output", "manifest.json"], "duplicate target paths"),
        )
        before = snapshot(self.root)
        with (
            patch.object(dependency_provenance, "check_release_dependencies", side_effect=AssertionError("unexpected dependency pass")) as check,
            patch("research_repo_tools.release_interfaces._read_candidate_input", side_effect=AssertionError("unexpected handoff read")) as read,
        ):
            for options, diagnostic in cases:
                with subtests.test(options=options), contextlib.redirect_stderr(io.StringIO()) as errors:
                    assert cli.main([*base, *options]) == 1
                    assert diagnostic in errors.getvalue()
            check.assert_not_called()
            read.assert_not_called()
        assert snapshot(self.root) == before

    def test_public_asset_candidate_and_approval_apis_gate_before_network_or_writes(self):
        from research_repo_tools import candidate_reuse, release_assets, release_publishing

        self.git()
        settings = config.load(root=self.root)
        target = release_assets.ReleaseTarget("example/project", "v1.0.0", 1, COMMIT)
        callbacks = (
            lambda: release_assets.preflight_release_target(self.root, "example/project", "v1.0.0", COMMIT),
            lambda: release_assets.revalidate_release_target(self.root, target),
            lambda: release_assets.publish_release_asset(self.root, "example/project", "v1.0.0", self.root / "asset.tar.gz", target=target, publish=True),
            lambda: release_publishing.check_reviewed_release(settings, "v1.0.0", draft=True),
            lambda: release_publishing.verify_publication(settings, "v1.0.0"),
        )
        before = snapshot(self.root)
        for callback in callbacks:
            with pytest.raises(ValueError, match="published registry dependency"):
                callback()
        # The candidate gate precedes inspecting even a malformed untrusted handoff.
        untrusted: Any = None
        with pytest.raises(ValueError, match="published registry dependency"):
            candidate_reuse.verify_candidate_release(self.root, untrusted, untrusted, untrusted, untrusted, acquisition_sha256="b" * 64)
        assert snapshot(self.root) == before
        self.network.assert_not_called()

    def test_ordinary_acquisition_does_not_inherit_release_rejection(self):
        self.git()
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            assert cli.main(["--root", str(self.root), "performance", "prepare", "missing.toml"]) == 1
        assert "published registry dependency" not in errors.getvalue()
        assert "missing.toml" in errors.getvalue()
        self.network.assert_not_called()

    def test_public_performance_and_candidate_apis_enforce_standalone_dependency_policy(self):
        from research_repo_tools import candidate_reuse, performance_release

        self.git()
        manifest = self.root / "pyproject.toml"
        manifest.write_bytes(manifest.read_bytes().replace(b'published-dependencies=["research-repo-tools"]', b"published-dependencies=[]"))
        policy = self.root / "policy.toml"
        policy.write_bytes(b'[release]\npublished-dependencies=["research-repo-tools"]\n')
        dependencies = config.load(policy, root=self.root).release.published_dependencies
        with pytest.raises(ValueError, match="source overrides"):
            check_release_dependencies(self.root)
        # The gate must reject the Git dependency before inspecting campaign or
        # candidate inputs. No external policy selection lives in the manifest.
        untrusted: Any = None
        callbacks = (
            lambda: performance_release.prepare_performance(self.root, untrusted, release_intent=True, dependencies=dependencies),
            lambda: performance_release.measure_release(self.root, untrusted, release_intent=True, dependencies=dependencies),
            lambda: candidate_reuse.verify_candidate_release(
                self.root, untrusted, untrusted, untrusted, untrusted, acquisition_sha256="b" * 64, dependencies=dependencies
            ),
        )
        before = snapshot(self.root)
        for callback in callbacks:
            with pytest.raises(ValueError, match="published registry dependency"):
                callback()
        assert snapshot(self.root) == before
        self.command.assert_not_called()
        self.network.assert_not_called()

    def test_mandatory_python_minimum_preserves_non_inheriting_local_artifact_consumers(self):
        source = self.manifest + '[tool.uv.sources]\nresearch-repo-tools={path="../local package.whl"}\n'
        (self.root / "pyproject.toml").write_bytes(source.encode())
        before = snapshot(self.root)
        with patch.object(python_baseline, "baseline", return_value=python_baseline.PythonBaseline(">=3.15", "3.15", VERSION)):
            python_baseline.check_minimum(self.root)
        with pytest.raises(ValueError, match="published registry dependency"):
            check_release_dependencies(self.root)
        assert snapshot(self.root) == before
        self.network.assert_not_called()

    def test_installed_cli_rejects_release_pin_without_mutating_inputs(self):
        self.git()
        before = snapshot(self.root)
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-m", "research_repo_tools", "--root", str(self.root), "release", "dependencies"],
            cwd=self.root,
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
        assert result.returncode == 1, result.stderr
        assert "published registry dependency" in result.stderr
        assert snapshot(self.root) == before

    def normal_environment(self, environment):
        # A fresh native venv exercises Windows Scripts and POSIX bin paths,
        # isolated UTF-8 transport and Unicode parent directories without Git.
        venv.EnvBuilder(with_pip=False, symlinks=sys.platform != "win32").create(environment)
        python = environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        output = subprocess.run(
            [str(python), "-I", "-X", "utf8", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], check=True, capture_output=True, encoding="utf-8"
        )
        site = Path(output.stdout.strip())
        for name, data in self.contents.items():
            path = site / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        # Preserve the real command transport only for the metadata-only probe.
        original_run = subprocess.run

        def execute(command, args, **kwargs):
            if Path(command).stem == "uv":
                return subprocess.CompletedProcess([], 0, "", "")
            return original_run([command, *args], cwd=kwargs["cwd"], check=True, capture_output=True, encoding="utf-8")

        self.command.side_effect = execute
        return site

    def test_normal_environment_requires_explicit_isolation_before_registry_access(self, subtests):
        environment = self.root / ".venv"
        self.normal_environment(environment)
        configuration = environment / "pyvenv.cfg"
        for payload in (b"home = interpreter\n", b" include-system-site-packages\t=\ttrue\n", b"include-system-site-packages =\n"):
            with subtests.test(configuration=payload):
                configuration.write_bytes(payload)
                before = snapshot(self.root)
                with pytest.raises(ValueError, match="include-system-site-packages explicitly set to false"):
                    check_release_dependencies(self.root)
                assert snapshot(self.root) == before
                self.network.assert_not_called()
        configuration.write_bytes(b" \tINCLUDE-SYSTEM-SITE-PACKAGES\t=\tFaLsE \r\n")
        assert check_release_dependencies(self.root)

    def test_normal_environment_is_observed_even_when_python_symlinks_match(self):
        site = self.normal_environment(self.root / ".venv")
        (site / "research_repo_tools/__init__.py").write_bytes(b"# different normal environment, identical version\n")
        with pytest.raises(ValueError, match="runtime bytes differ"):
            check_release_dependencies(self.root)

    def test_observation_never_executes_consumer_environment_startup(self):
        site = self.normal_environment(self.root / ".venv")
        marker = self.root / "executed.txt"
        (site / "consumer.pth").write_bytes(f"import pathlib; pathlib.Path({str(marker)!r}).write_bytes(b'executed')\n".encode())
        # The canonical policy now rejects unrecognized hooks in addition to
        # preserving the metadata probe's existing no-execution guarantee.
        with pytest.raises(ValueError, match="startup hooks"):
            check_release_dependencies(self.root)
        assert not marker.exists(), "release observation executed consumer startup code"

    def test_each_verification_path_reuses_wheel_bytes_but_a_later_check_reacquires(self):
        self.normal_environment(self.root / ".venv")
        with patch.object(_registry_requests._OPENER, "open", side_effect=lambda *_args, **_kwargs: Response(self.wheel)) as download:
            check_release_dependencies(self.root)
            # Legacy selection and the full policy graph both verify the wheel;
            # the legacy normal/isolated pair still shares one download.
            assert download.call_count == 2
            check_release_dependencies(self.root)
            assert download.call_count == 4

    def test_custom_uv_environment_cannot_hide_same_version_drift(self):
        environment = self.root / "custom env"
        site = self.normal_environment(environment)
        (site / "research_repo_tools/__init__.py").write_bytes(b"# unreleased normal environment\n")
        with patch.dict(os.environ, {"UV_PROJECT_ENVIRONMENT": str(environment)}):
            with pytest.raises(ValueError, match="runtime bytes differ"):
                check_release_dependencies(self.root)

    def test_git_lock_query_rejects_unrecognized_blank_fields(self):
        self.git()
        lock = self.root / "uv.lock"
        lock.write_bytes(lock.read_bytes().replace(b"#", b"&branch=#"))
        with pytest.raises(ValueError, match="locked Git URL"):
            check_development_dependency(self.root)

    def test_malformed_project_name_uses_the_public_error_contract(self):
        (self.root / "pyproject.toml").write_bytes(self.manifest.replace('name="consumer"', "name=7").encode())
        with pytest.raises(ValueError, match="project.name"):
            check_release_dependencies(self.root)

    def test_lock_fixture_ignores_inherited_project_selectors_before_mutation(self):
        external = self.root / "external"
        external.mkdir()
        sentinel = external / "uv.lock"
        sentinel.write_bytes(b"unrelated lock\n")
        inherited = dict.fromkeys(("UV_PROJECT", "UV_WORKING_DIR", "UV_PROJECT_ENVIRONMENT", "UV_CONFIG_FILE", "UV_FROZEN"), str(external))

        class Intercepted(Exception):
            pass

        def intercept(command, **kwargs):
            assert command[:7] == ["uv", "--no-config", "--directory", str(self.root), "--project", str(self.root), "lock"]
            assert kwargs["cwd"] == self.root
            assert not any(name.upper().startswith("UV_") for name in kwargs["env"])
            assert command[-2:] == ["--python", sys.executable]
            assert "--no-cache" in command
            raise Intercepted

        with (
            patch.dict(os.environ, inherited),
            patch.object(self, "normal_environment", return_value=self.root / "site"),
            patch.object(subprocess, "run", side_effect=intercept),
            pytest.raises(Intercepted),
        ):
            self.test_lock_check_uses_the_observed_root_and_trusted_interpreter()
        assert sentinel.read_bytes() == b"unrelated lock\n"

    def test_lock_check_uses_the_observed_root_and_trusted_interpreter(self):
        # A real uv check must neither follow inherited project selectors nor
        # execute the consumer environment's startup hooks during discovery.
        site = self.normal_environment(self.root / ".venv")
        (self.root / "pyproject.toml").write_bytes(b'[project]\nname="consumer"\nversion="1.0.0"\nrequires-python=">=3.15"\n')
        (self.root / "uv.lock").unlink()
        environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("UV_") and key not in {"VIRTUAL_ENV", "CONDA_PREFIX"}}
        subprocess.run(
            [
                "uv",
                "--no-config",
                "--directory",
                str(self.root),
                "--project",
                str(self.root),
                "lock",
                "--no-cache",
                "--offline",
                "--no-python-downloads",
                "--python",
                sys.executable,
            ],
            cwd=self.root,
            env=environment,
            check=True,
            capture_output=True,
            timeout=30,
        )
        marker = self.root / "startup.txt"
        (site / "consumer.pth").write_bytes(f"import pathlib; pathlib.Path({str(marker)!r}).write_bytes(b'executed')\n".encode())
        before = snapshot(self.root)

        def execute(command, args, **kwargs):
            return subprocess.run([str(command), *args], **kwargs, check=True, capture_output=True, encoding="utf-8")

        self.command.side_effect = execute
        with patch.dict(os.environ, {"UV_PROJECT": str(self.root / "missing"), "UV_WORKING_DIR": str(self.root / "missing"), "UV_FROZEN": "true"}):
            dependency_provenance._check_lock(self.root)
        assert not marker.exists()
        assert snapshot(self.root) == before

    def test_registry_byte_sizes_must_be_integers(self):
        self.inventory["urls"][0]["size"] = float(len(self.wheel))
        with pytest.raises(ValueError, match="differs from PyPI"):
            check_release_dependencies(self.root)
