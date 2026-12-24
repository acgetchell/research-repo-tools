"""Versioned benchmark evidence for Cargo compiler inputs in a measurement checkout."""

import os
import stat
import tomllib
from collections import ChainMap
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from research_repo_tools._parsed_values import table
from research_repo_tools.evidence import deterministic_json, sha256
from research_repo_tools.prepared_measurement import executable_digest
from research_repo_tools.process import ExecutableNotFoundError, resolve_executable

_COMPILERS = {"rustc", "rustdoc", "rustc-wrapper", "rustc-workspace-wrapper"}
_COMPILER_ENV = {name.upper().replace("-", "_") for name in _COMPILERS}
_FLAGS = {"rustflags", "rustdocflags"}
_TARGET = _FLAGS | {"runner", "linker"}
_BUILD = _FLAGS | _COMPILERS | {"incremental", "profile", "target"}
_BUILD_ENV = {"CARGO_BUILD_" + name.upper().replace("-", "_") for name in _BUILD}
_ENV = (
    _BUILD_ENV
    | _COMPILER_ENV
    | {"RUSTFLAGS", "RUSTDOCFLAGS", "CARGO_ENCODED_RUSTFLAGS", "CARGO_ENCODED_RUSTDOCFLAGS", "RUSTUP_TOOLCHAIN", "RUST_TARGET_PATH", "CARGO_INCREMENTAL"}
)


def _strings(value: object) -> list[str]:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return cast(list[str], value)
    raise ValueError("expected an array of Cargo strings")


def _words(value: object, *, encoded: bool = False) -> list[str]:
    if isinstance(value, str):
        return value.split("\x1f") if encoded else value.split()
    return _strings(value)


@dataclass(frozen=True)
class _CargoPaths:
    root: Path
    target_search: str | None
    environment: Mapping[str, str]


def _executable(name: str, base: Path, paths: _CargoPaths) -> str | None:
    if not name:
        return None
    if os.path.dirname(name):
        path = base / name
        if path.is_file():
            return executable_digest(path)
        # Windows may supply an executable extension during lookup.
        if os.name != "nt":
            return None
        command = path
    else:
        command = name
    try:
        return executable_digest(resolve_executable(command, cwd=paths.root, env=paths.environment))
    except ExecutableNotFoundError:
        return None


def _flag_linkers(flags: list[str], paths: _CargoPaths) -> dict[str, str | None]:
    linkers = set()
    words = iter(flags)
    for word in words:
        if word in {"-C", "--codegen"}:
            option = next(words, "")
        elif word.startswith("-C"):
            option = word[2:]
        elif word.startswith("--codegen="):
            option = word.removeprefix("--codegen=")
        else:
            continue
        key, _, value = option.partition("=")
        if key == "linker":
            linkers.add(value)
        elif key in {"link-arg", "link-args"}:
            for argument in value.split() if key == "link-args" else [value]:
                driver_option, _, path = argument.partition("=")
                if driver_option in {"--ld-path", "-fuse-ld"}:
                    if not Path(path).is_absolute():
                        raise ValueError(f"Cargo linker provenance requires an absolute {driver_option} path. Supply the linker's full path to the driver.")
                    linkers.add(path)
    return {name: _executable(name, paths.root, paths) for name in linkers}


def _override(flag: str) -> str | None:
    return next((key for key in ("CARGO_ENCODED_" + flag, flag) if key in os.environ), None)


def _target_specs(targets: object, base: Path, paths: _CargoPaths) -> dict[str, str | None]:
    specs = {}
    for name in [targets] if isinstance(targets, str) else _strings(targets):
        path = base / name
        if path.suffix == ".json":
            specs[name] = sha256(path.read_bytes()) if path.is_file() else None
        elif name and Path(name).name == name and paths.target_search is not None:
            for directory in paths.target_search.split(os.pathsep):
                candidate = paths.root / directory / f"{name}.json"
                if candidate.is_file():
                    specs[name] = sha256(candidate.read_bytes())
                    break
    return specs


