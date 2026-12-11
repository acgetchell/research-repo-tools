"""Parse the workspace package identities shared by Cargo metadata consumers."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from research_repo_tools.evidence import _load_json, _object, _string


@dataclass(frozen=True, slots=True)
class WorkspacePackage:
    """Validated identity plus the native fields each consumer still needs to parse."""

    name: str
    package_id: str
    fields: Mapping[str, object]


def workspace_packages(metadata: dict[str, object]) -> dict[str, WorkspacePackage]:
    """Index the declared workspace members by their unique Cargo package names."""
    if type(metadata.get("version")) is not int or metadata["version"] != 1:
        raise ValueError("Cargo metadata version must be integer 1")
    members = metadata.get("workspace_members")
    if not isinstance(members, list) or not members:
        raise ValueError("Cargo workspace_members must be an array with at least one entry")
    member_ids = {_string(member, "Cargo workspace member ID") for member in members}
    if len(member_ids) != len(members):
        raise ValueError("Cargo workspace_members must contain unique strings")
    records = metadata.get("packages")
    if not isinstance(records, list) or not records:
        raise ValueError("Cargo metadata packages must be a nonempty array")
    seen: set[str] = set()
    packages = {}
    for record in records:
        fields = _object(record, "Cargo package")
        package_id = _string(fields.pop("id", None), "Cargo package id")
        if package_id in seen:
            raise ValueError("Cargo workspace package identities are missing or duplicated")
        seen.add(package_id)
        if package_id in member_ids:
            name = _string(fields.pop("name", None), "Cargo package name")
            if name in packages:
                raise ValueError(f"duplicate Cargo workspace package name: {name}")
            packages[name] = WorkspacePackage(name, package_id, MappingProxyType(fields))
    if member_ids - seen:
        raise ValueError("Cargo workspace package identities are missing or duplicated")
    return packages


def compiler_artifacts(output: bytes, package_id: str) -> Iterator[tuple[dict[str, object], object]]:
    """Read Cargo's LF-delimited messages and select the requested package's native target and executable fields."""
    for line in output.removesuffix(b"\n").split(b"\n"):
        message = _object(_load_json(line, "Cargo build message"), "Cargo build message")
        reason = _string(message.get("reason"), "Cargo build message reason")
        if reason == "compiler-artifact" and message.get("package_id") == package_id:
            yield _object(message.get("target"), "Cargo artifact target"), message.get("executable")
