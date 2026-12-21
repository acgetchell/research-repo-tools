"""Advance exact Python development-tool pins with uv's resolver."""

import argparse
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name as canonicalize_name
from packaging.version import InvalidVersion, Version

from research_repo_tools import config, python_locks, python_resolution
from research_repo_tools._diagnostics import CommandParser, workflow_diagnostic
from research_repo_tools.dependency_policy import project_manifests
from research_repo_tools.files import _read_if_present, preserve_files, replace_if_unchanged
from research_repo_tools.process import ExecutableNotFoundError, format_exception_diagnostics, run_safe_command
from research_repo_tools.toml_source import replace_array_strings

if TYPE_CHECKING:
    from research_repo_tools.dependency_policy import DependencyPolicy


RESOLVED_REQUIREMENT = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>[^;\s]+)(?:\s*;\s*.+)?$",
)

# Dependency resolution may involve network access, but neither phase may block
# the release/update workflow indefinitely.
UV_RESOLVE_TIMEOUT_SECONDS = 300
UV_ADD_TIMEOUT_SECONDS = 300


@dataclass(frozen=True, slots=True)
class DevPin:
    """One exact direct development-tool requirement."""

    name: str
    version: str


def _required_table(data: dict[str, object], name: str) -> dict[str, object]:
    """Return a required TOML table with a typed failure."""
    table = data.get(name)
    if not isinstance(table, dict):
        msg = f"pyproject.toml must contain a [{name}] table"
        raise TypeError(msg)
    return cast("dict[str, object]", table)


def _python_constraints(project: dict[str, object]) -> SpecifierSet:
    """Parse the same Python version specifiers accepted by toolchain setup."""
    requires_python = project.get("requires-python", ">=3.15")
    if not isinstance(requires_python, str):
        msg = "project.requires-python must be a string"
        raise TypeError(msg)
    constraints = SpecifierSet(requires_python)
    if constraints.is_unsatisfiable():
        raise ValueError(f"project.requires-python has no matching versions: {requires_python}")
    return constraints


def _exact_pin_version(requirement: Requirement) -> str | None:
    """Read a single unconditional registry version, including exact local builds."""
    specifiers = list(requirement.specifier)
    if requirement.extras or requirement.marker is not None or requirement.url is not None or len(specifiers) != 1:
        return None
    specifier = specifiers[0]
    return specifier.version if specifier.operator == "==" and "*" not in specifier.version else None


def _upgradeable_pin(requirement: Requirement) -> DevPin | None:
    """A local build selects one artifact and cannot serve as an ordered upgrade floor."""
    version = _exact_pin_version(requirement)
    if version is None or Version(version).local is not None:
        return None
    return DevPin(requirement.name, version)


def _group_pins(groups: dict[str, object], group: str) -> dict[str, DevPin]:
    """Index exact direct requirements by their original TOML string."""
    _group_requirements(groups, group)  # Validate included groups before any resolver call.
    entries = groups.get(group)
    if not isinstance(entries, list):
        msg = f"dependency-groups.{group} must be an array"
        raise TypeError(msg)

    pins: dict[str, DevPin] = {}
    normalized_names: set[str] = set()
    for raw_requirement in entries:
        if isinstance(raw_requirement, dict):
            continue  # Each declaration belongs to its own group.
        if not isinstance(raw_requirement, str):
            msg = f"dependency-groups.{group} entries must be strings"
            raise TypeError(msg)
        try:
            requirement = Requirement(raw_requirement)
        except InvalidRequirement as error:
            msg = f"dependency-groups.{group} contains an invalid requirement: {raw_requirement!r}"
            raise ValueError(msg) from error
        pin = _upgradeable_pin(requirement)
        if pin is None:
            continue
        normalized = canonicalize_name(pin.name)
        if normalized in normalized_names:
            msg = f"duplicate exact development-tool requirement: {pin.name}"
            raise ValueError(msg)
        normalized_names.add(normalized)
        pins[raw_requirement] = pin
    return pins


