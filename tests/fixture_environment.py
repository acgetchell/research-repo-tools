"""Test-only subprocess isolation shared by source and standalone consumers."""

import os
import shlex
import shutil
import tomllib
from collections.abc import Mapping
from pathlib import Path


def copy_consumer_support(destination: Path) -> None:
    """Give isolated consumers the shared test package and its fixture imports."""
    source = Path(__file__).resolve().parent
    destination.mkdir(parents=True)
    for name in ("__init__.py", "conftest.py", "doubles.py", "fixture_environment.py"):
        shutil.copyfile(source / name, destination / name)
    shutil.copytree(source / "fixtures", destination / "fixtures", ignore=shutil.ignore_patterns("__pycache__"))


def pytest_environment() -> dict[str, str]:
    """Keep a nested test run independent of the caller's pytest selection and plugins."""
    return {name: value for name, value in os.environ.items() if not name.upper().startswith("PYTEST_")}


def _windows_workflow_bash() -> str | None:
    """Find Bash in a Git for Windows installation exposed through cmd, bin or usr/bin."""
    for entry in os.get_exec_path():
        directory = Path(entry)
        name = directory.name.casefold()
        if not directory.is_absolute() or name not in {"cmd", "bin"}:
            continue
        root = directory.parent
        if name == "bin" and root.name.casefold() == "usr":
            root = root.parent
        if (root / "cmd" / "git.exe").is_file():
            locations = (root / "bin", root / "usr/bin") if name == "cmd" else (directory,)
            for location in locations:
                bash = location / "bash.exe"
                if bash.is_file():
                    return str(bash)
    return None


def workflow_bash() -> str:
    """Find the Bash and jq used to execute release workflow steps in tests."""
    bash = _windows_workflow_bash() if os.name == "nt" else shutil.which("bash")
    assert bash is not None and Path(bash).is_file(), "Install Bash (Git for Windows on Windows); see CONTRIBUTING.md."
    assert shutil.which("jq") is not None, "Install jq and add it to PATH; see CONTRIBUTING.md."
    return bash


def justfile_with_uv_launcher(source: str, python: str, launcher: str) -> str:
    """Observe uv arguments at the shell and native release-command boundaries."""
    probe = [python, "-I", "-X", "utf8", launcher]
    command = shlex.join([*probe, "run"])
    native = 'command = ["uv", *arguments]'
    assert source.count(native) == 1, "expected the template's native release command"
    source = source.replace(native, f"command = {probe!r} + arguments")
    return "".join(line.replace("uv run", command) if line.startswith("    ") else line for line in source.splitlines(keepends=True))


def rust_channel() -> str:
    """Read the repository pin in source or copied installed-consumer layouts."""
    directory = Path(__file__).resolve().parent
    pin = directory / "rust-toolchain.toml"
    if not pin.is_file():
        pin = directory.parent / "rust-toolchain.toml"
    channel = tomllib.loads(pin.read_text(encoding="utf-8"))["toolchain"]["channel"]
    assert isinstance(channel, str), "repository Rust toolchain channel must be a string"
    return channel


def git_mutations_disabled() -> bool:
    """Share the opt-out between collection-time markers and fixture setup."""
    return os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1"


def git_base_environment(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Discard inherited Git state without injecting config into configuration observations."""
    environment = {name: value for name, value in (os.environ if source is None else source).items() if not name.upper().startswith("GIT_")}
    environment.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_ATTR_NOSYSTEM="1",
    )
    return environment


def git_environment(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Isolate fixture repositories from external templates, hooks and attributes."""
    environment = git_base_environment(source)
    environment.update(
        GIT_TEMPLATE_DIR="",
        GIT_CONFIG_COUNT="2",
        GIT_CONFIG_KEY_0="core.hooksPath",
        GIT_CONFIG_VALUE_0=os.devnull,
        GIT_CONFIG_KEY_1="core.attributesFile",
        GIT_CONFIG_VALUE_1=os.devnull,
    )
    return environment


GIT_FIXTURE_CONFIG = {
    "core.autocrlf": "false",
    "commit.gpgsign": "false",
    "tag.gpgsign": "false",
    "user.name": "Fixture",
    "user.email": "fixture@example.invalid",
}


def fixture_git_arguments(*args: str) -> list[str]:
    """Share fixture policy even in the install checker, which runs without package imports."""
    config = [arg for key, value in GIT_FIXTURE_CONFIG.items() for arg in ("-c", f"{key}={value}")]
    return ["--no-pager", "--no-optional-locks", *config, *args]


def cargo_environment(home: Path) -> dict[str, str]:
    """Keep installed rustup toolchains while isolating fixture Cargo settings."""
    overrides = {"RUSTC", "RUSTDOC", "RUSTFLAGS", "RUSTDOCFLAGS", "RUSTC_BOOTSTRAP", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "RUSTUP_TOOLCHAIN"}
    environment = {name: value for name, value in os.environ.items() if not name.upper().startswith("CARGO_") and name.upper() not in overrides}
    environment.update(CARGO_HOME=str(home), RUSTUP_TOOLCHAIN=rust_channel())
    return environment


def uv_environment(cache: Path, source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Use the installed interpreters with fixture-owned uv project and cache settings."""
    environment = {
        name: value
        for name, value in (os.environ if source is None else source).items()
        if (not name.upper().startswith("UV_") or name.upper() == "UV_PYTHON_INSTALL_DIR")
        and name.upper() not in {"VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONHOME", "PYTHONPATH"}
    }
    environment["UV_CACHE_DIR"] = str(cache)
    return environment
