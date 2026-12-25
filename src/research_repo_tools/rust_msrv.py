"""Resolve the opted-in Cargo MSRV owners and their local Clippy mirrors."""

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

from research_repo_tools import files
from research_repo_tools._parsed_values import table
from research_repo_tools.config import Config
from research_repo_tools.dependency_policy import POLICY_FILE, parse_named_policy
from research_repo_tools.toml_source import inherits_workspace, replace_table_string


@dataclass(frozen=True, slots=True)
class MsrvSelection:
    """Captured inputs and the distinct declarations they supply."""

    inputs: dict[str, bytes | None]
    cargo: dict[tuple[str, str], str]
    clippy: dict[str, str]

    def conflicts(self, channel: str) -> dict[str, str]:
        """Clippy accepts an omitted zero patch component."""
        return {name: version for name, version in self.clippy.items() if version != channel and f"{version}.0" != channel}

    def changes(self, channel: str) -> dict[str, bytes]:
        """Edit only Cargo owners and leave Clippy configuration under consumer control."""
        for name, version in self.conflicts(channel).items():
            raise ValueError(f"{name} msrv={version!r} conflicts with Rust {channel}. Remove msrv to use Cargo's rust-version or align it explicitly")
        changes: dict[str, bytes] = {}
        for (name, owner), version in self.cargo.items():
            if version != channel:
                original = changes.get(name, self.inputs[name])
                assert original is not None
                changes[name] = replace_table_string(original.decode("utf-8"), owner, "rust-version", channel).encode("utf-8")
        return changes


def owners(name: str, document: dict[str, object], *, required: bool) -> dict[tuple[str, str], str]:
    """Read direct minimums, following workspace inheritance at the declaration site."""
    package = table(document.get("package", {}), f"{name} package")
    workspace = table(document.get("workspace", {}), f"{name} workspace")
    shared = table(workspace.get("package", {}), f"{name} workspace.package")
    versions = {}
    for owner, declaration in (("package", package), ("workspace.package", shared)):
        if "rust-version" not in declaration:
            continue
        version = declaration["rust-version"]
        if owner == "package" and inherits_workspace(version):
            continue
        if not isinstance(version, str):
            raise ValueError(f"{name} {owner}.rust-version must be a string")
        versions[name, owner] = version
    if not required or versions or (name != "Cargo.toml" and inherits_workspace(package.get("rust-version"))):
        return versions
    raise ValueError(f"inherit-rust-msrv requires a declared package.rust-version or workspace.package.rust-version in {name}")


def select(settings: Config | None, inventory: Mapping[str, bytes | None] | None = None, *, tracked: frozenset[str] | None = None) -> MsrvSelection:
    """Resolve project names using the consumer's policy, without discovering unrelated crates."""
    root = settings.root if settings else None
    inputs: dict[str, bytes | None] = {}

    def capture(name: str, *, mirror: bool = False) -> bytes | None:
        if inventory is not None:
            payload = inventory.get(name)
        else:
            assert root is not None
            path = root / name
            if not files._regular_or_missing(path):
                raise ValueError(f"inherit-rust-msrv requires a regular {name} without links")
            # Clippy reads local settings even when Git ignores them. Keep the
            # inventory requirement for the policy and editable Cargo manifests.
            payload = files._read_if_present(path) if mirror or tracked is None or name in tracked else None
        inputs[name] = payload
        return payload

    manifests = ["Cargo.toml"]
    if settings and (projects := settings.toolchain.rust_msrv_projects):
        policy = capture(POLICY_FILE)
        if policy is None:
            raise ValueError(f"rust-msrv-projects requires a tracked {POLICY_FILE}")
        _, named = parse_named_policy(tomllib.loads(policy.decode("utf-8")))
        for project in projects:
            selected = named.get(project)
            if selected is None or selected.ecosystem != "cargo" or selected.directory == ".":
                raise ValueError(f"rust-msrv-projects requires a secondary Cargo project in {POLICY_FILE}: {project!r}")
            manifests.append(f"{selected.directory}/Cargo.toml")
        files.require_distinct_paths(manifests, "Rust MSRV manifests")
    cargo = {}
    clippy = {}
    inherited = []
    for name in manifests:
        payload = capture(name)
        if payload is None:
            raise ValueError(f"inherit-rust-msrv requires a tracked {name}")
        if declarations := owners(name, tomllib.loads(payload.decode("utf-8")), required=True):
            cargo.update(declarations)
        else:
            inherited.append(name)
        for filename in ("clippy.toml", ".clippy.toml"):
            mirror = PurePosixPath(name).with_name(filename).as_posix()
            data = capture(mirror, mirror=True)
            if data is not None:
                document = tomllib.loads(data.decode("utf-8"))
                if "msrv" in document:
                    if not isinstance(document["msrv"], str):
                        raise ValueError(f"{mirror} msrv must be a string")
                    clippy[mirror] = document["msrv"]
    # A member must inherit from a selected workspace declaration, even when
    # the root package also declares a separate minimum of its own.
    for name in inherited:
        from research_repo_tools.release_metadata import _cargo_workspace

        assert root is not None
        owner, _ = _cargo_workspace((root / name).parent, checkout=root)
        workspace_name = (owner / "Cargo.toml").relative_to(root).as_posix()
        if (workspace_name, "workspace.package") not in cargo:
            raise ValueError(f"{name} requires a selected workspace.package.rust-version in {workspace_name}")
    return MsrvSelection(inputs, cargo, clippy)