def _group_requirements(
    groups: dict[str, object], name: str, ancestors: tuple[str, ...] = (), *, python_constraints: Mapping[str, str] | None = None
) -> list[str]:
    """Expand PEP 735 includes without granting ownership of their version pins."""
    normalized = canonicalize_name(name)
    matches = [group for group in groups if canonicalize_name(group) == normalized]
    if len(matches) > 1:
        raise ValueError(f"duplicate normalized dependency group: {name}")
    if matches:
        name = matches[0]
    if name in ancestors:
        raise ValueError(f"dependency group cycle: {' -> '.join((*ancestors, name))}")
    entries = groups.get(name)
    if not isinstance(entries, list):
        raise TypeError(f"dependency-groups.{name} must be an array")
    result: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            Requirement(entry)
            result.append(entry)
        elif isinstance(entry, dict) and set(entry) == {"include-group"} and isinstance(entry["include-group"], str):
            result.extend(_group_requirements(groups, entry["include-group"], (*ancestors, name), python_constraints=python_constraints))
        else:
            raise TypeError(f"dependency-groups.{name} entries must be requirements or include-group tables")
    constraint = (python_constraints or {}).get(normalized, "")
    return [python_resolution.constrain_group(raw, constraint) for raw in result]


def setup_dev_group(document: dict[str, object]) -> str | None:
    """Validate bootstrap and full-sync groups without resolving or installing them."""
    groups = config._table(document.get("dependency-groups", {}), "dependency-groups")
    names = python_resolution.group_names(groups)
    for name in groups:
        _group_requirements(groups, name)
    dev = names.get("dev")
    entries = groups[dev] if dev is not None else []
    if "tooling" in names and not (
        isinstance(entries, list) and any(isinstance(entry, dict) and canonicalize_name(entry["include-group"]) == "tooling" for entry in entries)
    ):
        raise ValueError('setup requires dev to include the tooling group. Add {include-group = "tooling"} to dependency-groups.dev and refresh uv.lock')
    return dev


def _preserved_names(toolchain: config.ToolchainSettings, preserve: frozenset[str]) -> set[str]:
    """Keep caller-selected pins and inherited tools fixed in both update paths."""
    from research_repo_tools import python_tools

    fixed: set[str] = {canonicalize_name(name) for name in preserve}
    if toolchain.inherit_python_tools:
        fixed.update(python_tools.TOOLS)
    if toolchain.inherit_python_tools or toolchain.inherit_python:
        fixed.add(python_tools.PACKAGE)
    return fixed


def parse_project(text: str, *, toolchain: config.ToolchainSettings | None = None, preserve: frozenset[str] = frozenset()) -> tuple[SpecifierSet, list[DevPin]]:
    """Parse Python constraints and exact direct development-tool pins."""
    data = tomllib.loads(text)
    from research_repo_tools import python_baseline, python_tools

    project = _required_table(data, "project")
    pins = _group_pins(_required_table(data, "dependency-groups"), "dev").values()
    fixed = python_resolution.fixed_source_names(data)
    if toolchain is None:
        tool = config._table(data.get("tool", {}), "tool")
        settings = config._table(tool.get("research-repo-tools", {}), "tool.research-repo-tools")
        toolchain = config.parse({"toolchain": settings.get("toolchain", {})}, root=Path()).toolchain
    constraints = _python_constraints(project)
    if toolchain.inherit_python_tools:
        python_tools.check_declarations(data)
    if toolchain.inherit_python_tools or toolchain.inherit_python:
        # Resolve development tools over their group support, keeping the public
        # package's potentially broader runtime promise unchanged in its manifest.
        constraints &= SpecifierSet(python_baseline.baseline().requirement)
        if constraints.is_unsatisfiable():
            raise ValueError("public Python runtime requirement excludes the shared development toolchain")
    fixed.update(_preserved_names(toolchain, preserve))
    return constraints, [pin for pin in pins if canonicalize_name(pin.name) not in fixed]


def parse_resolution(output: str, pins: list[DevPin]) -> list[DevPin]:
    """Extract one resolver-selected version for every direct development tool."""
    resolved: dict[str, set[str]] = {canonicalize_name(pin.name): set() for pin in pins}

    for raw_line in output.splitlines():
        match = RESOLVED_REQUIREMENT.fullmatch(raw_line.strip())
        if match is None:
            continue
        normalized = canonicalize_name(match.group("name"))
        if normalized in resolved:
            version = match.group("version")
            try:
                Version(version)
            except InvalidVersion as error:
                raise ValueError(f"invalid resolved version for {match.group('name')}: {version}") from error
            resolved[normalized].add(version)

    latest: list[DevPin] = []
    for pin in pins:
        versions = resolved[canonicalize_name(pin.name)]
        if not versions:
            msg = f"uv resolver output omitted direct development tool: {pin.name}"
            raise ValueError(msg)
        if len(versions) != 1:
            rendered = ", ".join(sorted(versions))
            msg = f"uv resolver selected multiple versions for {pin.name}: {rendered}"
            raise ValueError(msg)
        selected = next(iter(versions))
        if Version(selected) < Version(pin.version):
            raise ValueError(f"refusing development-tool downgrade: {pin.name} {pin.version} -> {selected}; review intentional downgrades separately")
        latest.append(DevPin(pin.name, selected))
    return latest


