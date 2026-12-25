"""Cargo compiler identity as observed through the installed measurement probe."""

import json
import os
import shutil
import sys
import tomllib
from pathlib import Path

import pytest

from research_repo_tools import cargo_fingerprint as cargo_config
from research_repo_tools.cargo_fingerprint import cargo_fingerprint
from research_repo_tools.host_metadata import capture_host


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("CARGO_", "RUST")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "cargo-home"))
    root = tmp_path / "parent" / "checkout"
    (root / ".cargo").mkdir(parents=True)
    (root / "Cargo.toml").write_bytes(b'[profile.bench]\nlto="thin"\n')
    return root


def test_cargo_configuration_precedence_and_export_relocation(checkout, tmp_path, monkeypatch):
    root = checkout
    home = tmp_path / "cargo-home"
    home.mkdir()
    config = root.parent / ".cargo"
    config.mkdir()
    baseline = cargo_fingerprint(root)
    (home / "config.toml").write_bytes(b"[profile.bench]\nopt-level=2\n")
    home_only = cargo_fingerprint(root)
    assert home_only["configuration_sha256"] != baseline["configuration_sha256"]

    first = config / "first.toml"
    first.write_bytes(b"[profile.bench]\ncodegen-units=3\n")
    (config / "second.toml").write_bytes(b"[profile.bench]\ncodegen-units=4\n")
    legacy = config / "config"
    legacy.write_bytes(b'include=["first.toml",{path="absent.toml",optional=true},"second.toml"]\n')
    forward = cargo_fingerprint(root)
    assert forward != home_only
    legacy.write_bytes(b'include=["second.toml","first.toml"]\n')
    backward = cargo_fingerprint(root)
    assert backward != forward
    (config / "config.toml").write_bytes(b'include=["never-loaded.toml"]\n')
    first.write_bytes(first.read_bytes() + b'[registries.private]\ntoken="synthetic-secret"\n')
    monkeypatch.setenv("CARGO_REGISTRIES_PRIVATE_TOKEN", "unrelated")
    assert cargo_fingerprint(root) == backward

    wrapper = root / "bin" / "wrapper"
    wrapper.parent.mkdir()
    wrapper.write_bytes(b"version 1")
    (root / ".cargo/config.toml").write_bytes(b'[build]\nrustc-wrapper="bin/wrapper"\n')
    before = cargo_fingerprint(root)
    assert before != backward
    with monkeypatch.context() as local_home:
        local_home.setenv("CARGO_HOME", str(tmp_path / "empty-home"))
        hierarchy = cargo_fingerprint(root)
        local_home.setenv("CARGO_HOME", str(root / ".cargo"))
        assert cargo_fingerprint(root) == hierarchy
    relocated = shutil.copytree(root, root.parent / "relocated")
    assert cargo_fingerprint(relocated) == before
    (relocated / "bin/wrapper").write_bytes(b"version 2")
    assert cargo_fingerprint(relocated)["configuration_sha256"] != before["configuration_sha256"]
    first.write_bytes(b'include=["second.toml"]\n')
    (config / "second.toml").write_bytes(b'include=["first.toml"]\n')
    with pytest.raises(ValueError, match="include cycle"):
        cargo_fingerprint(root)


def test_linkers_target_specs_and_environment_precedence(checkout, monkeypatch):
    root = checkout
    linker = root / "linker with spaces"
    linker.write_bytes(b"first")
    driver = root / "driver"
    driver.write_bytes(b"driver 1")
    config = root / ".cargo/config.toml"
    config.write_bytes(b'[build]\nrustflags=["-C", "linker=./linker with spaces"]\ntarget=["custom.json"]\n')
    spec = root / "custom.json"
    spec.write_bytes(b'{"os":"first"}')
    configured = cargo_fingerprint(root)
    linker.write_bytes(b"second")
    assert cargo_fingerprint(root)["configuration_sha256"] != configured["configuration_sha256"]

    monkeypatch.setenv("RUSTFLAGS", "-Clink-arg=--ld-path=shadowed")
    monkeypatch.setenv("CARGO_ENCODED_RUSTFLAGS", f"-Clinker={linker}\x1f-C\x1flink-arg=--ld-path={driver}")
    encoded = cargo_fingerprint(root)
    linker.write_bytes(b"third")
    changed = cargo_fingerprint(root)
    assert changed["configuration_sha256"] == encoded["configuration_sha256"]
    assert changed["environment_sha256"] != encoded["environment_sha256"]
    driver.write_bytes(b"driver 2")
    assert cargo_fingerprint(root)["environment_sha256"] != changed["environment_sha256"]
    spec.write_bytes(b'{"os":"second"}')
    assert cargo_fingerprint(root)["configuration_sha256"] != changed["configuration_sha256"]

    search = root / "custom specs"
    search.mkdir()
    named = search / "board.json"
    named.write_bytes(b"first")
    monkeypatch.setenv("RUST_TARGET_PATH", os.pathsep.join(["missing", search.name]))
    monkeypatch.setenv("CARGO_BUILD_TARGET", "board")
    before = cargo_fingerprint(root)
    named.write_bytes(b"second")
    assert cargo_fingerprint(root)["environment_sha256"] != before["environment_sha256"]
    monkeypatch.delenv("CARGO_ENCODED_RUSTFLAGS")
    with pytest.raises(ValueError, match="absolute --ld-path"):
        cargo_fingerprint(root)


