"""Build declared native calibration targets and identify their actual Cargo executables."""

import re
from collections import ChainMap
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from research_repo_tools._calibration_process import capture
from research_repo_tools._cargo_metadata import compiler_artifacts, workspace_packages
from research_repo_tools.cargo_fingerprint import _require_workspace_lock_env, _workspace_lock_layers
from research_repo_tools.command_timing import _deadline
from research_repo_tools.evidence import _load_json, _object, _string
from research_repo_tools.measurement import _strings
from research_repo_tools.process import resolve_executable
from research_repo_tools.publication_config import _table


def environment(raw: object) -> dict[str, str]:
    """Copy literal environment overrides, rejecting NUL values and case-insensitive name collisions."""
    values = _object(raw, "environment")
    result = {}
    seen: set[str] = set()
    for name, value in values.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or not isinstance(value, str) or "\0" in value:
            raise ValueError("environment requires literal variable names and string values without NUL")
        folded = name.upper()
        if folded in seen:
            raise ValueError("environment names must be distinct on Windows")
        seen.add(folded)
        result[name] = value
    return result


def _name(value: object, field: str) -> str:
    name = _string(value, field)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", name):
        raise ValueError(f"invalid Cargo {field}: {name}")
    return name


def _features(value: object) -> tuple[str, ...]:
    features = _strings(value, "Cargo features", nonempty=False)
    if any(name.startswith("-") or re.search(r"[\s,]", name) for name in features):
        raise ValueError("declare individual Cargo features")
    return features


@dataclass(frozen=True, slots=True)
class Target:
    """A Cargo package and benchmark target with its shared feature selection."""

    package: str
    bench: str
    features: tuple[str, ...]
    default_features: bool

    def __post_init__(self) -> None:
        _name(self.package, "package")
        _name(self.bench, "bench")
        if type(self.default_features) is not bool:
            raise ValueError("default-features must be a boolean")
        object.__setattr__(self, "features", _features(self.features))


@dataclass(frozen=True, slots=True)
class Arm:
    """Extra features and environment variables for one calibration build."""

    features: tuple[str, ...]
    env: Mapping[str, str]

    def __post_init__(self) -> None:
        object.__setattr__(self, "env", MappingProxyType(environment(dict(self.env))))
        _require_workspace_lock_env(self.env)
        object.__setattr__(self, "features", _features(self.features))


@dataclass(frozen=True, slots=True)
class Cargo:
    """Build policy for the baseline and slowdown versions of the declared benchmarks."""

    targets: Mapping[str, Target]
    arms: Mapping[str, Arm]
    profile: str
    triple: str | None
    timeout: float

    def __post_init__(self) -> None:
        if set(self.arms) != {"baseline", "slowdown"} or any(not isinstance(arm, Arm) for arm in self.arms.values()):  # ty: ignore[redundant-condition-strict]  Protect direct construction.
            raise ValueError("Cargo requires baseline and slowdown build arms")
        for alias, target in self.targets.items():
            _name(alias, "target alias")
            if not isinstance(target, Target):
                raise ValueError("Cargo target aliases require benchmark targets")
        _name(self.profile, "profile")
        if self.triple is not None:
            _name(self.triple, "target")
        _deadline(self.timeout)
        object.__setattr__(self, "targets", MappingProxyType(dict(self.targets)))
        object.__setattr__(self, "arms", MappingProxyType(dict(self.arms)))

    @classmethod
    def parse(cls, raw: object) -> Cargo:
        """Parse both build arms and their targets, defaulting to the bench profile and host target."""
        table = _table(raw, "cargo", {"targets", "baseline", "slowdown"}, {"profile", "target", "timeout"})
        targets = {}
        for alias, value in _object(table["targets"], "Cargo targets").items():
            row = _table(value, "Cargo target", {"package", "bench"}, {"features", "default-features"})
            default = row.get("default-features", True)
            if not isinstance(default, bool):
                raise ValueError("default-features must be a boolean")
            targets[alias] = Target(_name(row["package"], "package"), _name(row["bench"], "bench"), _features(row.get("features", [])), default)
        arms = {}
        for name in ("baseline", "slowdown"):
            settings = _table(table[name], f"Cargo {name}", set(), {"features", "env"})
            arms[name] = Arm(_features(settings.get("features", [])), environment(settings.get("env", {})))
        return cls(
            targets,
            arms,
            _name(table.get("profile", "bench"), "profile"),
            _name(table["target"], "target") if "target" in table else None,
            _deadline(table.get("timeout", 600)),
        )

    def build(self, root: Path, directory: Path, env: dict[str, str], targets: set[str]) -> dict[str, dict[str, str]]:
        """Build each arm in fresh isolated compiler storage and return root-relative paths."""
        _workspace_lock_layers(root, env)
        compiler_env = ChainMap({"RUSTC": str(resolve_executable("rustc", cwd=root, env=env))}, env)
        reserved = {key.upper() for key in compiler_env} | {"CARGO_HOME", "RUSTUP_HOME", "CARGO_BUILD_BUILD_DIR", "CARGO_TARGET_DIR", "RUSTUP_TOOLCHAIN"}
        if any(key.upper() in reserved for arm in self.arms.values() for key in arm.env):
            raise ValueError("Cargo arm variables must preserve the selected toolchain, environment and isolated storage")
        if unknown := targets - self.targets.keys():
            raise ValueError(f"undeclared Cargo targets: {sorted(unknown)}")
        metadata = capture(root, ("cargo", "metadata", "--locked", "--no-deps", "--format-version=1"), compiler_env, self.timeout)
        packages = workspace_packages(_object(_load_json(metadata, "Cargo metadata"), "Cargo metadata"))
        for alias in sorted(targets):
            if self.targets[alias].package not in packages:
                raise ValueError(f"unknown Cargo workspace package {self.targets[alias].package}")
        artifacts = {}
        for name, arm in self.arms.items():
            storage = directory / name
            build_env = ChainMap({**arm.env, "CARGO_BUILD_BUILD_DIR": str(storage)}, compiler_env)
            selected = {}
            for alias in sorted(targets):
                target = self.targets[alias]
                argv = [
                    "cargo",
                    "build",
                    "--locked",
                    "--profile",
                    self.profile,
                    "--package",
                    target.package,
                    "--bench",
                    target.bench,
                    "--message-format=json-render-diagnostics",
                    "--target-dir",
                    str(storage),
                ]
                if self.triple is not None:
                    argv.extend(("--target", self.triple))
                if features := target.features + arm.features:
                    argv.extend(("--features", ",".join(features)))
                if not target.default_features:
                    argv.append("--no-default-features")
                output = capture(root, tuple(argv), build_env, self.timeout)
                paths = [
                    Path(_string(path, "Cargo benchmark executable"))
                    for artifact, path in compiler_artifacts(output, packages[target.package].package_id)
                    if artifact.get("name") == target.bench and artifact.get("kind") == ["bench"] and path is not None
                ]
                executable = paths[0].resolve(strict=True) if len(paths) == 1 and paths[0].is_absolute() else None
                if executable is None or not executable.is_relative_to(storage) or not executable.is_file():
                    raise ValueError(f"Cargo must report one executable in its isolated {name} build for {target.package}/{target.bench}")
                selected[alias] = executable.relative_to(root).as_posix()
            artifacts[name] = selected
        return artifacts
