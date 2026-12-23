"""Carry project-only uv policy into disposable, read-only pin resolution."""

import json
import tomllib
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from packaging._parser import MarkerItem, MarkerList, Value, Variable
from packaging.markers import Marker
from packaging.ranges import VersionRange
from packaging.requirements import Requirement
from packaging.specifiers import InvalidSpecifier, Specifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from research_repo_tools.config import _table
from research_repo_tools.toml_source import string_literal, uv_settings

# Other uv resolver/build/authentication settings are read from the selected
# project's configuration by --directory/--project. These project metadata
# fields must also be present on the PEP 723 target itself.
PROJECT_POLICY = frozenset(
    {
        "build-constraint-dependencies",
        "constraint-dependencies",
        "dependency-metadata",
        "environments",
        "exclude-dependencies",
        "index",
        "override-dependencies",
        "required-environments",
        "sources",
    }
)


def _literal(value: object) -> str:
    """Encode the bounded TOML values used by uv metadata, never executable text."""
    if isinstance(value, str):
        return string_literal(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_literal(item) for item in value) + "]"
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return "{" + ", ".join(f"{string_literal(key)} = {_literal(item)}" for key, item in value.items()) + "}"
    raise ValueError("unsupported uv resolution metadata value")


def validate_git_sources(document: dict[str, object]) -> None:
    """Reject moving or ambiguous Git sources before any project or workspace update."""
    from research_repo_tools.dependency_provenance import _git, _source
    from research_repo_tools.dependency_sources import relative_directory

    uv = uv_settings(document)
    for name, entries in _table(uv.get("sources", {}), "tool.uv.sources").items():
        if any(isinstance(entry, dict) and "git" in entry for entry in (entries if isinstance(entries, list) else [entries])):
            try:
                source = _source(document, canonicalize_name(name))
                if isinstance(source, dict) and "subdirectory" in source:
                    source = source.copy()
                    relative_directory(source.pop("subdirectory"))
                _git(source)
            except ValueError as error:
                raise ValueError(f"unsupported tool.uv.sources.{name}: {error}") from error


def constraint_requirements(uv: Mapping[str, object], field: str) -> list[str]:
    """Read the requirement strings without altering uv's artifact hash constraints."""
    entries = uv.get(field, [])
    if not isinstance(entries, list):
        raise ValueError(f"tool.uv.{field} must be a requirement array")
    requirements = []
    for entry in entries:
        if field == "build-constraint-dependencies" and isinstance(entry, dict):
            hashes = entry.get("hashes")
            if not isinstance(hashes, list) or not all(isinstance(digest, str) for digest in hashes):
                raise ValueError(f"tool.uv.{field} tables require a hashes array of strings")
            entry = entry.get("requirement")
        if not isinstance(entry, str):
            raise ValueError(f"tool.uv.{field} contains an invalid requirement entry")
        requirements.append(entry)
    return requirements


def policy(text: str, root: Path, *, repository: Path | None = None) -> dict[str, object]:
    """Validate sources before writes; retain index and fixed-source identity."""
    data = tomllib.loads(text)
    uv = uv_settings(data)
    for name in ("workspace", "conflicts", "dev-dependencies"):
        if uv.get(name):
            raise ValueError(f"Python pin updates do not support tool.uv.{name}; update this project explicitly with uv")
    project = _table(data.get("project", {}), "project")
    dynamic = project.get("dynamic", [])
    if not isinstance(dynamic, list):
        raise ValueError("project.dynamic must be an array")
    if "dependencies" in dynamic:
        raise ValueError("Python pin updates require static project dependencies")
    validate_git_sources(data)
    sources = _table(uv.get("sources", {}), "tool.uv.sources")
    for name, entries in sources.items():
        if isinstance(entries, dict) and "git" in entries:
            continue
        for entry in entries if isinstance(entries, list) else [entries]:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str) and not set(entry) - {"path", "marker"}:
                path = Path(entry["path"])
                if path.is_absolute() and path.is_file() and path.name.endswith((".whl", ".tar.gz", ".zip")):
                    continue
            if not isinstance(entry, dict) or not isinstance(entry.get("index"), str) or set(entry) - {"index", "marker"}:
                raise ValueError(
                    f"unsupported tool.uv.sources.{name}: pin updates support named indexes, absolute wheel/sdist files with optional markers, "
                    "and exact development Git sources; relative paths, directories, workspace/URL/group/extra sources require explicit uv maintenance"
                )
    result = {key: value for key, value in uv.items() if key in PROJECT_POLICY}
    if "index" in result:
        indexes = result["index"]
        if not isinstance(indexes, list):
            raise ValueError("tool.uv.index must be an array of tables")
        for entry in indexes:
            if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                raise ValueError("each tool.uv.index must declare a URL")
            url = entry["url"]
            # A local simple index is relative to the consumer, not to the
            # temporary script. URLs (including embedded auth) remain intact.
            if not urlsplit(url).scheme or Path(url).is_absolute():
                entry["url"] = (root / url).resolve().as_uri()
    from research_repo_tools import dependency_inventory

    dependency_inventory.requirement_fields(data, independent=True)
    project = root.resolve()
    dependency_inventory.check_uv_configuration(project, repository.resolve() if repository is not None else project, data, independent=True)
    return result