def _tools(settings: dict[str, object], base: Path, paths: _CargoPaths) -> dict[str, object]:
    tools: dict[str, object] = {}
    for key, value in settings.items():
        if key in _COMPILERS or key == "linker":
            if not isinstance(value, str):
                raise ValueError(f"Cargo {key} must be an executable name or path")
            tools[key] = _executable(value, base, paths)
        elif key == "runner":
            words = _words(value)
            tools[key] = _executable(words[0], base, paths) if words else None
        elif key == "target":
            tools[key] = _target_specs(value, base, paths)
    return tools


type _ConfigLayer = tuple[Path, dict[str, object]]
type _ConfigFile = tuple[Path, bytes, dict[str, object]]


def _config_includes(path: Path, doc: dict[str, object]) -> Iterator[tuple[Path, bool]]:
    """Resolve Cargo include entries relative to their declaring file."""
    includes = doc.get("include", [])
    if not isinstance(includes, list):
        raise ValueError("Cargo include must be an array")
    for entry in includes:
        if isinstance(entry, str):
            included = path.parent / entry
        elif isinstance(entry, dict) and isinstance(name := entry.get("path"), str) and type(entry.get("optional", False)) is bool:
            included = path.parent / name
        else:
            raise ValueError("Cargo include entries require a path and optional boolean")
        if not included.name.endswith(".toml"):
            raise ValueError("Cargo include path must end in .toml")
        yield included, isinstance(entry, dict) and entry.get("optional") is True


def _layers(path: Path, parents: tuple[Path, ...] = ()) -> Iterator[_ConfigFile]:
    """Yield includes in declaration order, then the including file at higher precedence.

    Include paths start at the file's directory. Cargo resolves configured tools
    relative to that directory's parent.
    """
    identity = path.resolve(strict=True)
    if identity in parents:
        raise ValueError("Cargo build configuration contains an include cycle")
    payload = path.read_bytes()
    doc = table(tomllib.loads(payload.decode("utf-8")), "Cargo configuration")
    for included, optional in _config_includes(path, doc):
        if optional and not included.exists():
            continue
        yield from _layers(included, (*parents, identity))

    yield path, payload, doc


def _configured_environment(layers: list[_ConfigLayer]) -> tuple[Mapping[str, str], dict[str, str]]:
    """Resolve forced Cargo values, inherited variables and config defaults in that order.

    Return the effective environment and the inherited values that differ from
    a declared default. Only the latter need separate fingerprint evidence.
    """
    declarations: dict[str, dict[str, object]] = {}
    bases: dict[str, Path] = {}
    for base, doc in layers:
        for key, entry in table(doc.get("env", {}), "env").items():
            name = key.upper() if os.name == "nt" else key
            if _registry_token(name):
                continue
            fields = {"value": entry} if isinstance(entry, str) else table(entry, f"env.{name}")
            declarations.setdefault(name, {}).update(fields)
            if "value" in fields:
                bases[name] = base

    inherited = dict(os.environ)
    forced = {}
    defaults = {}
    overrides = {}
    for name, fields in declarations.items():
        if any(type(fields[key]) is not bool for key in ("relative", "force") if key in fields):
            raise ValueError(f"env.{name} relative and force must be booleans")
        value = fields.get("value")
        if not isinstance(value, str):
            raise ValueError(f"env.{name} requires a string value")
        configured = str(bases[name] / value) if fields.get("relative", False) else value
        if fields.get("force", False):
            forced[name] = configured
        else:
            defaults[name] = configured
            if name in inherited and inherited[name] != configured:
                overrides[name] = inherited[name]
    return ChainMap(forced, inherited, defaults), overrides