@pytest.mark.parametrize(
    ("variable", "flags"),
    [
        ("CARGO_ENCODED_RUSTFLAGS", ("--codegen", "linker={driver}", "--codegen", "link-arg=-fuse-ld={linker}")),
        ("CARGO_ENCODED_RUSTDOCFLAGS", ("--codegen=linker={driver}", "--codegen=link-arg=-fuse-ld={linker}")),
    ],
)
def test_long_codegen_options_bind_driver_and_linker_bytes(checkout, monkeypatch, variable, flags):
    driver = checkout / "compiler driver"
    linker = checkout / "linker backend"
    driver.write_bytes(b"driver v1")
    linker.write_bytes(b"linker v1")
    monkeypatch.setenv(variable, "\x1f".join(flag.format(driver=driver, linker=linker) for flag in flags))
    before = cargo_fingerprint(checkout)["environment_sha256"]
    driver.write_bytes(b"driver v2")
    changed_driver = cargo_fingerprint(checkout)["environment_sha256"]
    assert changed_driver != before
    linker.write_bytes(b"linker v2")
    assert cargo_fingerprint(checkout)["environment_sha256"] != changed_driver


def test_driver_specific_linker_name_requires_an_absolute_path(checkout):
    (checkout / ".cargo/config.toml").write_bytes(b'[build]\nrustflags=["-C", "link-args=-s -fuse-ld=lld"]\n')
    with pytest.raises(ValueError, match="absolute -fuse-ld"):
        cargo_fingerprint(checkout)


def test_configured_runner_tracks_executable_bytes_with_literal_arguments(checkout):
    runner = checkout / "board runner"
    (checkout / ".cargo/config.toml").write_bytes(b'[target.board]\nrunner=["./board runner", "--device", "test board"]\n')
    missing = cargo_fingerprint(checkout)
    runner.write_bytes(b"runner v1")
    installed = cargo_fingerprint(checkout)
    assert installed["configuration_sha256"] != missing["configuration_sha256"]
    runner.write_bytes(b"runner v2")
    updated = cargo_fingerprint(checkout)
    assert updated["configuration_sha256"] != installed["configuration_sha256"]
    assert updated["environment_sha256"] == missing["environment_sha256"]


def test_registry_credentials_in_cargo_env_do_not_change_fingerprint(checkout, monkeypatch):
    path = checkout / ".cargo/config.toml"
    baseline = cargo_fingerprint(checkout)
    path.write_bytes(b'[env]\nCARGO_REGISTRY_TOKEN="first"\nCARGO_REGISTRIES_PRIVATE_TOKEN={value="second",force=true}\n')
    monkeypatch.setenv("CARGO_REGISTRY_TOKEN", "ambient")
    assert cargo_fingerprint(checkout) == baseline


@pytest.mark.parametrize(
    ("declaration", "error"),
    [
        (b'include={path="common.toml"}', "include must be an array"),
        (b'include=[{path="missing.toml",optional="true"}]', "path and optional boolean"),
        (b'include=["base.conf"]', "include path must end in .toml"),
        (b'include=[{path="optional.conf",optional=true}]', "include path must end in .toml"),
        (b"[env]\nTARGET_PATH={relative=true}", "requires a string value"),
        (b'[env]\nTARGET_PATH={value="tools",force="false"}', "relative and force must be booleans"),
        (b'[target.board]\nlinker=["ld"]', "linker must be an executable name or path"),
        (b'[resolver]\nlockfile-path="locks/other.lock"', "resolver.lockfile-path must point to a Cargo.lock"),
        (b'[build]\nrustflags=["-C",1]', "expected an array of Cargo strings"),
    ],
)
def test_invalid_cargo_configuration_cannot_produce_measurement_evidence(checkout, declaration, error):
    (checkout / ".cargo/config.toml").write_bytes(declaration)
    with pytest.raises(ValueError, match=error):
        cargo_fingerprint(checkout)