def fixed_source_names(document: dict[str, object]) -> set[str]:
    """Collect packages with any Git, path, URL, or workspace source instead of an upgrade index."""
    uv = uv_settings(document)
    sources = _table(uv.get("sources", {}), "tool.uv.sources")
    return {
        canonicalize_name(name)
        for name, entries in sources.items()
        for entry in (entries if isinstance(entries, list) else [entries])
        if isinstance(entry, dict) and entry.keys() & {"git", "path", "url", "workspace"}
    }


def group_names(groups: Mapping[str, object]) -> dict[str, str]:
    """Index original uv group names by normalized name and reject duplicates."""
    result: dict[str, str] = {}
    for name in groups:
        normalized = canonicalize_name(name)
        if normalized in result:
            raise ValueError(f"duplicate normalized uv dependency group: {name}")
        result[normalized] = name
    return result


def group_constraints(document: dict[str, object]) -> dict[str, str]:
    """Retain per-group Python support when flattening the dev include closure."""
    uv = uv_settings(document)
    groups = _table(uv.get("dependency-groups", {}), "tool.uv.dependency-groups")
    result = {}
    for group, name in group_names(groups).items():
        entry = _table(groups[name], f"tool.uv.dependency-groups.{name}")
        requirement = entry.get("requires-python")
        if set(entry) != {"requires-python"} or not isinstance(requirement, str):
            raise ValueError(f"unsupported tool.uv.dependency-groups.{name}: expected requires-python")
        specifiers = SpecifierSet(requirement)
        if specifiers.is_unsatisfiable():
            raise ValueError(f"tool.uv.dependency-groups.{name}.requires-python has no matching versions")
        result[group] = str(specifiers)
    return result


def _release_series(operator: str, start: str, end: str) -> VersionRange:
    if operator == "==":
        return SpecifierSet(f">={start}.dev0,<{end}").to_range()
    return SpecifierSet(f"<{start}").to_range() | SpecifierSet(f">={end}.dev0").to_range()


def _minor_marker_support(specifier: Specifier) -> VersionRange:
    """Lift a comparison on major.minor into the corresponding release series."""
    operator = specifier.operator
    literal = specifier.version
    if operator == "===":
        return VersionRange.full()
    prefix = literal.removesuffix(".*")
    boundary = Version(prefix)
    if boundary.epoch:
        return VersionRange.full()
    minor = Version(f"{boundary.major}.{boundary.minor}")
    next_minor = f"{boundary.major}.{boundary.minor + 1}"
    if prefix != literal and len(boundary.release) == 1:
        return _release_series(operator, str(boundary.major), str(boundary.major + 1))
    inclusive = specifier.contains(minor, prereleases=True)
    match operator:
        case "==" | "!=":
            if (operator == "==") == inclusive:
                return _release_series(operator, str(minor), next_minor)
            return VersionRange.empty() if operator == "==" else VersionRange.full()
        case "<" | "<=":
            return SpecifierSet(f"<{next_minor if inclusive else minor}").to_range()
        case ">" | ">=":
            return SpecifierSet(f">={minor if inclusive else next_minor}.dev0").to_range()
        case "~=":
            prefix = ".".join(map(str, boundary.release[:-1]))
            return SpecifierSet(f">={minor if inclusive else next_minor}.dev0,=={prefix}.*").to_range()
        case _:  # pragma: no cover - Specifier validates operators
            return VersionRange.full()