def _resolution_requirements(text: str, pins: list[DevPin]) -> list[str]:
    """Return project/retained constraints with current pins as upgrade floors."""
    data = tomllib.loads(text)
    project = _required_table(data, "project")
    dependencies = project.get("dependencies", [])
    if not isinstance(dependencies, list):
        msg = "project.dependencies must be an array"
        raise TypeError(msg)

    runtime: list[str] = []
    for dependency in dependencies:
        if not isinstance(dependency, str):
            msg = "project.dependencies entries must be strings"
            raise TypeError(msg)
        runtime.append(dependency)

    groups = _required_table(data, "dependency-groups")
    python_constraints = python_resolution.group_constraints(data)
    requirements: list[str] = []
    dev = groups.get("dev")
    if not isinstance(dev, list):
        msg = "dependency-groups.dev must be an array"
        raise TypeError(msg)
    managed = {canonicalize_name(pin.name): pin for pin in pins}
    project_name = canonicalize_name(str(project.get("name", "")))
    for raw_requirement in dev:
        if isinstance(raw_requirement, dict):
            requirements.extend(_group_requirements(groups, raw_requirement["include-group"], ("dev",), python_constraints=python_constraints))
            continue
        if not isinstance(raw_requirement, str):
            msg = "dependency-groups.dev entries must be strings"
            raise TypeError(msg)
        try:
            requirement = Requirement(raw_requirement)
        except InvalidRequirement as error:
            msg = f"dependency-groups.dev contains an invalid requirement: {raw_requirement!r}"
            raise ValueError(msg) from error
        name = canonicalize_name(requirement.name)
        if project_name == name and requirement.extras:
            # The maintainer's dev group selects its own optional tool profile.
            # Resolve those local pins, not a different published self dependency.
            extras = _required_table(project, "optional-dependencies")
            for extra in sorted(requirement.extras):
                entries = extras.get(extra)
                if not isinstance(entries, list) or any(not isinstance(entry, str) for entry in entries):
                    raise ValueError(f"project.optional-dependencies.{extra} must be a requirement array")
                requirements.extend(entries)
            continue
        pin = managed.get(name)
        if pin is not None and _exact_pin_version(requirement) == pin.version:
            requirements.append(f"{pin.name}>={pin.version}")
        else:
            requirements.append(raw_requirement)
    dev_constraint = python_constraints.get("dev", "")
    return runtime + [python_resolution.constrain_group(raw, dev_constraint) for raw in requirements]


def resolve_latest_pins(
    pins: list[DevPin], requires_python: SpecifierSet, project_root: Path, *, uv: str = "uv", env: Mapping[str, str] | None = None
) -> list[DevPin]:
    """Resolve a universal set without changing the consumer's files."""
    manifest = project_root / "pyproject.toml"
    text = manifest.read_text(encoding="utf-8")
    requirements = _resolution_requirements(text, pins)
    metadata = python_resolution.script_metadata(text, project_root, str(requires_python), requirements)
    # pip compile only conveys a Python lower bound. Exporting a temporary
    # script lock preserves the full range without changing the consumer lock.
    # uv reads this metadata; the script is never executed.
    with tempfile.TemporaryDirectory(prefix="research-repo-tools-resolve-") as directory:
        source = Path(directory) / "requirements.py"
        source.write_text(
            metadata,
            encoding="utf-8",
            newline="\n",
        )
        result = run_safe_command(
            uv,
            [
                "export",
                "--script",
                str(source),
                "--format",
                "requirements.txt",
                "--no-header",
                "--no-annotate",
                "--no-hashes",
                "--directory",
                str(project_root),
                "--project",
                str(project_root),
            ],
            cwd=project_root,
            env=env,
            timeout=UV_RESOLVE_TIMEOUT_SECONDS,
        )
    return parse_resolution(result.stdout, pins)