def test_redirected_lockfile_tracks_effective_selection_and_bytes(checkout, monkeypatch):
    original = cargo_fingerprint(checkout)
    config = checkout / ".cargo/config.toml"
    config.write_bytes(b'[resolver]\nlockfile-path="locks/Cargo.lock"\n')
    missing = cargo_fingerprint(checkout)
    assert missing["configuration_sha256"] != original["configuration_sha256"]

    selected = checkout / "locks/Cargo.lock"
    selected.parent.mkdir()
    selected.write_bytes(b"version = 4\n")
    configured = cargo_fingerprint(checkout)
    assert configured["configuration_sha256"] != missing["configuration_sha256"]
    selected.write_bytes(b"version = 4\n# changed\n")
    assert cargo_fingerprint(checkout)["configuration_sha256"] != configured["configuration_sha256"]

    override = checkout / "override/Cargo.lock"
    override.parent.mkdir()
    override.write_bytes(selected.read_bytes())
    monkeypatch.setenv("CARGO_RESOLVER_LOCKFILE_PATH", "override/Cargo.lock")
    overridden = cargo_fingerprint(checkout)
    assert overridden["environment_sha256"] != configured["environment_sha256"]
    selected.unlink()
    assert cargo_fingerprint(checkout) == overridden
    override.write_bytes(b"version = 4\n")
    assert cargo_fingerprint(checkout)["environment_sha256"] != overridden["environment_sha256"]


def test_redirected_lockfile_directory_is_not_an_absent_lock(checkout):
    (checkout / ".cargo/config.toml").write_bytes(b'[resolver]\nlockfile-path="locks/Cargo.lock"\n')
    selected = checkout / "locks/Cargo.lock"
    cargo_fingerprint(checkout)
    selected.mkdir(parents=True)
    with pytest.raises(ValueError, match="regular file"):
        cargo_fingerprint(checkout)


