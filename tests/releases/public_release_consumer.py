"""Installed release-policy contract tests using only supported package imports."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from research_repo_tools.cli import main
from research_repo_tools.files import RecoveryError
from research_repo_tools.measurement import resolve_revision
from research_repo_tools.release_assets import ReleaseTarget
from research_repo_tools.release_metadata import workspace_member_manifests
from research_repo_tools.release_tags import resolve_semver_tag, validate_semver
from research_repo_tools.releases import (
    FixedValue,
    ReleaseAdapter,
    ReleaseContext,
    ReleasePolicy,
    ReleaseRule,
    ReleaseSource,
    ReleaseValidationError,
    StaleReleasePlanError,
    apply_release,
    check_release,
    discover_release,
    plan_release,
    published_releases,
)
from tests.doubles import attribute, raises, returns, substitute, temporary_mapping
from tests.fixture_environment import cargo_environment, uv_environment
from tests.fixtures import link_directory, snapshot

DOI = "10.5281/zenodo.20033111"


def policy() -> ReleasePolicy:
    return ReleasePolicy(
        required_files=("Cargo.lock", "pyproject.toml", "uv.lock", "CITATION.cff", "CHANGELOG.md", "README.md", "REFERENCES.md"),
        exclude=("docs/evidence/**",),
        rules=(
            ReleaseRule("CITATION.cff", r"^doi: (?P<value>\S+)$", replacement=FixedValue(DOI)),
            ReleaseRule("README.md", r"\[!\[DOI\]\([^)]*\)\]\(https://doi.org/(?P<value>[^)]+)\)", replacement=FixedValue(DOI)),
            ReleaseRule("REFERENCES.md", r"^- DOI: <https://doi.org/(?P<value>[^>]+)>$", replacement=FixedValue(DOI)),
            ReleaseRule(
                "README.md",
                r"https://github.com/example/consumer/blob/(?P<value>[^/]+)/[^\s)]+",
                replacement=ReleaseSource.TAG,
                exclude=r"/docs/(?:PERFORMANCE\.md|archive/performance/)",
            ),
            ReleaseRule("docs/RELEASING.md", r"just performance-release (?P<value>v\S+) v\S+", replacement=ReleaseSource.TAG),
            ReleaseRule("docs/RELEASING.md", r"just performance-release v\S+ (?P<value>v\S+)", replacement=ReleaseSource.PREVIOUS_TAG),
        ),
    )


class TestReleaseTags:
    @pytest.mark.parametrize("tag", ["v1.2.3-rc.1", "v1.2.3+build.1", "v1.2.3-rc.1+build.007"])
    def test_historical_tags_do_not_change_measurement_or_publication(self, tmp_path, tag):
        with substitute("subprocess.run", raises(AssertionError("unexpected Git lookup"))):
            assert validate_semver(tag) is None
            with pytest.raises(ValueError, match="canonical stable tag"):
                resolve_revision(tmp_path, tag)
            with pytest.raises(ValueError, match="stable"):
                ReleaseTarget("example/project", tag, 1, "a" * 40)

    @pytest.mark.parametrize("tag", ["HEAD", "1.2.3", "v01.2.3", "v1.2.3-rc.01", "v1.2.3-rc_1", "v1.2.3+build..1", "v1.2.3-rc.1+", "v1.2.3^0", "v1.2.3\n"])
    def test_noncanonical_tags_fail_before_git(self, tmp_path, tag):
        with substitute("subprocess.run", raises(AssertionError("unexpected Git lookup"))):
            with pytest.raises(ValueError, match="SemVer"):
                validate_semver(tag)
            with pytest.raises(ValueError, match="SemVer"):
                resolve_semver_tag(tmp_path, tag)

    def test_only_local_objects_and_full_commit_ids_are_accepted(self, tmp_path, monkeypatch, subtests):
        monkeypatch.setenv("GIT_NO_LAZY_FETCH", "0")
        tag = "v1.2.3-rc.1+build.007"
        annotation = "a" * 64

        def git(command, *, cwd, env, **kwargs):
            assert cwd == tmp_path
            assert env["GIT_NO_LAZY_FETCH"] == "1"
            assert "--no-replace-objects" in command
            if command[-4:] == ["show-ref", "--verify", "--hash", f"refs/tags/{tag}"]:
                return subprocess.CompletedProcess(command, 0, annotation.encode() + b"\n", b"")
            assert command[-3:] == ["rev-parse", "--verify", f"{annotation}^{{commit}}"]
            return subprocess.CompletedProcess(command, 0, output + b"\n", b"")

        with substitute("subprocess.run", git):
            output = b"b" * 64
            assert resolve_semver_tag(tmp_path, tag) == output.decode()
            for output in (b"b" * 12, b"b" * 41, b"B" * 40, b"g" * 64, b"b" * 40 + b"\n" + b"c" * 40):
                with subtests.test(output=output), pytest.raises(ValueError, match="invalid resolved revision"):
                    resolve_semver_tag(tmp_path, tag)


class TestReleaseConsumer:
    @pytest.fixture(autouse=True)
    def prepare_release_consumer(self, resources) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="release-api-")
        resources.callback(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "consumer café"
        resources.enter_context(temporary_mapping(os.environ, cargo_environment(self.root.parent / "cargo-home"), clear=True))
        self.root.mkdir()
        self.policy = policy()
        files = {
            "Cargo.toml": '[package]\nname = "consumer"\nversion = "1.2.3"\n',
            "Cargo.lock": 'version = 4\n[[package]]\nname = "consumer"\nversion = "1.2.3"\n',
            "pyproject.toml": '[project]\nname = "consumer-tools"\nversion = "1.2.3"\n',
            "uv.lock": 'version = 1\n[[package]]\nname = "consumer-tools"\nversion = "1.2.3"\nsource = { virtual = "." }\n',
            "CITATION.cff": f"cff-version: 1.2.0\nversion: 1.2.3\ndoi: {DOI}\ndate-released: 2026-09-01\n",
            "CHANGELOG.md": "# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Previous.\n",
            "README.md": f"[![DOI](badge)](https://doi.org/{DOI})\n"
            "[source](https://github.com/example/consumer/blob/v1.2.3/src/lib.rs)\n"
            "[measured](https://github.com/example/consumer/blob/v1.1.0/docs/PERFORMANCE.md)\n"
            "[archive](https://github.com/example/consumer/blob/v1.0.0/docs/archive/performance/report.md)\n",
            "REFERENCES.md": f"- DOI: <https://doi.org/{DOI}>\n",
            "docs/RELEASING.md": "just performance-release v1.2.3 v1.2.2\n",
            "docs/evidence/measured.md": 'consumer = "0.9.0"\njust performance-release v0.9.0 v0.8.0\n',
            "docs/archive/old.md": 'consumer = "0.1.0"\n',
            "evidence.json": '{"measured": "1.1.0", "release": "1.2.3"}\n',
        }
        for name, text in files.items():
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.replace("\n", "\r\n").encode())
        # Rules use end-of-line anchors; tolerate the preserved CRLF bytes.
        self.policy = replace(self.policy, rules=tuple(replace(rule, pattern=rule.pattern.replace("$", r"\r?$")) for rule in self.policy.rules))

    @pytest.mark.parametrize("explicit,redirect", [(False, "native"), (True, "native"), (False, "workflow"), (False, "custom"), (False, "adapter")])
    def test_nested_release_selection_survives_discovery_and_planning(self, tmp_path, explicit, redirect):
        class ExplicitPolicy(ReleasePolicy):
            def __bool__(self):
                return False

        (tmp_path / "crate").mkdir()
        (tmp_path / "crate/Cargo.toml").write_bytes(b'[package]\nname="sample"\nversion="1.2.3"\n')
        (tmp_path / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Previous.\n")
        (tmp_path / "pyproject.toml").write_bytes(
            b'[tool.research-repo-tools.publishing]\nregistry="crates-io"\npackage="sample"\nrepository="example/project"\n'
            b'required-checks=[{name="native",app-id=15368}]\n'
        )
        (tmp_path / "tooling").mkdir()
        workflow = tmp_path / "tooling/release-workflow.toml"
        native = tmp_path / "tooling/release-evidence.toml"
        custom = tmp_path / "tooling/alternate.toml"
        selection = b'schema=1\nnative-policy="tooling/alternate.toml"\n'
        if redirect == "custom":
            workflow.write_bytes(selection)
            native = custom
        native.write_bytes(
            b'schema=1\nrepository="example/project"\npackage="sample"\nworkflow=".github/workflows/ci.yml"\nworkflow-name="CI"\n'
            b'artifact-prefix="crate-"\nguarantee="cargo-archive"\npackage-kind="cargo"\npath-in-vcs="crate"\n'
            b'jobs=[{name="native",steps=["Test"]}]\n'
        )
        selected = ExplicitPolicy(package_path="crate", package_kind="cargo") if explicit else None
        assert discover_release(tmp_path, policy=selected).package.name == "sample"
        candidate = plan_release(tmp_path, "v1.2.4", previous_tag="v1.2.3", policy=selected)
        assert [edit.path.as_posix() for edit in candidate.edits] == ["crate/Cargo.toml"]
        assert b"1.2.4" in candidate.edits[0].after

        (tmp_path / "other").mkdir()
        manifest = tmp_path / "crate/Cargo.toml"
        (tmp_path / "other/Cargo.toml").write_bytes(manifest.read_bytes())
        redirected = native.read_bytes().replace(b'path-in-vcs="crate"', b'path-in-vcs="other"')
        if redirect == "adapter":
            before = snapshot(tmp_path)
            adapter = ReleaseAdapter(prepare=lambda *_: {"tooling/release-evidence.toml": redirected})
            with pytest.raises(ReleaseValidationError, match="configured release package"):
                plan_release(tmp_path, "v1.2.4", previous_tag="v1.2.3", adapter=adapter)
            assert snapshot(tmp_path) == before
            return
        if redirect == "workflow":
            custom.write_bytes(redirected)
            workflow.write_bytes(selection)
        else:
            native.write_bytes(redirected)
        assert discover_release(tmp_path).policy.package_path == "other"
        if explicit:
            apply_release(candidate)
            assert manifest.read_bytes() == candidate.edits[0].after
            assert (tmp_path / "other/Cargo.toml").read_bytes() == candidate.edits[0].before
        else:
            before = snapshot(tmp_path)
            with pytest.raises(StaleReleasePlanError):
                apply_release(candidate)
            assert snapshot(tmp_path) == before

    @pytest.mark.parametrize("name", ["pyproject.toml", "CITATION.cff"])
    def test_adapter_cannot_undo_the_release_target(self, tmp_path, name):
        (tmp_path / "pyproject.toml").write_bytes(b'[project]\nname="sample"\nversion="1.2.3"\n')
        (tmp_path / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Previous.\n")
        if name == "CITATION.cff":
            (tmp_path / name).write_bytes(b"cff-version: 1.2.0\nversion: 1.2.3\ndate-released: 2026-09-01\n")
        original = snapshot(tmp_path)
        restored = (tmp_path / name).read_bytes()
        if name == "CITATION.cff":
            restored = restored.replace(b"1.2.3", b"1.2.4")
        adapter = ReleaseAdapter(prepare=lambda *_: {name: restored})
        with pytest.raises(ReleaseValidationError, match="expected"):
            plan_release(tmp_path, "v1.2.4", previous_tag="v1.2.3", release_date="2026-10-01", adapter=adapter)
        assert snapshot(tmp_path) == original

    @pytest.mark.parametrize("pattern", ["absent", "absent/crates/*"])
    def test_missing_workspace_member_names_the_unmatched_pattern(self, tmp_path, pattern):
        (tmp_path / "Cargo.toml").write_bytes(f'[workspace]\nmembers=["{pattern}"]\n'.encode())
        with pytest.raises(ValueError, match="workspace member not found") as error:
            workspace_member_manifests(tmp_path, checkout=tmp_path)
        assert pattern in str(error.value)

    def test_workspace_expansion_rejects_a_partially_unreadable_inventory(self, tmp_path, monkeypatch):
        (tmp_path / "Cargo.toml").write_bytes(b'[package]\nname="root"\nversion="1.2.3"\n[workspace]\nmembers=["groups/*/packages/*"]\n')
        (tmp_path / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Previous.\n")
        for group in ("first", "second"):
            package = tmp_path / "groups" / group / "packages" / group
            package.mkdir(parents=True)
            (package / "Cargo.toml").write_bytes(f'[package]\nname="{group}"\nversion="1.2.3"\n'.encode())
        blocked = tmp_path / "groups/second/packages"
        assert blocked / "second/Cargo.toml" in workspace_member_manifests(tmp_path, checkout=tmp_path)
        scan = os.scandir

        def fail_one_branch(path):
            if path == blocked or path == str(blocked):
                raise PermissionError("workspace directory unavailable")
            return scan(path)

        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", fail_one_branch)
            with pytest.raises(PermissionError, match="workspace directory unavailable"):
                workspace_member_manifests(tmp_path, checkout=tmp_path)

    def test_selected_cargo_member_updates_its_version_source_and_shared_lock(self, subtests) -> None:
        for inherited in (False, True):
            with subtests.test(inherited=inherited), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                owner = root / "rust"
                owner.mkdir()
                manifest = owner / "Cargo.toml"
                manifest.write_bytes(
                    b'[workspace]\nmembers=["crates/*", "crates/independent", "crates/peer/Cargo.toml"]\nexclude=["crates/*", "crates/independent"]\n'
                    b'resolver="2"\n[workspace.package]\nversion="1.2.3"\n'
                )
                (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Ready.\n")
                selected = owner / "crates" / "example" / "Cargo.toml"
                for name, version in (
                    ("example", "version.workspace=true" if inherited else 'version="1.2.3"'),
                    ("peer", "version.workspace=true"),
                    ("independent", 'version="0.9.0"'),
                ):
                    crate = owner / "crates" / name
                    (crate / "src").mkdir(parents=True)
                    (crate / "src/lib.rs").write_bytes(b"")
                    (crate / "Cargo.toml").write_bytes(f'[package]\nname="{name}"\n{version}\nedition="2021"\n'.encode())
                (owner / "crates/ordinary.txt").write_bytes(b"an ordinary file matched by the members glob")
                independent = owner / "crates/independent"
                support = independent / "support"
                (support / "src").mkdir(parents=True)
                (support / "src/lib.rs").write_bytes(b"")
                (support / "Cargo.toml").write_bytes(b'[package]\nname="support"\nversion.workspace=true\nedition="2021"\n')
                with (independent / "Cargo.toml").open("ab") as stream:
                    stream.write(b'[dependencies]\nsupport={path="support"}\n')
                subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=owner, capture_output=True, check=True, timeout=30)
                lock = owner / "Cargo.lock"
                original = lock.read_bytes()
                assert not (selected.parent / "Cargo.lock").exists()
                policy = ReleasePolicy(package_path="rust/crates/example", package_kind="cargo")
                assert check_release(root, policy=policy).ok
                lock.write_bytes(original.replace(b'name = "example"\nversion = "1.2.3"', b'name = "example"\nversion = "0.1.0"'))
                assert not check_release(root, policy=policy).ok
                lock.write_bytes(original)
                plan = plan_release(root, "v1.2.4", policy=policy, previous_tag="v1.2.3")
                assert plan.discovery.package.name == "example"
                edits = {edit.path for edit in plan.edits}
                assert lock.relative_to(root) in edits
                assert (manifest if inherited else selected).relative_to(root) in edits
                assert (selected if inherited else manifest).relative_to(root) not in edits
                apply_release(plan)
                versions = {entry["name"]: entry["version"] for entry in tomllib.loads(lock.read_text(encoding="utf-8"))["package"]}
                shared = "1.2.4" if inherited else "1.2.3"
                assert versions == {"example": "1.2.4", "peer": shared, "independent": "0.9.0", "support": shared}
                resolved = subprocess.run(
                    ["cargo", "metadata", "--locked", "--offline", "--format-version", "1"], cwd=selected.parent, capture_output=True, check=True, timeout=30
                )
                metadata = json.loads(resolved.stdout)
                members = {Path(pkg["manifest_path"]).relative_to(root) for pkg in metadata["packages"] if pkg["id"] in metadata["workspace_members"]}
                assert {path for path in plan.discovery.files if path.name == "Cargo.toml"} == members | {manifest.relative_to(root)}

    def test_cargo_workspace_matches_wildcard_case_and_manifest_exclusions(self) -> None:
        from research_repo_tools.release_metadata import workspace_member_manifests

        root = self.root / "workspace"
        crate = root / "Crates/app-core"
        helper = root / "vendor/helper"
        for directory, name in ((root, "example"), (crate, "app-core"), (helper, "helper")):
            (directory / "src").mkdir(parents=True)
            (directory / "src/lib.rs").write_bytes(b"")
            (directory / "Cargo.toml").write_bytes(f'[package]\nname="{name}"\nversion="1.2.3"\nedition="2021"\n'.encode())
        (crate.parent / "APP-notes").mkdir()
        # Cargo uses native filesystem lookup for the literal component.
        prefix = "crates" if (root / "crates").is_dir() else "Crates"
        with (root / "Cargo.toml").open("ab") as stream:
            stream.write(f'[workspace]\nmembers=["{prefix}/app-*","vendor/*"]\nexclude=["vendor/helper/Cargo.toml"]\n'.encode())
            stream.write(b'[dependencies]\nhelper={path="vendor/helper"}\n')
        with (helper / "Cargo.toml").open("ab") as stream:
            stream.write(b"[workspace]\n")
        cargo = subprocess.run(["cargo", "metadata", "--offline", "--no-deps", "--format-version", "1"], cwd=root, capture_output=True, check=True, timeout=30)
        metadata = json.loads(cargo.stdout)
        members = {pkg["name"]: Path(pkg["manifest_path"]) for pkg in metadata["packages"] if pkg["id"] in metadata["workspace_members"]}
        assert set(members) == {"example", "app-core"}
        selected = workspace_member_manifests(root, checkout=root)
        assert len(selected) == 1
        assert selected[0].samefile(members["app-core"])

    def test_implicit_cargo_members_and_packaged_root_python_share_release_metadata(self) -> None:
        (self.root / "Cargo.toml").write_bytes(
            b'[package]\nname="root"\nversion="0.4.0"\nedition="2021"\n'
            b'[workspace]\nexclude=["excluded"]\n[workspace.package]\nversion="1.2.3"\n'
            b'[workspace.dependencies]\npeer={path="peer"}\nunused={path="unused"}\n'
            b'[dependencies]\npeer.workspace=true\nexcluded={path="excluded/nested"}\n'
        )
        for name, version in (
            ("peer", "version.workspace=true"),
            ("leaf", "version.workspace=true"),
            ("excluded", 'version="0.4.0"'),
            ("unused", 'version="0.4.0"'),
        ):
            directory = self.root / ("excluded/nested" if name == "excluded" else name)
            (directory / "src").mkdir(parents=True)
            (directory / "src/lib.rs").write_bytes(b"")
            dependency = '[dependencies]\nleaf={path="../leaf"}\n' if name == "peer" else ""
            (directory / "Cargo.toml").write_bytes(f'[package]\nname="{name}"\n{version}\nedition="2021"\n{dependency}'.encode())
        (self.root / "src").mkdir()
        (self.root / "src/lib.rs").write_bytes(b"")
        lock = self.root / "Cargo.lock"
        lock.unlink()
        policy = ReleasePolicy(package_path="leaf", package_kind="cargo")
        # Membership resolution works before a lockfile exists and checking never creates one.
        project = self.root / "pyproject.toml"
        original = project.read_bytes() + b'\n[build-system]\nrequires=["hatchling"]\nbuild-backend="hatchling.build"\n'
        project.write_bytes(original)
        assert check_release(self.root, policy=policy).ok
        assert not lock.exists()
        subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=self.root, capture_output=True, check=True, timeout=30)
        resolved = subprocess.run(
            ["cargo", "metadata", "--locked", "--offline", "--no-deps", "--format-version", "1"], cwd=self.root, capture_output=True, check=True, timeout=30
        )
        metadata = json.loads(resolved.stdout)
        members = {Path(pkg["manifest_path"]).relative_to(self.root) for pkg in metadata["packages"] if pkg["id"] in metadata["workspace_members"]}
        assert members == {Path("Cargo.toml"), Path("peer/Cargo.toml"), Path("leaf/Cargo.toml")}
        registry = b'\n[[package]]\nname = "leaf"\nversion = "0.7.0"\nsource = "registry+https://github.com/rust-lang/crates.io-index"\n'
        lock.write_bytes(lock.read_bytes() + registry)
        project.write_bytes(original.replace(b"1.2.3", b"0.8.0"))
        assert not check_release(self.root, policy=policy).ok
        project.write_bytes(project.read_bytes() + b"[tool.uv]\npackage=false\n")
        assert check_release(self.root, policy=policy).ok
        project.write_bytes(original)
        uv_lock = self.root / "uv.lock"
        original_uv_lock = uv_lock.read_bytes()
        uv_lock.write_bytes(original_uv_lock.replace(b"1.2.3", b"0.8.0"))
        assert not check_release(self.root, policy=policy).ok
        uv_lock.write_bytes(original_uv_lock)
        plan = plan_release(self.root, "v1.2.4", policy=policy, previous_tag="v1.2.3")
        assert {path for path in plan.discovery.files if path.name == "Cargo.toml"} == members
        apply_release(plan)
        versions = {entry["name"]: entry["version"] for entry in tomllib.loads(lock.read_text(encoding="utf-8"))["package"] if "source" not in entry}
        assert versions == {"root": "0.4.0", "excluded": "0.4.0", "peer": "1.2.4", "leaf": "1.2.4"}
        assert registry in lock.read_bytes()
        assert project.read_bytes() == original.replace(b"1.2.3", b"1.2.4")
        assert uv_lock.read_bytes() == original_uv_lock.replace(b"1.2.3", b"1.2.4")
        assert not (self.root / "leaf/Cargo.lock").exists()

    def test_explicit_cargo_workspace_can_be_a_sibling_inside_the_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            owner, selected = root / "workspace", root / "member"
            owner.mkdir()
            (selected / "src").mkdir(parents=True)
            (selected / "src/lib.rs").write_bytes(b"")
            (owner / "Cargo.toml").write_bytes(b'[workspace]\nmembers=["../member"]\nresolver="2"\n[workspace.package]\nversion="1.2.3"\n')
            (selected / "Cargo.toml").write_bytes(b'[package]\nname="member"\nversion.workspace=true\nworkspace="../workspace"\n')
            (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Ready.\n")
            subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=selected, capture_output=True, check=True, timeout=30)
            policy = ReleasePolicy(package_path="member", package_kind="cargo")
            plan = plan_release(root, "v1.2.4", policy=policy, previous_tag="v1.2.3")
            assert {edit.path for edit in plan.edits} == {Path("workspace/Cargo.toml"), Path("workspace/Cargo.lock")}
            apply_release(plan)
            subprocess.run(["cargo", "metadata", "--locked", "--offline", "--format-version", "1"], cwd=selected, capture_output=True, check=True, timeout=30)

    def test_selected_python_member_updates_its_workspace_lock(self) -> None:
        owner = self.root / "python"
        member = owner / "packages" / "app"
        member.mkdir(parents=True)
        (owner / "pyproject.toml").write_bytes(b'[tool.uv.workspace]\nmembers=["packages/*"]\n')
        env = uv_environment(self.root.parent / "uv-cache")
        env["UV_PYTHON_DOWNLOADS"] = "never"
        for directory, name, version in ((member, "Example.App", "1.2.3"), (owner / "packages" / "other", "other", "0.9.0")):
            directory.mkdir(exist_ok=True)
            (directory / "pyproject.toml").write_bytes(
                f'[project]\nname="{name}"\nversion="{version}"\nrequires-python=">=3.11"\n[tool.uv]\npackage=true\n'.encode()
            )
        lock_cmd = ["uv", "lock", "--offline", "--python", sys.executable]
        subprocess.run(lock_cmd, cwd=member, env=env, capture_output=True, check=True, timeout=60)
        assert not (member / "uv.lock").exists()
        lock = owner / "uv.lock"
        original = lock.read_bytes()
        entries = tomllib.loads(original.decode())["package"]
        assert {"name": "example-app", "version": "1.2.3", "source": {"editable": "packages/app"}} in entries
        policy = ReleasePolicy(package_path="python/packages/app", package_kind="python")
        lock.write_bytes(original.replace(b'"1.2.3"', b'"0.8.0"'))
        assert not check_release(self.root, policy=policy).ok
        lock.write_bytes(original.replace(b'editable = "packages/app"', b'editable = "elsewhere"'))
        with pytest.raises(ValueError, match="exactly one.*found 0"):
            check_release(self.root, policy=policy)
        lock.write_bytes(original)
        unrelated = (self.root / "uv.lock").read_bytes()
        plan = plan_release(self.root, "v1.2.4", policy=policy, previous_tag="v1.2.3")
        assert Path("python/uv.lock") in {edit.path for edit in plan.edits}
        apply_release(plan)
        assert lock.read_bytes() == original.replace(b'"1.2.3"', b'"1.2.4"')
        assert (self.root / "uv.lock").read_bytes() == unrelated
        subprocess.run([*lock_cmd, "--check"], cwd=member, env=env, capture_output=True, check=True, timeout=60)

    def test_workspace_locks_reject_external_and_dangling_links(self, subtests) -> None:
        from research_repo_tools.release_metadata import find_version_mismatches

        owner = self.root / "workspace"
        package = owner / "member"
        package.mkdir(parents=True)
        (owner / "Cargo.toml").write_bytes(b'[workspace]\nmembers=["member"]\n')
        (owner / "pyproject.toml").write_bytes(b'[tool.uv.workspace]\nmembers=["member"]\n')
        (package / "Cargo.toml").write_bytes(b'[package]\nname="app"\nversion="1.2.3"\n')
        (package / "pyproject.toml").write_bytes(b'[project]\nname="app"\nversion="1.2.3"\n')
        policy = ReleasePolicy(package_path="workspace/member", package_kind="cargo")
        plan = plan_release(self.root, "v1.2.4", policy=policy, previous_tag="v1.2.3")
        for name in ("Cargo.lock", "uv.lock"):
            lock = owner / name
            target = self.root.parent / name
            contents = b'[[package]]\nname="app"\nversion="1.2.3"\n' + (b'source={editable="member"}\n' if name == "uv.lock" else b"")
            target.write_bytes(contents)
            with subtests.test(name=name), contextlib.ExitStack() as stack:
                try:
                    lock.symlink_to(target)
                    assert lock.is_symlink()
                    assert lock.samefile(target)
                except OSError as error:
                    if getattr(error, "winerror", None) != 1314:
                        raise
                    # Model the same file lookup on Windows without file-symlink privileges.
                    lock.write_bytes(contents)
                    resolve = Path.resolve
                    stack.enter_context(attribute(Path, "resolve", lambda path, *args, **kwargs: target if path == lock else resolve(path, *args, **kwargs)))
                for present in (True, False):
                    if not present:
                        target.unlink()
                        if not lock.is_symlink():
                            lock.unlink()
                    assert lock.is_file() == present
                    assert lock.resolve() == target
                    with pytest.raises(ValueError, match="repository-contained"):
                        find_version_mismatches(self.root, policy=policy)
                    with pytest.raises(StaleReleasePlanError):
                        apply_release(plan)
                    if present:
                        assert target.read_bytes() == contents
                    else:
                        assert not target.exists()
            lock.unlink(missing_ok=True)
        assert check_release(self.root, policy=policy).ok

    def test_release_package_path_requires_a_string(self, subtests) -> None:
        for invalid in (None, False, 0, []):
            with subtests.test(invalid=invalid), pytest.raises(ValueError, match="repository-relative path"):
                ReleasePolicy(package_path=cast(Any, invalid))

    def test_quoted_citation_doi_keys_cannot_bypass_metadata_consistency(self, subtests) -> None:
        citation = self.root / "CITATION.cff"
        original = citation.read_bytes()
        for key in (b'"doi"', b"'doi'", b'"d\\u006fi"'):
            with subtests.test(key=key):
                citation.write_bytes(original.replace(b"doi: " + DOI.encode(), key + b": 10.5281/zenodo.99999999"))
                before = snapshot(self.root)
                result = check_release(self.root, policy=replace(self.policy, rules=()), previous_tag="v1.2.2")
                assert not result.ok
                assert len(result.problems) == 2
                assert any("README.md" in problem for problem in result.problems)
                assert any("REFERENCES.md" in problem for problem in result.problems)
                assert all("10.5281/zenodo.99999999" in problem for problem in result.problems)
                assert snapshot(self.root) == before

    def test_rule_replacement_retains_one_valid_alternative_through_copy(self, subtests) -> None:
        rule = ReleaseRule("README.md", r"(?P<value>.+)", FixedValue("retained"))
        assert rule.matches("retained")[0].group("value") == "retained"
        for source in ReleaseSource:
            with subtests.test(source=source):
                copied = replace(rule, replacement=source)
                assert copied.replacement is source
        for invalid in (None, "tag", {"value": "literal", "source": "tag"}):
            with subtests.test(invalid=invalid), pytest.raises(ValueError, match="replacement"):
                ReleaseRule("README.md", r"(?P<value>.+)", invalid)  # ty: ignore[invalid-argument-type] Untyped caller.
            with subtests.test(copy=invalid), pytest.raises(ValueError, match="replacement"):
                replace(rule, replacement=invalid)
        with pytest.raises(ValueError, match="nonempty"):
            FixedValue("")
        with pytest.raises(ValueError, match="nonempty"):
            replace(FixedValue("retained"), value="")

    def test_release_edits_preserve_unicode_strings_before_real_toml_versions(self, subtests) -> None:
        baseline = snapshot(self.root)
        for separator in ("\x85", "\u2028", "\u2029"):
            for newline in ("\n", "\r\n"):
                with subtests.test(separator=separator, newline=newline):
                    for name, payload in baseline.items():
                        (self.root / name).write_bytes(payload)
                    originals = {}
                    for name in ("Cargo.toml", "Cargo.lock", "pyproject.toml", "uv.lock"):
                        prefix = f'note = """a{separator}b{separator}c{separator}d\nversion = "1.2.3"\n"""\n'
                        original = (prefix + baseline[name].decode().replace("\r\n", "\n")).replace("\n", newline).encode()
                        (self.root / name).write_bytes(original)
                        originals[name] = (prefix.replace("\n", newline).encode(), original)
                    plan = self.plan()
                    for name, (_prefix, original) in originals.items():
                        assert (self.root / name).read_bytes() == original
                    apply_release(plan)
                    for name, (prefix, original) in originals.items():
                        assert (self.root / name).read_bytes() == prefix + original[len(prefix) :].replace(b'"1.2.3"', b'"1.2.4"')

    def plan(self, **kwargs):
        return plan_release(self.root, "1.2.4", previous_tag="v1.2.3", release_date="2026-09-20", policy=self.policy, **kwargs)

    def test_unreadable_active_markdown_fails_discovery_check_and_plan_without_edits(self, subtests):
        before = snapshot(self.root)
        walk = os.walk

        def unreadable(root, *args, onerror=None, **kwargs):
            for entry in walk(root, *args, onerror=onerror, **kwargs):
                if Path(entry[0]) == self.root / "docs":
                    if onerror is not None:
                        onerror(PermissionError(13, "fixture access denied", str(self.root / "docs")))
                    continue
                yield entry

        for operation in (
            lambda: discover_release(self.root, policy=self.policy),
            lambda: check_release(self.root, policy=self.policy, previous_tag="v1.2.2"),
            self.plan,
        ):
            with subtests.test(operation=operation), substitute("os.walk", unreadable):
                with pytest.raises(ValueError, match="cannot inspect active Markdown.*docs"):
                    operation()
            assert snapshot(self.root) == before

    def test_git_metadata_aliases_fail_before_planning_or_publication(self, subtests) -> None:
        before = snapshot(self.root)
        for name in (".git/config", ".GIT/config", ".Git/config", ".git./config", ".git /config", "nested/.GIT. /config"):
            with subtests.test(name=name):
                for construct in (
                    lambda: ReleaseRule(name, "(?P<value>.+)", replacement=ReleaseSource.VERSION),
                    lambda: ReleasePolicy(required_files=(name,)),
                    lambda: ReleaseAdapter((name,)),
                ):
                    with pytest.raises(ValueError, match="repository-relative"):
                        construct()
                with pytest.raises(ValueError, match="repository-relative"):
                    self.plan(adapter=ReleaseAdapter(prepare=lambda *_: {name: b"changed"}))
                assert snapshot(self.root) == before

    def test_nonportable_release_paths_fail_at_construction(self, subtests) -> None:
        before = snapshot(self.root)
        with pytest.raises(ValueError, match="sequence of relative paths"):
            ReleaseAdapter(cast(Any, "README.md"))
        for name in ("docs/file.md:stream", "docs/NUL.txt", "docs/CON", "docs/file.", "docs/file ", "docs/bad\0name", "docs/bad\nname", "docs/bad\ud800"):
            with subtests.test(name=name):
                for construct in (
                    lambda: ReleaseRule(name, "(?P<value>.+)", replacement=ReleaseSource.VERSION),
                    lambda: ReleasePolicy(required_files=(name,)),
                    lambda: ReleaseAdapter((name,)),
                ):
                    with pytest.raises(ValueError, match="repository-relative"):
                        construct()
        assert snapshot(self.root) == before
        # Exclusions are patterns, while publication inputs are literal files.
        for pattern in ("docs/**", "docs/file?.md", "docs/[ab].md"):
            with subtests.test(pattern=pattern):
                policy = ReleasePolicy(exclude=(pattern,))
                selected = {"docs/**": "docs/history.md", "docs/file?.md": "docs/file1.md", "docs/[ab].md": "docs/a.md"}[pattern]
                assert policy.excludes(selected)
        with pytest.raises(ValueError, match="repository-relative"):
            ReleasePolicy(exclude=("docs/*:stream",))
        with pytest.raises(ValueError, match="repository-relative"):
            ReleaseAdapter(("docs/*.md",))

    def test_junction_parents_cannot_alias_release_inputs(self) -> None:
        directory = self.root / "data"
        directory.mkdir()
        (directory / "report.json").write_bytes(b"{}")
        original = Path.is_junction
        with attribute(Path, "is_junction", lambda path: path == directory or original(path)):
            with pytest.raises(ValueError, match="symbolic link|junction"):
                discover_release(self.root, policy=self.policy, adapter=ReleaseAdapter(("data/report.json",)))
        linked = self.root / "linked"
        link_directory(linked, directory)
        with pytest.raises(ValueError, match="symbolic link|junction"):
            discover_release(self.root, policy=self.policy, adapter=ReleaseAdapter(("linked/report.json",)))
        assert (directory / "report.json").read_bytes() == b"{}"

    def test_release_notes_stdout_preserves_utf8_and_lf(self, subtests) -> None:
        changelog = self.root / "CHANGELOG.md"
        body = "- café β → γ.\u2028## still part of the same paragraph.\n"
        changelog.write_bytes(("# Changelog\n\n## [1.2.3] - 2026-09-01\n\n" + body).encode())
        before = snapshot(self.root)
        for encoding in ("utf-8", "cp1252"):
            for newline in ("\n", "\r\n"):
                with subtests.test(encoding=encoding, newline=newline):
                    with io.BytesIO() as buffer, io.TextIOWrapper(buffer, encoding=encoding, newline=newline) as stdout:
                        with substitute("sys.stdout", stdout):
                            assert main(["--root", str(self.root), "changelog", "notes", "v1.2.3"]) == 0
                        stdout.flush()
                        assert buffer.getvalue() == body.encode()
        assert snapshot(self.root) == before

    def test_discovery_and_preview_apply_preserve_historical_bytes(self) -> None:
        before = snapshot(self.root)
        discovery = discover_release(self.root, policy=self.policy)
        assert discovery.package.version == "1.2.3"
        assert Path("docs/evidence/measured.md") not in discovery.files
        assert check_release(self.root, policy=self.policy, previous_tag="v1.2.2").ok
        plan = self.plan()
        assert snapshot(self.root) == before
        result = apply_release(plan)
        assert result.changed_paths == tuple(edit.path for edit in plan.edits)
        for edit in plan.edits:
            assert (self.root / edit.path).read_bytes() == edit.after
        after = snapshot(self.root)
        assert after["docs/RELEASING.md"] == b"just performance-release v1.2.4 v1.2.3\r\n"
        assert after["docs/evidence/measured.md"] == before["docs/evidence/measured.md"]
        assert after["docs/archive/old.md"] == before["docs/archive/old.md"]
        assert after["CHANGELOG.md"] == before["CHANGELOG.md"]
        assert b"/blob/v1.2.4/src/lib.rs" in after["README.md"]
        assert b"/blob/v1.1.0/docs/PERFORMANCE.md" in after["README.md"]
        assert b"/blob/v1.0.0/docs/archive/performance/report.md" in after["README.md"]
        assert not self.plan().edits

    def test_small_adapter_contributes_edits_and_validates_complete_candidate(self) -> None:
        calls = []

        def prepare(candidate: Path, context: ReleaseContext) -> dict[str, bytes]:
            assert context.previous_tag == "v1.2.3"
            assert context.tag.encode() in (candidate / "README.md").read_bytes()
            report = json.loads((candidate / "evidence.json").read_bytes())
            report["release"] = context.version
            return {
                "evidence.json": json.dumps(report).encode(),
                "CHANGELOG.md": f"## [{context.version}] - {context.release_date}\n\n- Current.\n\n".encode() + (candidate / "CHANGELOG.md").read_bytes(),
            }

        def validate(candidate: Path, context: ReleaseContext) -> tuple[str, ...]:
            calls.append(context.tag)
            assert candidate != self.root
            report = json.loads((candidate / "evidence.json").read_bytes())
            return () if report == {"measured": "1.1.0", "release": context.version} else ("invalid evidence selection",)

        class ConsumerAdapter(ReleaseAdapter):
            def __bool__(self) -> bool:
                return False

        adapter = ConsumerAdapter(("evidence.json",), prepare, validate)
        self.policy = replace(self.policy, final_changelog=True)
        original = snapshot(self.root)
        preview = self.plan(adapter=adapter)
        assert snapshot(self.root) == original
        apply_release(preview)
        assert check_release(self.root, policy=self.policy, previous_tag="v1.2.3", adapter=adapter).ok
        assert calls == ["v1.2.4", "v1.2.4"]

    def test_validation_error_preserves_individual_diagnostics(self, subtests) -> None:
        message = "missing DOI"
        for problems, expected in ((message, (message,)), ([message, "invalid date"], (message, "invalid date"))):
            with subtests.test(problems=problems):
                error = ReleaseValidationError(problems)
                assert error.problems == expected
                assert str(error) == "prepared release metadata failed validation: " + "; ".join(expected)

    def test_fixed_doi_failure_precedes_adapters_and_preserves_files(self) -> None:
        for name in ("CITATION.cff", "README.md", "REFERENCES.md"):
            path = self.root / name
            path.write_bytes(path.read_bytes().replace(DOI.encode(), b"10.5281/zenodo.99999999"))
        before = snapshot(self.root)
        assert not check_release(self.root, policy=self.policy, previous_tag="v1.2.2").ok
        adapter = ReleaseAdapter(prepare=lambda *_: pytest.fail("adapter called despite fixed DOI mismatch"))
        with pytest.raises(ReleaseValidationError, match=DOI):
            self.plan(adapter=adapter)
        assert snapshot(self.root) == before

    def test_missing_and_ambiguous_selectors_fail_checks_and_plans(self) -> None:
        target = self.root / "docs/RELEASING.md"
        for payload in (b"no command", target.read_bytes() * 2):
            target.write_bytes(payload)
            before = snapshot(self.root)
            for action in (lambda: check_release(self.root, policy=self.policy, previous_tag="v1.2.2"), self.plan):
                with pytest.raises(ValueError, match="requires exactly 1 matches"):
                    action()
                assert snapshot(self.root) == before

    def test_missing_required_file_and_invalid_metadata_fail_without_writes(self) -> None:
        path = self.root / "uv.lock"
        before = path.read_bytes()
        path.unlink()
        with pytest.raises(ValueError, match="required release file"):
            self.plan()
        path.write_bytes(before)
        citation = self.root / "CITATION.cff"
        citation.write_bytes(citation.read_bytes().replace(b"version: 1.2.3", b'version: "'))
        original = snapshot(self.root)
        with pytest.raises(ValueError, match="version must be"):
            self.plan()
        assert snapshot(self.root) == original

    def test_adapter_rejection_and_invalid_edits_never_publish(self) -> None:
        adapters = (
            ReleaseAdapter(validate=lambda *_: ("evidence validation failed",)),
            ReleaseAdapter(prepare=lambda *_: {"../escape": b"bad"}),
            ReleaseAdapter(prepare=lambda *_: {"unselected.json": b"bad"}),
            ReleaseAdapter(prepare=lambda *_: {"README.md": b"removed required references"}),
        )
        before = snapshot(self.root)
        for adapter in adapters:
            with pytest.raises(ValueError):
                self.plan(adapter=adapter)
            assert snapshot(self.root) == before

    def test_adapter_cannot_mutate_candidate_behind_validation(self) -> None:
        def mutate(candidate: Path, _context: ReleaseContext) -> tuple[str, ...]:
            (candidate / "Cargo.toml").write_bytes(b"bad")
            return ()

        before = snapshot(self.root)
        with pytest.raises(ValueError, match="must not mutate"):
            self.plan(adapter=ReleaseAdapter(validate=mutate))
        assert snapshot(self.root) == before

    def test_adapter_junction_is_rejected_before_traversal(self) -> None:
        def mutate(candidate: Path, _context: ReleaseContext) -> tuple[str, ...]:
            (candidate / "linked").mkdir()
            return ()

        original_junction = Path.is_junction
        original_scandir = os.scandir
        original_walk = Path.walk

        def scandir(path):
            if isinstance(path, (str, os.PathLike)) and Path(path).name == "linked":
                raise AssertionError("adapter junction must not be traversed")
            return original_scandir(path)

        def walk(path, *args, **kwargs):
            iterator = original_walk(path, *args, **kwargs)
            while True:
                # Guard traversal without intercepting Windows temporary cleanup.
                with substitute("os.scandir", scandir):
                    entry = next(iterator, None)
                if entry is None:
                    return
                yield entry

        before = snapshot(self.root)
        with attribute(Path, "is_junction", lambda path: path.name == "linked" or original_junction(path)), attribute(Path, "walk", walk):
            with pytest.raises(ValueError, match="junction"):
                self.plan(adapter=ReleaseAdapter(validate=mutate))
        assert snapshot(self.root) == before

    def test_stale_sources_and_new_active_files_reject_apply(self) -> None:
        plan = self.plan()
        target = self.root / "README.md"
        original = target.read_bytes()
        target.write_bytes(original + b"concurrent edit")
        before = snapshot(self.root)
        with pytest.raises(StaleReleasePlanError):
            apply_release(plan)
        assert snapshot(self.root) == before
        target.write_bytes(original)
        (self.root / "new.md").write_bytes(b"new active document")
        with pytest.raises(StaleReleasePlanError):
            apply_release(plan)

    def test_failed_replacement_rolls_back_all_candidate_edits(self) -> None:
        plan = self.plan()
        before = snapshot(self.root)
        replace_path = Path.replace
        calls = 0

        def fail_once(source: Path, target: Path) -> Path:
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError("simulated release publication failure")
            return replace_path(source, target)

        with attribute(Path, "replace", fail_once), pytest.raises(OSError, match="publication failure"):
            apply_release(plan)
        assert snapshot(self.root) == before

    def test_failed_rollback_retains_recovery_bytes(self) -> None:
        plan = self.plan()
        first = self.root / plan.edits[0].path
        second = self.root / plan.edits[1].path
        replace_path = Path.replace

        def fail(source: Path, target: Path) -> Path:
            if target == second or (target == first and source.suffix == ".bak"):
                raise OSError("simulated release failure")
            return replace_path(source, target)

        with attribute(Path, "replace", fail), pytest.raises(ExceptionGroup) as raised:
            apply_release(plan)
        recovery = raised.value.exceptions[1]
        assert isinstance(recovery, RecoveryError)
        assert isinstance(recovery, RecoveryError) and recovery.backup is not None
        assert recovery.backup.read_bytes() == plan.edits[0].before

    def test_cli_configuration_uses_identical_policy_for_check_preview_and_apply(self) -> None:
        config = self.root / "release.toml"
        lines = ["[release]", 'exclude = ["docs/evidence/**"]', "required-files = " + json.dumps(list(self.policy.required_files))]
        for rule in self.policy.rules:
            lines.extend(["[[release.rules]]", "path = " + json.dumps(rule.path), "pattern = " + json.dumps(rule.pattern)])
            replacement = rule.replacement
            if isinstance(replacement, FixedValue):
                lines.append("value = " + json.dumps(replacement.value))
            else:
                lines.append("source = " + json.dumps(replacement.value))
            if rule.exclude is not None:
                lines.append("exclude = " + json.dumps(rule.exclude))
        config.write_text("\n".join(lines), encoding="utf-8", newline="\n")
        args = ["--root", str(self.root), "--config", str(config), "release"]
        with contextlib.redirect_stdout(io.StringIO()):
            assert main([*args, "check", "--previous-release", "v1.2.2"]) == 0
            before = snapshot(self.root)
            update = [*args, "update", "1.2.4", "--previous-release", "v1.2.3", "--date", "2026-09-20"]
            assert main([*update, "--dry-run"]) == 0
            assert snapshot(self.root) == before
            preview = self.plan()
            assert main(update) == 0
            for edit in preview.edits:
                assert (self.root / edit.path).read_bytes() == edit.after

    def test_discovery_filters_and_orders_published_releases(self) -> None:
        releases = [
            {"tagName": tag, "isDraft": draft, "isPrerelease": pre, "publishedAt": "2026-09-01T00:00:00Z"}
            for tag, draft, pre in (
                ("v1.2.9", False, False),
                ("v1.2.10", False, False),
                ("v2.0.0", True, False),
                ("v1.3.0-rc.1", False, True),
                ("v1.3.0-rc.1+build.007", False, False),
                ("v1.3.0+build.1", False, False),
            )
        ]
        # Public API's gh process boundary; no package implementation patches.
        import subprocess

        response = subprocess.CompletedProcess(["gh"], 0, json.dumps(releases).encode(), b"")
        with substitute("shutil.which", returns(str(Path(__file__).resolve()))), substitute("subprocess.run", returns(response)):
            result = published_releases(self.root)
        assert [item.tag for item in result] == ["v1.2.10", "v1.2.9"]

    def test_discovery_rejects_ambiguous_draft_status(self):
        import subprocess

        payload = b'[{"tagName":"v1.2.3","isDraft":true,"isDraft":false,"isPrerelease":false,"publishedAt":"2026-09-01T00:00:00Z"}]'
        response = subprocess.CompletedProcess(["gh"], 0, payload, b"")
        with substitute("shutil.which", returns(str(Path(__file__).resolve()))), substitute("subprocess.run", returns(response)):
            with pytest.raises(ValueError, match="duplicate"):
                published_releases(self.root)

    def test_full_provider_page_cannot_prove_empty_stable_history(self):
        import subprocess

        previews = [{"tagName": f"v1.0.{index}-rc.1", "isDraft": False, "isPrerelease": True} for index in range(1000)]
        response = subprocess.CompletedProcess(["gh"], 0, json.dumps(previews).encode(), b"")
        with substitute("shutil.which", returns(str(Path(__file__).resolve()))), substitute("subprocess.run", returns(response)):
            with pytest.raises(ValueError, match="1000-release limit"):
                published_releases(self.root)


class TestFirstRelease:
    @pytest.fixture(autouse=True)
    def prepare_first_release(self, resources):
        temporary = tempfile.TemporaryDirectory(prefix="first-release-")
        resources.callback(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / "pyproject.toml").write_bytes(b'[project]\r\nname="first"\r\nversion="0.0.1"\r\n')
        (self.root / "CHANGELOG.md").write_bytes(b"# Changelog\r\n\r\n## [Unreleased]\r\n\r\n### Added\r\n\r\n- First feature.\r\n")
        self.policy = ReleasePolicy(tag_policy="canonical-stable", date_policy="declared")

    def plan(self, **kwargs):
        return plan_release(self.root, "v0.1.0", first_release=True, release_date="2026-09-25", policy=self.policy, **kwargs)

    def test_offline_first_release_is_transactional_and_idempotent(self):
        before = {path.name: path.read_bytes() for path in self.root.iterdir()}
        with substitute("subprocess.run", raises(AssertionError("offline planning called a process"))):
            plan = self.plan(offline=True)
            assert plan.context.previous_tag is None
            assert {path.name: path.read_bytes() for path in self.root.iterdir()} == before
            apply_release(plan)
            assert b'version="0.1.0"\r\n' in (self.root / "pyproject.toml").read_bytes()
            assert (self.root / "CHANGELOG.md").read_bytes() == before["CHANGELOG.md"]
            assert not self.plan(offline=True).edits
        with pytest.raises(ValueError, match="no generated release heading"):
            check_release(self.root, policy=replace(self.policy, final_changelog=True))

    def test_online_first_release_requires_successfully_fetched_empty_history(self, subtests):
        import subprocess

        for raw, succeeds in (
            ([], True),
            ([{"tagName": "v0.0.1", "isDraft": False, "isPrerelease": False, "publishedAt": "2026-09-01T00:00:00Z"}], False),
            ([{"tagName": "v1.0.0-rc.1", "isDraft": False, "isPrerelease": True}], True),
        ):
            with (
                subtests.test(history=raw),
                substitute("shutil.which", returns(str(Path(__file__).resolve()))),
                substitute("subprocess.run", returns(subprocess.CompletedProcess([], 0, json.dumps(raw).encode(), b""))),
            ):
                if succeeds:
                    assert self.plan().context.previous_tag is None
                else:
                    with pytest.raises(ValueError, match="empty stable published"):
                        self.plan()
        with (
            substitute("shutil.which", returns(str(Path(__file__).resolve()))),
            substitute("subprocess.run", raises(subprocess.CalledProcessError(1, ["gh"], stderr=b"unavailable"))),
            pytest.raises(subprocess.CalledProcessError),
        ):
            self.plan()

    def test_first_release_rejects_incompatible_intent_and_selectors(self):
        with pytest.raises(ValueError, match="cannot specify"):
            self.plan(offline=True, previous_tag="v0.0.0")
        with pytest.raises(ValueError, match="previous-tag selectors"):
            plan_release(
                self.root,
                "v0.1.0",
                first_release=True,
                offline=True,
                policy=ReleasePolicy(rules=(ReleaseRule("pyproject.toml", r'name="(?P<value>first)"', replacement=ReleaseSource.PREVIOUS_TAG),)),
            )
        with pytest.raises(ValueError, match="downgrade"):
            plan_release(self.root, "v0.0.0", first_release=True, offline=True)
        with pytest.raises(ValueError, match="canonical"):
            plan_release(self.root, "0.1.0", first_release=True, offline=True, policy=self.policy)
        with pytest.raises(ValueError, match="no generated release heading"):
            plan_release(self.root, "v0.1.0", first_release=True, offline=True, policy=replace(self.policy, final_changelog=True))

    def test_first_release_cli_dry_run_and_apply(self):
        command = ["--root", str(self.root), "release", "update", "v0.1.0", "--first-release", "--offline", "--date", "2026-09-25"]
        before = (self.root / "pyproject.toml").read_bytes()
        assert main([*command, "--dry-run"]) == 0
        assert (self.root / "pyproject.toml").read_bytes() == before
        assert main(command) == 0
        assert main(command) == 0