def _conventional_manifest(pyproject: Path) -> Path:
    """Resolve a conventional project manifest that uv will target exactly."""
    if pyproject.name != "pyproject.toml":
        msg = f"--pyproject must name a conventional pyproject.toml manifest, got {pyproject}"
        raise ValueError(msg)
    if pyproject.is_symlink():
        msg = f"--pyproject must not be a symbolic link: {pyproject}"
        raise ValueError(msg)
    resolved = pyproject.resolve()
    if not resolved.is_file():
        msg = f"--pyproject must be an existing file: {resolved}"
        raise ValueError(msg)
    for ancestor in resolved.parent.parents:
        candidate = ancestor / "pyproject.toml"
        if not candidate.is_file():
            continue
        data = tomllib.loads(candidate.read_text(encoding="utf-8"))
        tool = data.get("tool")
        uv = tool.get("uv") if isinstance(tool, dict) else None
        if isinstance(uv, dict) and isinstance(uv.get("workspace"), dict) and resolved in project_manifests(ancestor, "python"):
            msg = f"--pyproject must not select a uv workspace member; use the workspace-root manifest instead: {resolved}"
            raise TypeError(msg)
    return resolved


def _masked_manifest(text: str, managed_names: frozenset[str]) -> dict[str, object]:
    """Return parsed manifest data with only managed pin versions masked."""
    data = tomllib.loads(text)
    groups = _required_table(data, "dependency-groups")
    dev = groups.get("dev")
    if not isinstance(dev, list):
        msg = "dependency-groups.dev must be an array"
        raise TypeError(msg)
    masked: list[object] = []
    for entry in dev:
        if not isinstance(entry, str):
            masked.append(entry)
            continue
        try:
            requirement = Requirement(entry)
        except InvalidRequirement:
            masked.append(entry)
            continue
        normalized = canonicalize_name(requirement.name)
        if normalized in managed_names and _exact_pin_version(requirement) is not None:
            masked.append(f"{normalized}==<managed-version>")
        else:
            masked.append(entry)
    groups["dev"] = masked
    return cast("dict[str, object]", data)


def _require_applied_pins(
    pyproject: Path, expected: list[DevPin], original: bytes, *, toolchain: config.ToolchainSettings | None = None, preserve: frozenset[str] = frozenset()
) -> None:
    """Require uv to have changed only the exact requested manifest pins."""
    updated_text = pyproject.read_text(encoding="utf-8")
    _requires_python, actual = parse_project(updated_text, toolchain=toolchain, preserve=preserve)
    expected_versions = {canonicalize_name(pin.name): pin.version for pin in expected}
    actual_versions = {canonicalize_name(pin.name): pin.version for pin in actual}
    if actual_versions != expected_versions:
        msg = f"uv did not apply the resolved development-tool pins to {pyproject}"
        raise ValueError(msg)
    managed_names = frozenset(expected_versions)
    original_text = original.decode("utf-8")
    if _masked_manifest(updated_text, managed_names) != _masked_manifest(original_text, managed_names):
        msg = f"uv changed non-target manifest content in {pyproject}"
        raise ValueError(msg)


def update_dev_pins(
    pyproject: Path,
    *,
    uv: str = "uv",
    toolchain: config.ToolchainSettings | None = None,
    env: Mapping[str, str] | None = None,
    preserve: frozenset[str] = frozenset(),
    policy_root: Path | None = None,
) -> dict[str, tuple[str, str]]:
    """Resolve and apply all changed exact direct pins in one uv transaction."""
    from research_repo_tools.dependency_inventory import verified_owners
    from research_repo_tools.dependency_policy import load_policy

    manifest = _conventional_manifest(pyproject)
    root = policy_root.resolve() if policy_root is not None else manifest.parent
    if not manifest.is_relative_to(root):
        root = manifest.parent  # An explicitly external project owns its own policy.
    policy = load_policy(root)
    if policy is None and root != manifest.parent:
        root = manifest.parent
        policy = load_policy(root)
    directory = manifest.parent.relative_to(root).as_posix()
    preserve = preserve.union(verified_owners(policy, directory))
    uv_lock = manifest.parent / "uv.lock"
    if uv_lock.is_symlink():
        msg = f"uv.lock must not be a symbolic link: {uv_lock}"
        raise ValueError(msg)
    text = manifest.read_text(encoding="utf-8")
    requires_python, current = parse_project(text, toolchain=toolchain, preserve=preserve)
    python_resolution.policy(text, manifest.parent, repository=policy_root)
    python_locks.versions(_read_if_present(uv_lock))
    if not current:
        return {}
    latest = resolve_latest_pins(current, requires_python, manifest.parent, uv=uv, env=env)
    return _apply_dev_pins(manifest, current, latest, uv=uv, env=env, toolchain=toolchain, preserve=preserve, policy=policy if directory == "." else None)