def _record(base: Path, doc: dict[str, object], paths: _CargoPaths, flags: dict[tuple[str, str], list[str]]) -> dict[str, object] | None:
    build = {key: value for key, value in table(doc.get("build", {}), "build").items() if key in _BUILD}

    def collect_flags(section: str, settings: dict[str, object]) -> None:
        for key in _FLAGS.intersection(settings):
            value = settings[key]
            if isinstance(value, str):
                flags[section, key] = _words(value)
            else:
                flags.setdefault((section, key), []).extend(_strings(value))

    collect_flags("build", build)
    targets = {}
    for target, entry in table(doc.get("target", {}), "target").items():
        values = table(entry, "target settings")
        settings = {key: value for key, value in values.items() if key in _TARGET}
        links = {key: value for key, value in values.items() if isinstance(value, dict) and key not in _TARGET}
        if settings or links:
            collect_flags(f"target.{target}", settings)
            targets[target] = {"settings": settings, "tools": _tools(settings, base, paths), "link_overrides": links}
    environment = {key: value for key, value in table(doc.get("env", {}), "env").items() if not _registry_token(key)}
    profile = doc.get("profile", {})
    if build or targets or environment or profile:
        return {
            "base": (base.relative_to(paths.root) if base.is_relative_to(paths.root) else base).as_posix() if build or targets or environment else None,
            "build": build,
            "tools": _tools(build, base, paths),
            "target": targets,
            "env": environment,
            "profile": profile,
        }
    return None


def _registry_token(key: str) -> bool:
    if os.name == "nt":
        key = key.upper()
    return key == "CARGO_REGISTRY_TOKEN" or (key.startswith("CARGO_REGISTRIES_") and key.endswith("_TOKEN"))


def _cargo_home(root: Path, env: Mapping[str, str]) -> Path:
    """Anchor relative Cargo homes to the invocation directory before changing cwd."""
    return root.absolute() / (env.get("CARGO_HOME") or Path.home() / ".cargo")


def _config_directories(root: Path, env: Mapping[str, str]) -> tuple[Path, ...]:
    # Keep the invocation paths so snapshots also observe a retargeted directory link.
    return (*(parent / ".cargo" for parent in (root, *root.parents)), _cargo_home(root, env))


def _config_layers(root: Path, env: Mapping[str, str] | None = None) -> Iterator[_ConfigFile]:
    """Yield each selected file and its exact bytes in Cargo precedence order."""
    # Discover nearest first so a Cargo home also found in the hierarchy
    # keeps its local precedence. Serialize from lowest to highest priority.
    directories = _config_directories(root, os.environ if env is None else env)
    for directory in reversed(dict.fromkeys(path.resolve() for path in directories)):
        legacy = directory / "config"
        path = legacy if legacy.exists() else directory / "config.toml"
        if path.exists():
            yield from _layers(path)


def _require_workspace_lock(config: dict[str, object]) -> None:
    if "lockfile-path" in table(config.get("resolver", {}), "resolver"):
        raise ValueError("this operation requires the workspace Cargo.lock without resolver.lockfile-path")


def _require_workspace_lock_env(env: Mapping[str, str]) -> None:
    if any(key.upper() == "CARGO_RESOLVER_LOCKFILE_PATH" for key in env):
        raise ValueError("unset CARGO_RESOLVER_LOCKFILE_PATH to use the workspace Cargo.lock without resolver.lockfile-path")


def _workspace_lock_layers(root: Path, env: Mapping[str, str]) -> tuple[_ConfigFile, ...]:
    """Check the configuration visible in Cargo's actual working directory."""
    _require_workspace_lock_env(env)
    layers = tuple(_config_layers(root, env))
    for _, _, config in layers:
        _require_workspace_lock(config)
    return layers


