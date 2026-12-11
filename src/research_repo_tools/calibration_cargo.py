"""Build declared native calibration targets and identify their actual Cargo executables."""

import json
import re
from collections import ChainMap
from dataclasses import dataclass
from pathlib import Path

from research_repo_tools._calibration_process import capture
from research_repo_tools.command_timing import _deadline
from research_repo_tools.evidence import _object, _string
from research_repo_tools.measurement import _strings
from research_repo_tools.process import resolve_executable
from research_repo_tools.publication_config import _table


def environment(raw: object) -> dict[str, str]:
    values = _object(raw, "environment")
    result = {}
    for name, value in values.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or not isinstance(value, str) or "\0" in value:
            raise ValueError("environment requires literal variable names and string values without NUL")
        if name.upper() in {key.upper() for key in result}:
            raise ValueError("environment names must be distinct on Windows")
        result[name] = value
    return result


def _name(value: object, field: str) -> str:
    name = _string(value, field)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", name):
        raise ValueError(f"invalid Cargo {field}: {name}")
    return name


def _features(raw: dict[str, object]) -> tuple[str, ...]:
    features = _strings(raw.get("features", []), "Cargo features", nonempty=False)
    if any(name.startswith("-") or re.search(r"[\s,]", name) for name in features):
        raise ValueError("declare individual Cargo features")
    return features


@dataclass(frozen=True, slots=True)
class Target:
    package: str
    bench: str
    features: tuple[str, ...]
    default_features: bool


@dataclass(frozen=True, slots=True)
class Arm:
    features: tuple[str, ...]
    env: dict[str, str]


@dataclass(frozen=True, slots=True)
class Cargo:
    targets: dict[str, Target]
    arms: dict[str, Arm]
    profile: str
    triple: str | None
    timeout: float

    @classmethod
    def parse(cls, raw: object) -> Cargo:
        table = _table(raw, "cargo", {"targets", "baseline", "slowdown"}, {"profile", "target", "timeout"})
        targets = {}
        for alias, value in _object(table["targets"], "Cargo targets").items():
            row = _table(value, "Cargo target", {"package", "bench"}, {"features", "default-features"})
            default = row.get("default-features", True)
            if not isinstance(default, bool):
                raise ValueError("default-features must be a boolean")
            targets[_name(alias, "target alias")] = Target(_name(row["package"], "package"), _name(row["bench"], "bench"), _features(row), default)
        arms = {}
        for name in ("baseline", "slowdown"):
            settings = _table(table[name], f"Cargo {name}", set(), {"features", "env"})
            arms[name] = Arm(_features(settings), environment(settings.get("env", {})))
        return cls(
            targets,
            arms,
            _name(table.get("profile", "bench"), "profile"),
            _name(table["target"], "target") if "target" in table else None,
            _deadline(table.get("timeout", 600)),
        )

    def build(self, root: Path, directory: Path, env: dict[str, str], targets: set[str]) -> dict[str, dict[str, str]]:
        """Build each arm in fresh isolated compiler storage and return root-relative paths."""
        env = env | {"RUSTC": str(resolve_executable("rustc", cwd=root, env=env))}
        metadata = json.loads(capture(root, ("cargo", "metadata", "--locked", "--no-deps", "--format-version=1"), env, self.timeout))
        packages = {p["name"]: p["id"] for p in metadata["packages"] if p["id"] in metadata["workspace_members"]}
        reserved = {key.upper() for key in env} | {"CARGO_HOME", "RUSTUP_HOME", "CARGO_BUILD_BUILD_DIR", "CARGO_TARGET_DIR", "RUSTUP_TOOLCHAIN"}
        artifacts = {}
        for name, arm in self.arms.items():
            storage = directory / name
            if reserved.intersection(key.upper() for key in arm.env):
                raise ValueError("Cargo arm variables must preserve the selected toolchain, environment and isolated storage")
            build_env = dict(ChainMap({"CARGO_BUILD_BUILD_DIR": str(storage)}, arm.env, env))
            selected = {}
            for alias in sorted(targets):
                target = self.targets[alias]
                if target.package not in packages:
                    raise ValueError(f"unknown Cargo workspace package {target.package}")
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
                    Path(msg["executable"])
                    for line in output.split(b"\n")
                    if line
                    if (msg := json.loads(line)).get("reason") == "compiler-artifact"
                    and msg.get("package_id") == packages[target.package]
                    and msg["target"]["name"] == target.bench
                    and msg["target"]["kind"] == ["bench"]
                    and msg.get("executable")
                ]
                executable = paths[0].resolve(strict=True) if len(paths) == 1 and paths[0].is_absolute() else None
                if executable is None or not executable.is_relative_to(storage) or not executable.is_file():
                    raise ValueError(f"Cargo must report one executable in its isolated {name} build for {target.package}/{target.bench}")
                selected[alias] = executable.relative_to(root).as_posix()
            artifacts[name] = selected
        return artifacts