def update_project_groups(
    manifest: Path,
    *,
    uv: str,
    env: Mapping[str, str],
    toolchain: config.ToolchainSettings,
    preserve: frozenset[str] = frozenset(),
    members: tuple[Path, ...] = (),
    owners: Mapping[Path, Mapping[str, str]] | None = None,
) -> dict[str, tuple[str, str]]:
    """Advance root group pins together within the enclosing project update transaction."""
    from research_repo_tools import dependency_inventory, python_tools

    shared = _preserved_names(toolchain, preserve)
    documents = {}
    for path in dict.fromkeys((manifest, *members)):
        original = path.read_bytes()
        text = original.decode("utf-8")
        document = tomllib.loads(text)
        groups = config._table(document.get("dependency-groups", {}), "dependency-groups")
        fixed = shared | python_resolution.fixed_source_names(document)
        if path == manifest:
            # Members inherit root sources, while pin ownership is local to each manifest.
            shared = fixed.copy()
        if owners is not None:
            fixed.update(owners[path])
        selected = {}
        supplier = canonicalize_name(document.get("project", {}).get("name", "")) == python_tools.PACKAGE
        for table, key, requirements, _ in dependency_inventory.requirement_fields(document):
            if table == "dependency-groups":
                pins = _group_pins(groups, key)
                excluded = fixed if canonicalize_name(key) == "dev" else fixed | {python_tools.PACKAGE}
            elif supplier and (table, key) == ("project.optional-dependencies", python_tools.EXTRA):
                pins = {raw: pin for raw in requirements if (pin := _upgradeable_pin(Requirement(raw)))}
                excluded = fixed
            else:
                continue
            eligible = {raw: pin for raw, pin in pins.items() if canonicalize_name(pin.name) not in excluded}
            if eligible:
                selected[table, key] = eligible
        if selected:
            candidate = text
            for (table, key), pins in selected.items():
                candidate = replace_array_strings(candidate, table, key, {raw: f"{pin.name}>={pin.version}" for raw, pin in pins.items()})
            documents[path] = (original, candidate.encode("utf-8"), document, selected)
    if not documents:
        return {}

    root = manifest.parent
    target = ["--directory", str(root), "--project", str(root)]
    for path, (original, floors, _, _) in documents.items():
        replace_if_unchanged(path, original, floors)
    run_safe_command(uv, ["lock", "--upgrade", *target], cwd=root, env=env, timeout=UV_RESOLVE_TIMEOUT_SECONDS)
    changes = {}
    for path, (original, floors, document, selected) in documents.items():
        updated = original.decode("utf-8")
        build_upgrades = {}
        scope = ["--package", document["project"]["name"]] if members else []
        for (table, key), pins in selected.items():
            selection = ["--only-group", key] if table == "dependency-groups" else ["--no-default-groups", "--extra", key]
            result = run_safe_command(
                uv,
                ["export", "--frozen", *scope, *selection, "--format", "requirements-txt", "--no-hashes", "--no-annotate", "--no-header", *target],
                cwd=root,
                env=env,
                timeout=UV_RESOLVE_TIMEOUT_SECONDS,
            )
            latest = parse_resolution(result.stdout, list(pins.values()))
            replacements = {}
            for (raw, old), new in zip(pins.items(), latest, strict=True):
                if old.version != new.version:
                    replacements[raw] = f"{old.name}=={new.version}"
                    label = old.name if key == "dev" else f"{key}.{old.name}"
                    if path != manifest:
                        label = f"{path.relative_to(root).as_posix()} {label}"
                    changes[label] = (old.version, new.version)
                    if table == "dependency-groups" and canonicalize_name(key) == "build":
                        build_upgrades[canonicalize_name(old.name), Version(old.version)] = new.version
            if replacements:
                updated = replace_array_strings(updated, table, key, replacements)
        backend_replacements = {}
        for raw in document.get("build-system", {}).get("requires", []):
            pin = _upgradeable_pin(Requirement(raw))
            if pin and ((version := build_upgrades.get((canonicalize_name(pin.name), Version(pin.version)))) is not None):
                backend_replacements[raw] = f"{pin.name}=={version}"
        if backend_replacements:
            updated = replace_array_strings(updated, "build-system", "requires", backend_replacements)
        replace_if_unchanged(path, floors, updated.encode("utf-8"))
    return changes