def _marker_atom_support(atom: MarkerItem) -> VersionRange:
    lhs, op, rhs = atom
    operator = op.value
    if isinstance(lhs, Variable) and isinstance(rhs, Value):
        variable, literal = lhs.value, rhs.value
    elif isinstance(rhs, Variable) and isinstance(lhs, Value) and rhs.value == "python_version":
        variable, literal = rhs.value, lhs.value
        parts = literal.split(".")
        if operator not in {"<", "<=", "==", "!=", ">=", ">"} or len(parts) != 2 or not all(part.isascii() and part.isdecimal() for part in parts):
            return VersionRange.full()
        operator = {"<": ">", "<=": ">=", ">=": "<=", ">": "<"}.get(operator, operator)
    else:
        return VersionRange.full()
    if variable not in {"python_full_version", "python_version"}:
        return VersionRange.full()
    try:
        specifier = Specifier(f"{operator}{literal}")
    except InvalidSpecifier:
        return VersionRange.full()
    if variable == "python_full_version":
        return SpecifierSet(str(specifier)).to_range()
    return _minor_marker_support(specifier)


def _marker_python_support(markers: MarkerList) -> VersionRange:
    # Marker groups join with OR, with AND taking precedence within each group.
    alternatives, group = VersionRange.empty(), VersionRange.full()
    for marker in markers:
        if marker == "or":
            alternatives |= group
            group = VersionRange.full()
        elif isinstance(marker, list):
            group &= _marker_python_support(marker)
        elif isinstance(marker, tuple):
            group &= _marker_atom_support(marker)
    return alternatives | group


def marker_python_support(marker: Marker | None) -> VersionRange:
    """Project a dependency marker onto Python versions across environments.

    Unknown conditions retain the full possible range. Native uv resolution
    still validates the candidate against the actual dependency markers.
    """
    # Packaging exposes evaluation for a single environment. Its parsed tree
    # preserves the Boolean structure needed to reason across environments.
    return VersionRange.full() if marker is None else _marker_python_support(marker._markers)


def constrain_requirement(raw: str, marker: Marker | None) -> str:
    """Apply the enclosing group or extra's marker to a requirement."""
    if marker is None:
        return raw
    requirement = Requirement(raw)
    requirement.marker = marker if requirement.marker is None else requirement.marker & marker
    return str(requirement)


def constrain_group(raw: str, python: str) -> str:
    """Intersect a requirement's existing marker with the group's Python version conditions."""
    if not python:
        return raw
    conditions = [f"python_full_version {specifier.operator} {json.dumps(specifier.version)}" for specifier in sorted(SpecifierSet(python), key=str)]
    return constrain_requirement(raw, Marker(" and ".join(conditions)))


def require_registry_requirement(raw: str) -> None:
    """Reject a requirement with a direct reference before attempting registry pin resolution."""
    if Requirement(raw).url is not None:
        raise ValueError("Python pin updates do not support direct URL/path/Git requirements; use a named package index")


def script_metadata(text: str, root: Path, requires_python: str, requirements: list[str]) -> str:
    """Render PEP 723 script metadata with the project's uv resolution options."""
    for raw in requirements:
        require_registry_requirement(raw)
    metadata: dict[str, object] = {"requires-python": requires_python, "dependencies": requirements}
    options = policy(text, root)
    if options:
        metadata["tool"] = {"uv": options}
    document = "\n".join(f"{string_literal(key)} = {_literal(value)}" for key, value in metadata.items())
    tomllib.loads(document)
    return "# /// script\n" + "\n".join("# " + line for line in document.split("\n")) + "\n# ///\n"
