"""Explain package resolution using the declarations and owners of the final lock."""

import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from research_repo_tools import config, python_locks, python_resolution, python_tools, tool_pins
from research_repo_tools._python_extras import extra_keys, extras_suffix
from research_repo_tools.dependency_policy import DependencyPolicy
from research_repo_tools.dependency_provenance import validate_git_reference
from research_repo_tools.toml_source import uv_settings


def verified_owners(policy: DependencyPolicy | None, directory: str) -> dict[str, str]:
    """Map packages in one project directory to the source or build policy that owns their updates."""
    if policy is None:
        return {}
    result = {}
    for selection in policy.selections:
        if selection.project.ecosystem == "python" and selection.project.directory == directory:
            result[selection.source.package] = f"dependency-sources.toml sources.{selection.name}"
    for project in policy.projects:
        if project.ecosystem == "python" and project.directory == directory:
            for source in project.index_sources:
                result[source.package] = "dependency-sources.toml index-sources"
    if directory == "." and policy.source_builds is not None:
        for item in policy.source_builds.external:
            result[item.package] = "dependency-sources.toml source-builds.external (release dependency-builds)"
    return result


def verify_build_members(policy: DependencyPolicy, lock: bytes, original: bytes | None) -> None:
    """Check versioned wheel-member paths against the new root lock.

    A member with no version in its path requires the same locked resolution
    as before. The release build separately authenticates the member's bytes.
    """
    if policy.source_builds is None:
        return
    locked = python_locks.versions(lock)
    previous = python_locks.versions(original)
    for item in policy.source_builds.external:
        branches = locked.get(item.package, {})
        selected = {str(version) for values in branches.values() for version in values}
        prefix = item.wheel_member.partition("/")[0]
        if prefix.endswith(".data"):
            expected = {f"{item.package.replace('-', '_')}-{version}.data" for version in selected}
            if expected != {prefix}:
                raise ValueError(f"dependency-sources.toml: {item.package} {sorted(selected)} conflicts with verified wheel-member {item.wheel_member}")
        elif not branches or branches != previous.get(item.package):
            raise ValueError(f"dependency-sources.toml: missing version-specific verified wheel-member evidence for {item.package}")


def _uv_requirement_fields(uv):
    for name in ("constraint-dependencies", "override-dependencies", "build-constraint-dependencies"):
        yield "tool.uv", name, python_resolution.constraint_requirements(uv, name), "resolver policy"
    yield "tool.uv", "dev-dependencies", uv.get("dev-dependencies", []), "resolver policy"
    metadata = uv.get("dependency-metadata", [])
    if not isinstance(metadata, list):
        raise ValueError("tool.uv.dependency-metadata must be an array of tables")
    for index, item in enumerate(metadata):
        table = f"tool.uv.dependency-metadata[{index}]"
        yield table, "requires-dist", config._table(item, table).get("requires-dist", []), "resolver metadata"
    table = "tool.uv.extra-build-dependencies"
    for name, entries in config._table(uv.get("extra-build-dependencies", {}), table).items():
        if not isinstance(entries, list):
            raise ValueError(f"{table}.{name} must be a requirement array")
        yield table, name, [entry.get("requirement") if isinstance(entry, dict) else entry for entry in entries], "isolated build dependency"


def requirement_fields(data, *, independent: bool = False):
    """Parse the requirement inventories shared by update selection and reporting."""
    project = config._table(data.get("project", {}), "project")
    extras = config._table(project.get("optional-dependencies", {}), "project.optional-dependencies")
    groups = config._table(data.get("dependency-groups", {}), "dependency-groups")
    build = config._table(data.get("build-system", {}), "build-system")
    uv = uv_settings(data)
    fields = [
        ("project", "dependencies", project.get("dependencies", []), "runtime compatibility"),
        *(("project.optional-dependencies", name, extras[name], "optional profile") for name in extra_keys(extras).values()),
        *(("dependency-groups", name, groups[name], "dependency group") for name in python_resolution.group_names(groups).values()),
        ("build-system", "requires", build.get("requires", []), "isolated build backend"),
        *_uv_requirement_fields(uv),
    ]
    parsed = []
    for table, key, entries, owner in fields:
        if not isinstance(entries, list):
            raise ValueError(f"{table}.{key} must be a requirement array")
        for entry in entries:
            if table == "dependency-groups" and isinstance(entry, dict) and set(entry) == {"include-group"} and isinstance(entry["include-group"], str):
                continue
            if not isinstance(entry, str):
                raise ValueError(f"{table}.{key} contains an invalid requirement entry")
            try:
                requirement = Requirement(entry)
            except ValueError:
                raise ValueError(f"{table}.{key} contains an invalid requirement") from None
            if requirement.url is not None:
                if independent:
                    raise ValueError(f"{table}.{key}: {requirement.name}: Python pin updates do not support direct URL/path/Git requirements")
                try:
                    validate_git_reference(requirement.url)
                except ValueError as error:
                    raise ValueError(f"{table}.{key}: {requirement.name}: {error}") from error
        parsed.append((table, key, entries, owner))
    return parsed


