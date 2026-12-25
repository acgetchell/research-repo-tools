"""Parse the shared toolchain contract before running any installers."""

import os
import platform
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from packaging.specifiers import SpecifierSet

from research_repo_tools import files, rust_msrv, toml_source
from research_repo_tools._parsed_values import table
from research_repo_tools.config import Config
from research_repo_tools.tool_pins import SEMVER, STABLE

# Package -> executable and the arguments needed for its version command.
# Some Cargo subcommands need their subcommand argument even when invoked directly.
CARGO_TOOLS = {
    "cargo-audit": ("cargo-audit", ("--version",)),
    "cargo-deny": ("cargo-deny", ("--version",)),
    "cargo-edit": ("cargo-upgrade", ("upgrade", "--version")),
    "cargo-llvm-cov": ("cargo-llvm-cov", ("llvm-cov", "--version")),
    "cargo-machete": ("cargo-machete", ("--version",)),
    "cargo-nextest": ("cargo-nextest", ("nextest", "--version")),
    "clippy-sarif": ("clippy-sarif", ("--version",)),
    "dprint": ("dprint", ("--version",)),
    "git-cliff": ("git-cliff", ("--version",)),
    "rumdl": ("rumdl", ("--version",)),
    "samply": ("samply", ("--version",)),
    "sarif-fmt": ("sarif-fmt", ("--version",)),
    "taplo-cli": ("taplo", ("--version",)),
    "tectonic": ("tectonic", ("--version",)),
    "tex-fmt": ("tex-fmt", ("--version",)),
    "typos-cli": ("typos", ("--version",)),
    "zizmor": ("zizmor", ("--version",)),
}
RUSTUP_VERSION = "1.29.1"
RUST_TRIM_PATHS = "all"
TRIM_PATHS_MINIMUM = (1, 101)
TRIM_PATHS_REQUIREMENT = "Rust 1.101 or newer. Raise rust-version manually or set inherit-rust-msrv = true"


@dataclass(frozen=True)
class CargoTool:
    """A versioned Cargo package and the executable and arguments used to verify its installation."""

    package: str
    version: str
    binary: str
    version_args: tuple[str, ...]

    @property
    def version_label(self) -> str:
        """Return the tool-specific label used to interpret version output."""
        return {"cargo-edit": "cargo-edit-upgrade", "cargo-machete": "", "tectonic": "Tectonic", "typos-cli": "typos-cli"}.get(self.package, self.binary)


@dataclass(frozen=True)
class RustToolchain:
    """The selected Rust channel, installation profile, components, and compilation targets."""

    channel: str
    components: tuple[str, ...]
    targets: tuple[str, ...]
    profile: str


@dataclass(frozen=True)
class BinaryTool:
    """A prebuilt executable selected by tool name and pinned version."""

    name: str
    version: str


@dataclass(frozen=True)
class Toolchain:
    """The resolved toolchain requirements for a consumer root, including optional Rust and binary tools."""

    root: Path
    uv: str
    python: str
    rust: RustToolchain | None
    cargo: tuple[CargoTool, ...]
    requires_python: str = ">=3.15"
    binaries: tuple[BinaryTool, ...] = ()

    @property
    def python_request(self) -> str:
        """Resolve a minor selector within the project's Python constraints."""
        suffix = ".*" if self.python.count(".") == 1 else ""
        return str(SpecifierSet(f"=={self.python}{suffix}") & SpecifierSet(self.requires_python))


def _names(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not re.fullmatch(r"[a-zA-Z0-9]+(?:[-_][a-zA-Z0-9]+)*", item) for item in value):
        raise ValueError(f"{field} must be a list of component/target names")
    if len(set(value)) != len(value):
        raise ValueError(f"{field} contains duplicate names")
    return cast(tuple[str, ...], tuple(value))


def shared_rust_channel(package: Path | None = None) -> str:
    """Read the compiler pin shipped with the selected RRT distribution."""
    directory = Path(__file__).resolve().parent if package is None else package
    pin = directory / "rust-toolchain.toml"
    if package is None and not pin.exists() and directory.parent.name == "src":
        # Editable installs read the same input that Hatch includes in wheels.
        pin = directory.parents[1] / "rust-toolchain.toml"
    table = tomllib.loads(pin.read_bytes().decode("utf-8")).get("toolchain")
    channel = table.get("channel") if isinstance(table, dict) else None
    if not isinstance(channel, str) or not STABLE.fullmatch(channel):
        raise ValueError("the selected RRT release must supply a stable Rust X.Y.Z channel")
    return channel


def adopted_rust_pin(original: bytes, channel: str) -> bytes:
    """Update only the consumer channel, retaining matching files byte for byte."""
    text = original.decode("utf-8")
    table = tomllib.loads(text).get("toolchain")
    if not isinstance(table, dict) or not isinstance(table.get("channel"), str):
        raise ValueError("inherit-rust requires a checked-in rust-toolchain.toml with a channel")
    if table["channel"] == channel:
        return original
    return toml_source.replace_flat_table_string(text, "toolchain", "channel", channel).encode("utf-8")