def test_redirected_lockfile_stat_error_is_not_an_absent_lock(checkout, monkeypatch):
    selected = checkout / "private/Cargo.lock"
    selected.parent.mkdir()
    selected.write_bytes(b"version = 4\n")
    monkeypatch.setenv("CARGO_RESOLVER_LOCKFILE_PATH", "private/Cargo.lock")
    original = Path.stat

    def stat(path, **kwargs):
        if path == selected:
            raise PermissionError("lock metadata unavailable")
        return original(path, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    with pytest.raises(PermissionError, match="lock metadata unavailable"):
        cargo_fingerprint(checkout)


def test_benchmark_fingerprint_tracks_inherited_and_overridden_path_trimming(checkout, monkeypatch):
    manifest = checkout / "Cargo.toml"
    manifest.write_bytes(b'[profile.release]\ntrim-paths="object"\n')
    original = cargo_fingerprint(checkout)
    manifest.write_bytes(b'[profile.release]\ntrim-paths="all"\n')
    inherited = cargo_fingerprint(checkout)
    assert inherited["manifest_sha256"] != original["manifest_sha256"]

    (checkout / ".cargo/config.toml").write_bytes(b'[profile.bench]\ntrim-paths="object"\n')
    configured = cargo_fingerprint(checkout)
    assert configured["configuration_sha256"] != inherited["configuration_sha256"]
    monkeypatch.setenv("CARGO_PROFILE_BENCH_TRIM_PATHS", "all")
    assert cargo_fingerprint(checkout)["environment_sha256"] != configured["environment_sha256"]


@pytest.mark.parametrize("source", ["config", "environment"])
def test_default_build_profile_is_distinct_from_tool_install_profile(checkout, monkeypatch, source):
    def fingerprint(build, install):
        if source == "config":
            (checkout / ".cargo/config.toml").write_bytes(f'build.profile="{build}"\ninstall.profile="{install}"\n'.encode())
        else:
            monkeypatch.setenv("CARGO_BUILD_PROFILE", build)
            monkeypatch.setenv("CARGO_INSTALL_PROFILE", install)
        return cargo_fingerprint(checkout)

    original = fingerprint("dev", "release")
    assert fingerprint("dev", "dev") == original
    field = "configuration_sha256" if source == "config" else "environment_sha256"
    assert fingerprint("release", "release")[field] != original[field]


@pytest.mark.parametrize("override", [None, "CARGO_INCREMENTAL", "CARGO_BUILD_INCREMENTAL", "build.incremental"])
def test_ci_incremental_default_yields_to_explicit_build_overrides(checkout, monkeypatch, override):
    # This case needs a genuinely unset build.incremental, even with --basetemp inside a Cargo workspace.
    config = checkout / ".cargo/config.toml"
    config.touch()
    monkeypatch.setattr(cargo_config, "_config_layers", lambda root: cargo_config._layers(config))
    (checkout / "Cargo.toml").write_bytes(b"[profile.bench]\nincremental=true\n")
    if override == "build.incremental":
        config.write_bytes(b"[build]\nincremental=true\n")
    elif override is not None:
        monkeypatch.setenv(override, "1" if override == "CARGO_INCREMENTAL" else "true")
    monkeypatch.delenv("CI", raising=False)
    local = cargo_fingerprint(checkout)
    monkeypatch.setenv("CI", "")
    ci = cargo_fingerprint(checkout)
    assert (ci["environment_sha256"] != local["environment_sha256"]) == (override is None)
    monkeypatch.setenv("CI", "1")
    assert cargo_fingerprint(checkout) == ci


@pytest.mark.parametrize("section,key", [("build", "rustflags"), ("target.board", "rustdocflags")])
def test_linker_flag_split_between_layers(checkout, monkeypatch, section, key):
    ancestor = checkout.parent / ".cargo"
    ancestor.mkdir()
    (ancestor / "config.toml").write_bytes(f'[{section}]\n{key}=["-C"]\n'.encode())
    linker = checkout / "ld"
    linker.write_bytes(b"one")
    config = checkout / ".cargo/config.toml"
    config.write_bytes(f'[{section}]\n{key}=["linker=./ld"]\n'.encode())
    before = cargo_fingerprint(checkout)
    linker.write_bytes(b"two")
    assert cargo_fingerprint(checkout)["configuration_sha256"] != before["configuration_sha256"]
    config.unlink()
    variable = "CARGO_" + f"{section}.{key}".upper().replace(".", "_")
    monkeypatch.setenv(variable, "linker=./ld")
    before = cargo_fingerprint(checkout)
    linker.write_bytes(b"three")
    assert cargo_fingerprint(checkout)["environment_sha256"] != before["environment_sha256"]


def test_string_rustflags_fingerprint_only_the_higher_priority_linker(checkout):
    ancestor = checkout.parent / ".cargo"
    ancestor.mkdir()
    (ancestor / "config.toml").write_bytes(b'[build]\nrustflags="-C linker=./outer-ld"\n')
    (checkout / ".cargo/config.toml").write_bytes(b'[build]\nrustflags="-C linker=./inner-ld"\n')
    outer = checkout / "outer-ld"
    inner = checkout / "inner-ld"
    outer.write_bytes(b"first")
    inner.write_bytes(b"first")
    original = cargo_fingerprint(checkout)
    outer.write_bytes(b"second")
    assert cargo_fingerprint(checkout) == original
    inner.write_bytes(b"second")
    assert cargo_fingerprint(checkout)["configuration_sha256"] != original["configuration_sha256"]


@pytest.mark.parametrize("force", [True, False])
def test_configured_target_search_respects_location_and_process_override(checkout, monkeypatch, force):
    ancestor = checkout.parent / ".cargo"
    ancestor.mkdir()
    (ancestor / "config.toml").write_bytes(f'[env]\nRUST_TARGET_PATH={{value="specs", relative=true, force={str(force).lower()}}}\n'.encode())
    (checkout / ".cargo/config.toml").write_bytes(b'[build]\ntarget="board"\n')
    configured = checkout.parent / "specs/board.json"
    process = checkout / "specs/board.json"
    for spec in (configured, process):
        spec.parent.mkdir()
        spec.write_bytes(b"original")
    before = cargo_fingerprint(checkout)
    configured.write_bytes(b"updated configured spec")
    assert cargo_fingerprint(checkout)["configuration_sha256"] != before["configuration_sha256"]
    monkeypatch.setenv("RUST_TARGET_PATH", str(process.parent))
    before = cargo_fingerprint(checkout)
    process.write_bytes(b"updated process spec")
    assert (cargo_fingerprint(checkout)["configuration_sha256"] != before["configuration_sha256"]) == (not force)


@pytest.mark.parametrize("force", [False, True])
def test_declared_environment_override_is_hashed_without_disclosing_it(checkout, monkeypatch, force):
    config = checkout / ".cargo/config.toml"
    config.write_bytes(f'[env]\nRRT_BUILD_FLAVOR={{value="fallback",force={str(force).lower()}}}\n'.encode())
    monkeypatch.delenv("RRT_BUILD_FLAVOR", raising=False)
    baseline = cargo_fingerprint(checkout)
    monkeypatch.setenv("RRT_UNDECLARED_SETTING", "unrelated")
    monkeypatch.setenv("RRT_BUILD_FLAVOR", "fallback")
    assert cargo_fingerprint(checkout) == baseline
    monkeypatch.setenv("RRT_BUILD_FLAVOR", "private-build-flavor")
    changed = cargo_fingerprint(checkout)
    assert (changed["environment_sha256"] != baseline["environment_sha256"]) == (not force)
    assert "private-build-flavor" not in json.dumps(changed)


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("source", ["config", "environment"])
def test_wrapper_digest_follows_cargos_effective_path(checkout, monkeypatch, force, source):
    name = "rrt-wrapper.exe" if os.name == "nt" else "rrt-wrapper"
    configured = checkout / "tools" / name
    inherited = checkout / "inherited" / name
    for tool in (configured, inherited):
        tool.parent.mkdir()
        tool.write_bytes(b"original")
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(inherited.parent))
    key = "Path" if os.name == "nt" else "PATH"
    declaration = f'[env]\n{key}={{value="tools",relative=true,force={str(force).lower()}}}\n'
    if source == "config":
        declaration += f'[build]\nrustc-wrapper="{name}"\n'
        field = "configuration_sha256"
    else:
        monkeypatch.setenv("RUSTC_WRAPPER", name)
        field = "environment_sha256"
    (checkout / ".cargo/config.toml").write_bytes(declaration.encode())
    before = cargo_fingerprint(checkout)
    selected, other = (configured, inherited) if force else (inherited, configured)
    other.write_bytes(b"unused")
    assert cargo_fingerprint(checkout) == before
    selected.write_bytes(b"updated")
    assert cargo_fingerprint(checkout)[field] != before[field]