def check_uv_configuration(project: Path, root: Path, document: dict[str, object], *, independent: bool) -> None:
    """Check the nearest applicable project configuration, including inherited settings."""
    for directory in (project, *project.parents):
        path = directory / "uv.toml"
        if path.is_file():
            settings = tomllib.loads(path.read_text(encoding="utf-8"))
        else:
            path = directory / "pyproject.toml"
            if not path.is_file():
                continue
            data = document if directory == project else tomllib.loads(path.read_text(encoding="utf-8"))
            tool = config._table(data.get("tool", {}), "tool")
            if "uv" not in tool:
                continue
            if directory == project:
                return  # The selected project manifest is already checked in full.
            settings = config._table(tool["uv"], "tool.uv")
        try:
            requirement_fields({"tool": {"uv": settings}}, independent=independent)
        except ValueError as error:
            location = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
            raise ValueError(f"{location}: {error}") from error
        return


def declarations(manifest: Path, locked: python_locks.LockVersions, owners: Mapping[str, str]) -> Iterator[str]:
    """Read a project manifest and yield inventory lines identifying declaration owners and locked versions."""
    data = tomllib.loads(manifest.read_bytes().decode("utf-8"))
    uv = uv_settings(data)
    sources = {canonicalize_name(key): key for key in config._table(uv.get("sources", {}), "tool.uv.sources")}
    for table, key, requirements, owner in requirement_fields(data):
        field = f"{table}.{key}"
        for raw in requirements:
            if isinstance(raw, dict):
                yield f"{field} includes dependency-groups.{raw['include-group']}"
                continue
            req = Requirement(raw)
            name = canonicalize_name(req.name)
            branches = locked.get(name, {})
            selected = ", ".join(
                f"{version}" + (" on " + " or ".join(branch) if branch else "") for branch, values in sorted(branches.items()) for version in sorted(values)
            )
            authority = owners.get(name, owner)
            if name in sources:
                authority += f", tool.uv.sources.{sources[name]}"
            if req.url is not None:
                authority += ", direct source"
            if table == "tool.uv.extra-build-dependencies" or field in {"build-system.requires", "tool.uv.build-constraint-dependencies"}:
                selected = str(req.specifier) or "backend resolver"
            requirement = f"{req.name}{extras_suffix(req)}{req.specifier}" + (f"; {req.marker}" if req.marker else "")
            yield f"{field}: {requirement} [{authority}] -> {selected or 'outside the selected lock'}"
    if version := uv.get("required-version"):
        yield f"tool.uv.required-version: uv{version} [installation owner, update-uv]"


def toolchain_declarations(settings: config.ToolchainSettings, source: Path, root: Path, locked: python_locks.LockVersions) -> Iterator[str]:
    """Report the effective tool settings at the configuration that owns them."""
    filename = source.relative_to(root).as_posix() if source.is_relative_to(root) else str(source)
    section = "tool.research-repo-tools.toolchain" if source.name == "pyproject.toml" else "toolchain"
    for field, pins in (("cargo", settings.cargo), ("binaries", settings.binaries)):
        for name, version in pins.items():
            yield f"{filename} {section}.{field}.{name}: {version} [toolchain upgrade]"
    if settings.inherit_python_tools:
        for tool in sorted(python_tools.TOOLS):
            versions = sorted({v for values in locked.get(tool, {}).values() for v in values})
            yield f"{filename} python-tools: {tool} [installed supplier profile] -> {', '.join(map(str, versions))}"


def mapped_tools(settings: config.Config) -> Iterator[str]:
    """Show the package manager that owns each explicitly mapped Just pin."""
    if settings.deps.tools:
        path = settings.path(settings.deps.justfile)
        text = path.read_text(encoding="utf-8")
        for pin, tool in sorted(settings.deps.tools.items()):
            version = tool_pins.pin_assignment(text, pin)["version"]
            owner = "uv installation owner" if tool == "uv" else settings.deps.tool_owners.get(tool, "cargo")
            yield f"{settings.deps.justfile} {pin}: {tool}=={version} [{owner}, deps.tools.{pin}]"