def root_cargo_manifest(root: Path) -> bytes | None:
    """Snapshot the optional workspace manifest without following links."""
    path = root / "Cargo.toml"
    if not files._regular_or_missing(path):
        raise ValueError("inherit-rust requires a regular Cargo.toml without links when present")
    return files._read_if_present(path)


@dataclass(frozen=True, slots=True)
class ProfileDrift:
    """Report incompatible minimums before suggesting unsupported profile edits."""

    minimums: dict[str, str]
    profiles: dict[str, str | None]


def _supports_trim_paths(version: str) -> bool:
    # Cargo accepts a bare major, major.minor, or major.minor.patch.
    full = version + ".0" * (2 - version.count("."))
    if not STABLE.fullmatch(full):
        raise ValueError(f"invalid Cargo rust-version {version!r}")
    return tuple(map(int, full.split(".")[:2])) >= TRIM_PATHS_MINIMUM


def trim_paths_drift(manifest: bytes | None, channel: str) -> ProfileDrift:
    """Check Cargo compatibility before the profiles inherited by tests and benchmarks."""
    if manifest is None:
        return ProfileDrift({}, {})
    if not _supports_trim_paths(channel):
        raise ValueError(f"trim-paths requires a supplier with Rust 1.101 or newer, found {channel}")
    document = tomllib.loads(manifest.decode("utf-8"))
    owners = rust_msrv.owners("Cargo.toml", document, required=False)
    incompatible = {owner: version for (_, owner), version in owners.items() if not _supports_trim_paths(version)}
    if incompatible:
        return ProfileDrift(incompatible, {})
    profiles = table(document.get("profile", {}), "Cargo.toml profile")
    drift: dict[str, str | None] = {}
    for name in ("dev", "release"):
        profile = table(profiles.get(name, {}), f"Cargo.toml profile.{name}")
        actual = profile.get("trim-paths")
        if actual is not None and not isinstance(actual, str):
            raise ValueError(f"Cargo.toml profile.{name}.trim-paths must be a string")
        if actual != RUST_TRIM_PATHS:
            drift[name] = actual
    return ProfileDrift({}, drift)


def rust_adoption_changes(
    originals: Mapping[str, bytes | None], channel: str, *, inherit_msrv: bool, selection: rust_msrv.MsrvSelection | None = None
) -> dict[str, bytes]:
    """Plan compiler, workspace profile and optional MSRV changes together."""
    pin = originals.get("rust-toolchain.toml")
    if pin is None:
        raise ValueError("inherit-rust requires a tracked rust-toolchain.toml")
    changes: dict[str, bytes] = {}
    if (updated := adopted_rust_pin(pin, channel)) != pin:
        changes["rust-toolchain.toml"] = updated
    if inherit_msrv:
        changes.update((selection or rust_msrv.select(None, originals)).changes(channel))
    # Compose profile edits with any rust-version change in the same manifest.
    cargo = changes.get("Cargo.toml", originals.get("Cargo.toml"))
    drift = trim_paths_drift(cargo, channel)
    if drift.minimums:
        conflicts = ", ".join(f"{owner}.rust-version={value!r}" for owner, value in drift.minimums.items())
        raise ValueError(f"Cargo.toml {conflicts} is incompatible with trim-paths. Use {TRIM_PATHS_REQUIREMENT}")
    if cargo is not None and drift.profiles:
        text = cargo.decode("utf-8")
        for name in drift.profiles:
            text = toml_source.set_table_string(text, f"profile.{name}", "trim-paths", RUST_TRIM_PATHS)
        changes["Cargo.toml"] = text.encode("utf-8")
    return changes


def uv_pin(document: Mapping[str, Any]) -> str:
    """Read the exact project uv version shared with checkout-free runners."""
    try:
        uv = document["tool"]["uv"]["required-version"]
    except (KeyError, TypeError) as error:
        raise ValueError('toolchain setup requires [tool.uv] required-version = "==X.Y.Z"') from error
    if not isinstance(uv, str) or not uv.startswith("==") or not STABLE.fullmatch(uv[2:]):
        raise ValueError("tool.uv.required-version must pin exactly ==X.Y.Z")
    if tuple(map(int, uv[2:].split("."))) < (0, 12, 10):
        raise ValueError("toolchain setup requires uv 0.12.10 or newer")
    return uv[2:]