def _environment(paths: _CargoPaths, flag_prefixes: dict[str, list[str]], *, incremental_configured: bool) -> dict[str, object]:
    settings: dict[str, object] = {}
    tools = {}
    if "CI" in os.environ and not incremental_configured and "CARGO_INCREMENTAL" not in os.environ and "CARGO_BUILD_INCREMENTAL" not in os.environ:
        settings["CI"] = True
    for key, value in os.environ.items():
        target = key.startswith("CARGO_TARGET_") and key.endswith(("_RUSTFLAGS", "_RUSTDOCFLAGS", "_LINKER", "_RUNNER"))
        if key not in _ENV and not target and not key.startswith("CARGO_PROFILE_"):
            continue
        settings[key] = value
        if key.removeprefix("CARGO_BUILD_") in _COMPILER_ENV or (target and key.endswith("_LINKER")):
            tools[key] = _executable(value, paths.root, paths)
        elif target and key.endswith("_RUNNER"):
            words = _words(value)
            tools[key] = _executable(words[0], paths.root, paths) if words else None
        elif key == "CARGO_BUILD_TARGET":
            tools[key] = _target_specs(value, paths.root, paths)
        elif (flag := key.rsplit("_", 1)[-1]).lower() in _FLAGS and _override(flag) in (None, key):
            tools[key] = _flag_linkers([*flag_prefixes.get(key, []), *_words(value, encoded=key.startswith("CARGO_ENCODED_"))], paths)
    return {"settings": settings, "tools": tools}


def _lockfile_input(root: Path, base: Path, value: object) -> dict[str, str | None]:
    """Bind a redirected lockfile without exposing its path or contents in the probe output."""
    if not isinstance(value, str) or Path(value).name != "Cargo.lock":
        raise ValueError("Cargo resolver.lockfile-path must point to a Cargo.lock file")
    path = base / value
    try:
        info = path.stat()
    except FileNotFoundError:
        digest = None
    else:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Cargo resolver.lockfile-path must select a regular file")
        digest = sha256(path.read_bytes())
    return {"path": (path.relative_to(root) if path.is_relative_to(root) else path).as_posix(), "sha256": digest}


def cargo_fingerprint(root: Path) -> dict[str, str]:
    """Hash manifest profiles/features, ordered Cargo layers and relevant overrides.

    Ambient inputs cover Cargo compiler settings and overrides of declared
    [env] names. Unrelated process variables and registry tokens are excluded.
    """
    root = root.resolve(strict=True)
    manifest = tomllib.loads((root / "Cargo.toml").read_bytes().decode("utf-8"))
    layers = [(path.parent.parent.resolve(), doc) for path, _, doc in _config_layers(root)]
    environment, overrides = _configured_environment(layers)
    paths = _CargoPaths(root, environment.get("RUST_TARGET_PATH"), environment)
    flags: dict[tuple[str, str], list[str]] = {}
    records = [record for base, doc in layers if (record := _record(base, doc, paths, flags)) is not None]
    prefixes = {}
    linkers = {}
    for (section, key), words in flags.items():
        if _override(key.upper()) is None:
            variable = "CARGO_" + f"{section}.{key}".upper().replace(".", "_").replace("-", "_")
            prefixes[variable] = words
            linkers[f"{section}.{key}"] = _flag_linkers(words, paths)
    incremental_configured = any("incremental" in table(record["build"], "build") for record in records)
    if linkers:
        records.append({"flag_linkers": linkers})
    ambient = _environment(paths, prefixes, incremental_configured=incremental_configured)
    if overrides:
        ambient["declared_overrides"] = overrides
    # The workspace lock is a declared source input. A resolver override can
    # select a different lock outside that inventory, even with --locked.
    if (lockfile := os.environ.get("CARGO_RESOLVER_LOCKFILE_PATH")) is not None:
        ambient["lockfile"] = _lockfile_input(root, root, lockfile)
    else:
        for base, config in reversed(layers):
            resolver = table(config.get("resolver", {}), "resolver")
            if "lockfile-path" in resolver:
                records.append({"lockfile": _lockfile_input(root, base, resolver["lockfile-path"])})
                break
    return {
        "schema": "research-repo-tools/cargo-build-fingerprint/v1",
        "manifest_sha256": sha256(deterministic_json({key: manifest.get(key, {}) for key in ("features", "profile")})),
        "configuration_sha256": sha256(deterministic_json(records)),
        "environment_sha256": sha256(deterministic_json(ambient)),
    }