def test_measurement_probe_binds_runner_bytes_and_private_arguments(checkout, monkeypatch):
    root = checkout
    declaration = tomllib.loads('[suites.measurement.probes]\nbuild-policy=["research-repo-tools","performance","cargo-fingerprint"]')
    probes = tuple((key, tuple(argv)) for key, argv in declaration["suites"]["measurement"]["probes"].items())
    monkeypatch.setenv("PATH", os.pathsep.join((str(Path(sys.executable).parent), os.environ.get("PATH", ""))))
    variable = "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUNNER"
    monkeypatch.setenv(variable, "./runner --token=private-one")
    runner = root / "runner"
    runner.write_bytes(b"first")
    monkeypatch.setenv("PYTHONIOENCODING", "utf-16")
    record = dict(capture_host(root, probes=probes).tools)["build-policy"]
    assert record is not None
    observed = json.loads(record)
    assert observed == cargo_fingerprint(root)
    assert observed.pop("schema") == "research-repo-tools/cargo-build-fingerprint/v1"
    assert set(observed) == {"manifest_sha256", "configuration_sha256", "environment_sha256"}
    assert all(len(bytes.fromhex(value)) == 32 for value in observed.values())
    assert "private-one" not in record
    runner.write_bytes(b"second")
    changed = cargo_fingerprint(root)
    assert changed["environment_sha256"] != observed["environment_sha256"]
    monkeypatch.setenv(variable, "./runner --token=private-two")
    assert cargo_fingerprint(root)["environment_sha256"] != changed["environment_sha256"]
    (root / "Cargo.toml").write_bytes(b'[profile.bench]\nlto="fat"\n')
    assert cargo_fingerprint(root)["manifest_sha256"] != changed["manifest_sha256"]
