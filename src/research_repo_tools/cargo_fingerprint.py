"""Versioned benchmark evidence for Cargo compiler inputs in a measurement checkout."""

import os
import tomllib
from collections.abc import Iterator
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
_BUILD = _FLAGS | _COMPILERS | {"incremental", "target"}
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


def _executable(name: str, base: Path, root: Path) -> str | None:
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
        return executable_digest(resolve_executable(command, cwd=root))
    except ExecutableNotFoundError:
        return None


def _flag_linkers(flags: list[str], root: Path) -> dict[str, str | None]:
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
    return {name: _executable(name, root, root) for name in linkers}


def _override(flag: str) -> str | None:
    return next((key for key in ("CARGO_ENCODED_" + flag, flag) if key in os.environ), None)


def _target_specs(targets: object, base: Path, root: Path, search: str | None) -> dict[str, str | None]:
    specs = {}
    for name in [targets] if isinstance(targets, str) else _strings(targets):
        path = base / name
        if path.suffix == ".json":
            specs[name] = sha256(path.read_bytes()) if path.is_file() else None
        elif name and Path(name).name == name and search is not None:
            for directory in search.split(os.pathsep):
                candidate = root / directory / f"{name}.json"
                if candidate.is_file():
                    specs[name] = sha256(candidate.read_bytes())
                    break
    return specs


def _tools(settings: dict[str, object], base: Path, root: Path, search: str | None) -> dict[str, object]:
    tools: dict[str, object] = {}
    for key, value in settings.items():
        if key in _COMPILERS or key == "linker":
            if not isinstance(value, str):
                raise ValueError(f"Cargo {key} must be an executable name or path")
            tools[key] = _executable(value, base, root)
        elif key == "runner":
            words = _words(value)
            tools[key] = _executable(words[0], base, root) if words else None
        elif key == "target":
            tools[key] = _target_specs(value, base, root, search)
    return tools


type _ConfigLayer = tuple[Path, dict[str, object]]


def _layers(path: Path, parents: tuple[Path, ...] = ()) -> Iterator[_ConfigLayer]:
    """Yield includes in declaration order, then the including file at higher precedence.

    Include paths start at the file's directory. Cargo resolves configured tools
    relative to that directory's parent.
    """
    identity = path.resolve(strict=True)
    if identity in parents:
        raise ValueError("Cargo build configuration contains an include cycle")
    doc = table(tomllib.loads(path.read_bytes().decode("utf-8")), "Cargo configuration")
    includes = doc.get("include", [])
    if not isinstance(includes, list):
        raise ValueError("Cargo include must be an array")
    for entry in includes:
        if isinstance(entry, str):
            included = path.parent / entry
        elif isinstance(entry, dict) and isinstance(entry.get("path"), str) and type(entry.get("optional", False)) is bool:
            included = path.parent / entry["path"]
            if entry.get("optional", False) and not included.exists():
                continue
        else:
            raise ValueError("Cargo include entries require a path and optional boolean")
        yield from _layers(included, (*parents, identity))

    yield path.parent.parent.resolve(), doc


def _target_search(layers: list[_ConfigLayer]) -> str | None:
    process_value = os.environ.get("RUST_TARGET_PATH")
    settings: dict[str, object] = {}
    value_base = None
    for base, doc in layers:
        env = table(doc.get("env", {}), "env")
        if "RUST_TARGET_PATH" in env:
            entry = env["RUST_TARGET_PATH"]
            fields = {"value": entry} if isinstance(entry, str) else table(entry, "env.RUST_TARGET_PATH")
            settings.update(fields)
            if "value" in fields:
                value_base = base
    if any(type(settings[key]) is not bool for key in ("relative", "force") if key in settings):
        raise ValueError("env.RUST_TARGET_PATH relative and force must be booleans")
    if not settings or (process_value is not None and not settings.get("force", False)):
        return process_value
    value = settings.get("value")
    if not isinstance(value, str) or value_base is None:
        raise ValueError("env.RUST_TARGET_PATH requires a string value")
    return str(value_base / value) if settings.get("relative", False) else value