def _apply_dev_pins(
    manifest: Path,
    current: list[DevPin],
    latest: list[DevPin],
    *,
    uv: str,
    env: Mapping[str, str] | None,
    toolchain: config.ToolchainSettings | None,
    preserve: frozenset[str],
    policy: DependencyPolicy | None,
) -> dict[str, tuple[str, str]]:
    changes = {}
    for old, new in zip(current, latest, strict=True):
        if canonicalize_name(old.name) != canonicalize_name(new.name) or Version(new.version) < Version(old.version):
            raise ValueError(f"refusing invalid upgrade selection for {old.name}: {old.version} -> {new.version}")
        if old.version != new.version:
            changes[old.name] = (old.version, new.version)
    if not changes:
        return changes

    uv_lock = manifest.parent / "uv.lock"
    with preserve_files((manifest, uv_lock)) as snapshots:
        run_safe_command(
            uv,
            [
                "add",
                "--dev",
                "--no-sync",
                *(f"{pin.name}=={pin.version}" for pin in latest),
                "--directory",
                str(manifest.parent),
                "--project",
                str(manifest.parent),
            ],
            cwd=manifest.parent,
            env=env,
            timeout=UV_ADD_TIMEOUT_SECONDS,
        )
        _require_applied_pins(manifest, latest, snapshots[manifest] or b"", toolchain=toolchain, preserve=preserve)
        python_locks.require_no_downgrades(snapshots[uv_lock], uv_lock)
        if policy is not None:
            from research_repo_tools.dependency_inventory import verify_build_members

            verify_build_members(policy, uv_lock.read_bytes(), snapshots[uv_lock])
    return changes


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = CommandParser(description=__doc__)
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=Path("pyproject.toml"),
        help="project manifest containing dependency-groups.dev",
    )
    parser.add_argument("--uv-executable", default="uv", help="uv executable used for resolution and updates")
    return parser.parse_args(argv)


def _subprocess_detail(error: subprocess.CalledProcessError) -> str:
    """Return captured tool diagnostics when available."""
    stderr = error.stderr.strip() if isinstance(error.stderr, str) else ""
    stdout = error.stdout.strip() if isinstance(error.stdout, str) else ""
    return cast("str", stderr or stdout or str(error))


def main(
    argv: list[str] | None = None, *, toolchain: config.ToolchainSettings | None = None, env: Mapping[str, str] | None = None, policy_root: Path | None = None
) -> int:
    """Advance exact development-tool pins without touching other requirements."""
    args = parse_args(argv)
    try:
        text = args.pyproject.read_text(encoding="utf-8")
        _requires_python, pins = parse_project(text, toolchain=toolchain)
        if not pins:
            python_resolution.policy(text, args.pyproject.parent, repository=policy_root)
            print("No exact direct Python development-tool pins to update.")
            return 0
        changes = update_dev_pins(args.pyproject, uv=args.uv_executable, toolchain=toolchain, env=env, policy_root=policy_root)
    except ExceptionGroup as error:
        expected, unexpected = error.split((ExecutableNotFoundError, OSError, RuntimeError, subprocess.SubprocessError, TypeError, ValueError))
        if expected is not None:
            print(f"failed to update Python development-tool pins: {workflow_diagnostic(format_exception_diagnostics(expected))}", file=sys.stderr)
        if unexpected is not None:
            raise unexpected from None
        return 1
    except subprocess.CalledProcessError as error:
        print(f"failed to update Python development-tool pins: {workflow_diagnostic(_subprocess_detail(error), single_line=True)}", file=sys.stderr)
        return 1
    except (ExecutableNotFoundError, OSError, RuntimeError, subprocess.TimeoutExpired, TypeError, ValueError, tomllib.TOMLDecodeError) as error:
        print(f"failed to update Python development-tool pins: {workflow_diagnostic(format_exception_diagnostics(error), single_line=True)}", file=sys.stderr)
        return 1

    if not changes:
        print("Python development-tool pins are already current.")
        return 0
    for name, (old_version, new_version) in changes.items():
        print(f"Updated {name}: {old_version} -> {new_version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