def load(settings: Config) -> Toolchain:
    """Require exact pins; floating toolchain updates belong to an explicit upgrade."""
    root = settings.root
    document = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    if settings.toolchain.inherit_python:
        from research_repo_tools.python_baseline import check

        check(root, document)
    if settings.toolchain.inherit_python_tools:
        from research_repo_tools.python_tools import check_declarations

        check_declarations(document)
    uv = uv_pin(document)
    python = (root / ".python-version").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"3\.(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))?", python):
        raise ValueError(".python-version must select Python as 3.MINOR[.PATCH]")
    project = document.get("project", {})
    if not isinstance(project, dict):
        raise ValueError("project must be a table")
    requires = project.get("requires-python", ">=3.15")
    if not isinstance(requires, str):
        raise ValueError("project.requires-python must be a version specifier string")
    constraints = SpecifierSet(requires)
    # A minor selector is a range, not patch zero. Reject empty intersections
    # before uv resolves an available interpreter and Runtime verifies it.
    if python.count(".") == 1:
        compatible = not (SpecifierSet(f"=={python}.*") & constraints).is_unsatisfiable()
    else:
        compatible = python in constraints
    if not compatible:
        raise ValueError(".python-version must satisfy project.requires-python; run the target pinned package's toolchain adopt --dry-run, then --apply")
    from research_repo_tools.python_baseline import check_minimum

    check_minimum(root, document)
    rust = None
    rust_file = root / "rust-toolchain.toml"
    if rust_file.exists():
        rust_document = tomllib.loads(rust_file.read_text(encoding="utf-8"))
        table = rust_document.get("toolchain")
        if set(rust_document) != {"toolchain"} or not isinstance(table, dict) or set(table) - {"channel", "components", "targets", "profile"}:
            raise ValueError("rust-toolchain.toml requires a toolchain table with channel, components, targets, and profile only")
        channel = table.get("channel")
        if not isinstance(channel, str) or not STABLE.fullmatch(channel):
            raise ValueError("rust-toolchain.toml channel must pin a stable X.Y.Z release")
        profile = table.get("profile", "minimal")
        if not isinstance(profile, str) or profile not in {"minimal", "default"}:
            raise ValueError("rust-toolchain.toml profile must be minimal or default")
        components = _names(table.get("components", []), "toolchain.components")
        # These are the documented default profile additions to the minimal profile.
        if profile == "default":
            components = tuple(sorted(set(components) | {"clippy", "rustfmt", "rust-docs"}))
        rust = RustToolchain(channel, components, _names(table.get("targets", []), "toolchain.targets"), profile)
    tools = settings.toolchain.cargo
    cargo = []
    for package, version in sorted(tools.items()):
        if package not in CARGO_TOOLS:
            raise ValueError(f"unsupported Cargo tool {package!r}; supported packages: {', '.join(CARGO_TOOLS)}; just is supplied by rust-just")
        if not isinstance(version, str) or not SEMVER.fullmatch(version):
            raise ValueError(f"toolchain.cargo.{package} must pin a canonical SemVer")
        binary, args = CARGO_TOOLS[package]
        cargo.append(CargoTool(package, version, binary, args))
    if cargo and rust is None:
        raise ValueError("Cargo tools require a pinned rust-toolchain.toml")
    binaries = []
    if overlap := settings.toolchain.cargo.keys() & settings.toolchain.binaries.keys():
        raise ValueError(f"tool ownership is ambiguous between Cargo and prebuilt declarations: {', '.join(sorted(overlap))}")
    for name, version in sorted(settings.toolchain.binaries.items()):
        if name not in {"dprint", "gitleaks", "osv-scanner", "rumdl"} or not STABLE.fullmatch(version):
            raise ValueError("toolchain.binaries supports exact stable X.Y.Z pins for dprint, gitleaks, osv-scanner, and rumdl; Just is supplied by rust-just")
        binaries.append(BinaryTool(name, version))
    return Toolchain(root, uv, python, rust, tuple(cargo), requires, tuple(binaries))


def host_target() -> str:
    """Return the managed tool target for supported host OS, architecture, and libc combinations."""
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(machine)
    system = platform.system()
    suffix = {"Darwin": "apple-darwin", "Linux": "unknown-linux-gnu", "Windows": "pc-windows-msvc"}.get(system)
    if arch is None or suffix is None or (system == "Linux" and platform.libc_ver()[0] != "glibc"):
        raise ValueError("toolchain installation supports x86_64/aarch64 macOS, glibc Linux, and Windows MSVC")
    return f"{arch}-{suffix}"


def home() -> Path:
    """Locate the shared cache for managed Rust and Cargo installations."""
    override = os.environ.get("RESEARCH_REPO_TOOLS_HOME")
    if override not in (None, ""):
        result = Path(override).expanduser()
        if not result.is_absolute():
            raise ValueError("RESEARCH_REPO_TOOLS_HOME must be absolute")
        return result
    return Path.home() / ".cache" / "research-repo-tools"


def executable(directory: Path, name: str) -> Path:
    """Construct the platform-specific executable path in the supplied directory."""
    return directory / (name + ".exe" if os.name == "nt" else name)