def _record(base: Path, doc: dict[str, object], root: Path, search: str | None, flags: dict[tuple[str, str], list[str]]) -> dict[str, object] | None:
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
            targets[target] = {"settings": settings, "tools": _tools(settings, base, root, search), "link_overrides": links}
    environment = {key: value for key, value in table(doc.get("env", {}), "env").items() if not _registry_token(key)}
    profile = doc.get("profile", {})
    if build or targets or environment or profile:
        return {
            "base": (base.relative_to(root) if base.is_relative_to(root) else base).as_posix() if build or targets or environment else None,
            "build": build,
            "tools": _tools(build, base, root, search),
            "target": targets,
            "env": environment,
            "profile": profile,
        }
    return None


def _registry_token(key: str) -> bool:
    return key == "CARGO_REGISTRY_TOKEN" or (key.startswith("CARGO_REGISTRIES_") and key.endswith("_TOKEN"))


def _config_layers(root: Path) -> Iterator[_ConfigLayer]:
    home = root / (os.environ.get("CARGO_HOME", "") or (Path.home() / ".cargo"))
    # Discover nearest first so a Cargo home also found in the hierarchy
    # keeps its local precedence. Serialize from lowest to highest priority.
    directories = (*(parent / ".cargo" for parent in (root, *root.parents)), home)
    for directory in reversed(dict.fromkeys(path.resolve() for path in directories)):
        legacy = directory / "config"
        path = legacy if legacy.exists() else directory / "config.toml"
        if path.exists():
            yield from _layers(path)


def _environment(root: Path, search: str | None, flag_prefixes: dict[str, list[str]], *, incremental_configured: bool) -> dict[str, object]:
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
            tools[key] = _executable(value, root, root)
        elif target and key.endswith("_RUNNER"):
            words = _words(value)
            tools[key] = _executable(words[0], root, root) if words else None
        elif key == "CARGO_BUILD_TARGET":
            tools[key] = _target_specs(value, root, root, search)
        elif (flag := key.rsplit("_", 1)[-1]).lower() in _FLAGS and _override(flag) in (None, key):
            tools[key] = _flag_linkers([*flag_prefixes.get(key, []), *_words(value, encoded=key.startswith("CARGO_ENCODED_"))], root)
    return {"settings": settings, "tools": tools}


def cargo_fingerprint(root: Path) -> dict[str, str]:
    """Hash the workspace manifest profiles/features, ordered Cargo layers and relevant overrides."""
    root = root.resolve(strict=True)
    manifest = tomllib.loads((root / "Cargo.toml").read_bytes().decode("utf-8"))
    layers = list(_config_layers(root))
    search = _target_search(layers)
    flags: dict[tuple[str, str], list[str]] = {}
    records = [record for base, doc in layers if (record := _record(base, doc, root, search, flags)) is not None]
    prefixes = {}
    linkers = {}
    for (section, key), words in flags.items():
        if _override(key.upper()) is None:
            variable = "CARGO_" + f"{section}.{key}".upper().replace(".", "_").replace("-", "_")
            prefixes[variable] = words
            linkers[f"{section}.{key}"] = _flag_linkers(words, root)
    incremental_configured = any("incremental" in table(record["build"], "build") for record in records)
    if linkers:
        records.append({"flag_linkers": linkers})
    return {
        "schema": "research-repo-tools/cargo-build-fingerprint/v1",
        "manifest_sha256": sha256(deterministic_json({key: manifest.get(key, {}) for key in ("features", "profile")})),
        "configuration_sha256": sha256(deterministic_json(records)),
        "environment_sha256": sha256(deterministic_json(_environment(root, search, prefixes, incremental_configured=incremental_configured))),
    }
