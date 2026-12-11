"""Exercise installed-wheel setup on disposable GitHub-hosted native runners.

Downloads and installs real tools, compiles Rust, and updates the runner user's
shell configuration (or Windows user PATH). Intentionally excluded from just ci.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tomllib
from collections import ChainMap
from collections.abc import Callable, Generator, Mapping, MutableMapping
from contextlib import contextmanager
from pathlib import Path

from research_repo_tools import release_credentials
from research_repo_tools._console import console_text
from research_repo_tools.evidence import _load_json
from research_repo_tools.security import _gitleaks_records, _sarif
from research_repo_tools.toml_source import string_literal

ROOT = Path(__file__).resolve().parents[1]


def require_hosted_runner() -> None:
    """Require a GitHub-hosted Actions runner before exercising native setup."""
    if not __debug__:
        raise RuntimeError("setup checks require enabled Python assertions; remove -O or PYTHONOPTIMIZE")
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("check-setup requires a disposable GitHub-hosted runner; it installs tools and updates the runner user's PATH")


def _remove_readonly(function: Callable[..., object], path: str, error: BaseException) -> None:
    target = Path(path)
    if not isinstance(error, PermissionError) or target.is_symlink() or target.is_junction():
        raise error
    target.chmod(target.stat().st_mode | stat.S_IWUSR)
    function(path)


@contextmanager
def native_workspace() -> Generator[Path]:
    """Provide the runner-local setup workspace and remove it when the check completes."""
    require_hosted_runner()
    directory = Path(os.environ["RUNNER_TEMP"]).resolve() / "rrt-setup"
    # Fresh installation homes must have stable paths for Cargo fingerprints.
    # Exclusive creation rejects stale state and concurrent harness invocations.
    directory.mkdir()
    try:
        yield directory
    finally:
        shutil.rmtree(directory, onexc=_remove_readonly)


def check_uv_tool_owner(consumer: Path, uv: str, cli: str, python: Path, version: str, env: MutableMapping[str, str]) -> None:
    """Exercise real uv-tool receipt binding, stale-pin launch, and repeat updates."""
    root = consumer / "uv owner probe"
    root.mkdir()
    selected = ChainMap({"UV_TOOL_DIR": str(root / "tools"), "UV_TOOL_BIN_DIR": str(root / "bin")}, env)
    run([uv, "tool", "install", f"uv=={version}", "--python", str(python), "--no-config"], cwd=root, env=selected)
    executable = binary(root / "bin", "uv")
    manifest = root / "pyproject.toml"
    original = (f'[tool.uv]\nrequired-version="==0.12.10" # stale\n[tool.research-repo-tools.deps]\nuv={string_literal(str(executable))}\n').encode()
    manifest.write_bytes(original)
    receipt = root / "tools" / "uv" / "uv-receipt.toml"
    constraints = tomllib.loads(receipt.read_text(encoding="utf-8"))["tool"]
    command = [cli, "--root", str(root), "deps", "update-uv"]
    assert "uv owner: uv-tool" in run([*command, "--dry-run"], cwd=root, env=selected)
    assert manifest.read_bytes() == original
    run(command, cwd=root, env=selected)
    expected = original.replace(b"==0.12.10", f"=={version}".encode())
    assert manifest.read_bytes() == expected
    run(command, cwd=root, env=selected)
    assert manifest.read_bytes() == expected
    after = tomllib.loads(receipt.read_text(encoding="utf-8"))["tool"]
    assert all(after.get(key) == constraints.get(key) for key in ("python", "requirements", "constraints", "overrides"))


def isolated_environment(directory: Path) -> dict[str, str]:
    """Build an environment that directs managed tools and caches into the disposable workspace."""
    # Preserve native compiler/SDK and network configuration, but never inherit
    # another project's interpreter, managed tools, or uv directory overrides.
    env = {
        key: value
        for key, value in release_credentials.environment().items()
        if not key.startswith(("UV_", "RUSTUP_", "CARGO_", "PYTHON")) and key not in {"VIRTUAL_ENV", "CONDA_PREFIX", "ZDOTDIR", "BASH_ENV", "ENV"}
    }
    env.update(
        PYTHONUTF8="1",
        UV_CACHE_DIR=str(directory / "uv-cache"),
        UV_PYTHON_INSTALL_DIR=str(directory / "python"),
        UV_TOOL_DIR=str(directory / "uv-tools"),
        UV_TOOL_BIN_DIR=str(directory / "user-bin"),
        RESEARCH_REPO_TOOLS_HOME=str(directory / "managed-tools"),
    )
    if os.name != "nt":
        # uv checks shell-specific markers before SHELL. Hosted runners can
        # inherit PowerShell's marker even when this check is launched by Bash.
        for marker in ("NU_VERSION", "FISH_VERSION", "BASH_VERSION", "ZSH_VERSION", "KSH_VERSION", "PSModulePath"):
            env.pop(marker, None)
        env["SHELL"] = "/bin/zsh" if sys.platform == "darwin" else "/bin/bash"
    # Drop the outer `uv run` environment from PATH as well as VIRTUAL_ENV.
    excluded = {Path(sys.executable).parent, ROOT / ".venv" / "bin", ROOT / ".venv" / "Scripts"}
    env["PATH"] = os.pathsep.join(entry for entry in env.get("PATH", "").split(os.pathsep) if entry and Path(entry) not in excluded)
    return env


def release_environment(env: MutableMapping[str, str]) -> Mapping[str, str]:
    """Give only installed-package release operations the parent lookup tokens."""
    tokens = {name: value for name in release_credentials.VARIABLES if (value := os.environ.get(name, ""))}
    return ChainMap(tokens, env)


def run(command: list[str], *, cwd: Path, env: Mapping[str, str], expected: int = 0, input: str | None = None) -> str:
    """Print the probe's captured stdout and stderr, check its exit status, and return stdout."""
    label = release_credentials.redact(str(command), env)
    print(console_text(f"Running: {label}", sys.stdout), flush=True)
    try:
        result = subprocess.run(command, cwd=cwd, env=env, input=input, capture_output=True, encoding="utf-8", errors="replace", timeout=3600)
    except subprocess.TimeoutExpired as error:
        print(console_text(release_credentials.redact(release_credentials.diagnostics(error), env), sys.stderr), file=sys.stderr, flush=True)
        raise
    print(console_text(release_credentials.redact(result.stdout, env), sys.stdout), end="", flush=True)
    print(console_text(release_credentials.redact(result.stderr, env), sys.stderr), end="", file=sys.stderr, flush=True)
    if result.returncode != expected:
        raise RuntimeError(f"Expected exit {expected}, got {result.returncode}: {label}")
    return result.stdout


def binary(directory: Path, name: str) -> Path:
    """Construct the host's executable name under the selected directory."""
    return directory / (f"{name}.exe" if os.name == "nt" else name)


def shell_state() -> dict[str, bytes | str | None]:
    """Snapshot the persistent shell configuration that setup must preserve."""
    if os.name == "nt":
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _kind = winreg.QueryValueEx(key, "Path")
        return {"user PATH": value}
    paths = [Path.home() / name for name in (".profile", ".bash_profile", ".bashrc", ".zshenv", ".zprofile", ".zshrc")]
    return {path.name: path.read_bytes() if path.exists() else None for path in paths}


def verify_shell(consumer: Path, env: MutableMapping[str, str], expected_just: str) -> ChainMap[str, str]:
    """Verify Just in a fresh shell and return an environment that selects the same executable."""
    user_bin = Path(env["UV_TOOL_BIN_DIR"])
    if os.name == "nt":
        # Child processes inherit stale PATH. Model a new terminal by refreshing
        # the user segment from the actual registry value written by uv.
        command = [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "$ErrorActionPreference = 'Stop'; "
            "$env:PATH = [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + $env:PATH; "
            "(Get-Command just -CommandType Application).Source; just --version; exit $LASTEXITCODE",
        ]
    else:
        command = [env["SHELL"], "-ic", "command -v just && just --version"]
    output = run(command, cwd=consumer, env=env).strip().splitlines()
    assert len(output) >= 2 and Path(output[-2]) == binary(user_bin, "just") and output[-1] == f"just {expected_just}", output
    # Use the now-verified user command for subsequent checks and repeat setup.
    return ChainMap({"PATH": str(user_bin) + os.pathsep + env["PATH"]}, env)


def check_cargo_update(consumer: Path, cli: str, just: str, env: Mapping[str, str]) -> None:
    """Exercise Cargo update recipes against a temporary native consumer."""
    manifest = consumer / "Cargo.toml"
    manifest.write_text(
        '[package]\nname="native-update-consumer"\nversion="0.1.0"\nedition="2021"\n[lib]\npath="cargo_smoke.rs"\n[dependencies]\nitoa="0.4.8"\n',
        encoding="utf-8",
        newline="\n",
    )
    (consumer / "cargo_smoke.rs").write_text("pub use itoa;\n", encoding="utf-8", newline="\n")
    original = tomllib.loads(manifest.read_text(encoding="utf-8"))
    cargo = [cli, "toolchain", "run", "--", "cargo"]
    run([*cargo, "generate-lockfile"], cwd=consumer, env=env)
    lockfile = consumer / "Cargo.lock"
    locked = {package["name"]: package["version"] for package in tomllib.loads(lockfile.read_text(encoding="utf-8"))["package"]}
    assert locked["itoa"].startswith("0.4."), locked
    # Use the packaged recipe and real cargo-edit. A caret requirement permits
    # the incompatible upgrade; an exact `=0.4.8` pin would require --pinned.
    run([just, "update-cargo-dependencies"], cwd=consumer, env=env)
    updated = tomllib.loads(manifest.read_text(encoding="utf-8"))
    assert updated["dependencies"]["itoa"] != original["dependencies"]["itoa"], "Cargo requirement did not advance"
    original["dependencies"]["itoa"] = updated["dependencies"]["itoa"]
    assert updated == original, "dependency update changed unrelated Cargo declarations"
    locked = {package["name"]: package["version"] for package in tomllib.loads(lockfile.read_text(encoding="utf-8"))["package"]}
    assert "itoa" in locked and not locked["itoa"].startswith("0.4."), "Cargo lock resolution did not advance to an incompatible release"
    # --locked rejects stale resolution, and compilation checks that the real
    # updated dependency is usable with the declared, managed Rust toolchain.
    run([*cargo, "check", "--locked"], cwd=consumer, env=env)


def check_clippy_sarif(consumer: Path, cli: str, env: Mapping[str, str]) -> None:
    """Exercise the real converters, including failed input, through managed run."""
    source = consumer / "diagnostic.rs"
    source.write_text("fn main() { let unused = 1; }\n", encoding="utf-8", newline="\n")
    diagnostic = {
        "reason": "compiler-message",
        "package_id": "path+file:///fixture#diagnostic@0.1.0",
        "manifest_path": str(consumer / "Cargo.toml"),
        "target": {
            "kind": ["bin"],
            "crate_types": ["bin"],
            "name": "diagnostic",
            "src_path": str(source),
            "edition": "2021",
            "doc": True,
            "doctest": False,
            "test": True,
        },
        "message": {
            "message": "unused variable: `unused`",
            "code": {"code": "unused_variables", "explanation": None},
            "level": "warning",
            "spans": [
                {
                    "file_name": "diagnostic.rs",
                    "byte_start": 16,
                    "byte_end": 22,
                    "line_start": 1,
                    "line_end": 1,
                    "column_start": 17,
                    "column_end": 23,
                    "is_primary": True,
                    "text": [{"text": "fn main() { let unused = 1; }", "highlight_start": 17, "highlight_end": 23}],
                    "label": None,
                    "suggested_replacement": None,
                    "suggestion_applicability": None,
                    "expansion": None,
                }
            ],
            "children": [],
            "rendered": "warning: unused variable: `unused`\n",
        },
    }
    prefix = [cli, "toolchain", "run", "--"]
    sarif = run([*prefix, "clippy-sarif"], cwd=consumer, env=env, input=json.dumps(diagnostic) + "\n")
    report = json.loads(sarif)
    assert report["version"] == "2.1.0", report
    (result,) = report["runs"][0]["results"]
    assert result["ruleId"] == "unused_variables", result
    assert "unused variable" in result["message"]["text"], result
    assert "unused variable" in run([*prefix, "sarif-fmt"], cwd=consumer, env=env, input=sarif)
    # clippy-sarif intentionally ignores malformed diagnostic lines upstream;
    # a missing input file supplies a reliable real converter failure instead.
    run([*prefix, "clippy-sarif", "--input", "absent-diagnostics.json"], cwd=consumer, env=env, expected=1)
    run([*prefix, "sarif-fmt"], cwd=consumer, env=env, input="not SARIF", expected=1)


def check_security_binaries(consumer: Path, cli: str, env: Mapping[str, str]) -> None:
    """Run real scanners against portable synthetic inputs, with no Git mutation."""
    prefix = [cli, "toolchain", "run", "--"]
    rules = consumer / "synthetic-gitleaks.toml"
    rules.write_bytes(b'[[rules]]\nid="fixture"\nregex="synthetic-fixture-value-[0-9]+"\n')
    source = consumer / "synthetic secret.txt"
    source.write_bytes(b'key = "synthetic-fixture-value-123456"\r\n')
    for fmt in ("json", "sarif"):
        report = consumer / f"gitleaks.{fmt}"
        run(
            [
                *prefix,
                "gitleaks",
                "dir",
                str(source),
                "--config",
                str(rules),
                "--redact=100",
                "--ignore-gitleaks-allow",
                "--no-banner",
                "--report-format",
                fmt,
                "--report-path",
                str(report),
            ],
            cwd=consumer,
            env=env,
            expected=1,
        )
        payload = report.read_bytes()
        assert b"synthetic-fixture-value-123456" not in payload, "native scanner failed to redact synthetic secret"
        findings = _load_json(payload, f"Gitleaks {fmt}")
        if fmt == "json":
            rules_found = [finding.rule for _, finding in _gitleaks_records(findings, "working")]
        else:
            rules_found = [result.get("ruleId") for result in _sarif(findings)]
        assert rules_found == ["fixture"], f"Gitleaks {fmt} did not report exactly the synthetic finding"
    assert "2.6.0" in run([*prefix, "osv-scanner", "--version"], cwd=consumer, env=env)
    # Parse an empty supported lockfile locally; OSV's documented no-packages
    # status verifies argument parsing without making advisories a setup gate.
    lockfile = consumer / "empty" / "Cargo.lock"
    lockfile.parent.mkdir()
    lockfile.write_bytes(b"version = 4\n")
    run(
        [*prefix, "osv-scanner", "scan", "source", "--no-call-analysis=go", "--no-call-analysis=rust", "--lockfile", ":" + str(lockfile)],
        cwd=consumer,
        env=env,
        expected=128,
    )


def _installed_paths(statuses: object) -> dict[str, Path]:
    """Require one successful status and executable path per reported tool."""
    if not isinstance(statuses, list) or not statuses:
        raise ValueError("toolchain check must report installed tools")
    paths = {}
    for entry in statuses:
        match entry:
            case {"name": str(name), "ok": True, "path": str(path)} if name and path and name not in paths:
                paths[name] = Path(path)
            case _:
                raise ValueError("toolchain check returned a failed, duplicate, or malformed status")
    return paths


def check(dist: Path) -> None:
    """Verify installed setup, command discovery, and consumer recipes on the hosted platform."""
    require_hosted_runner()
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = metadata["project"]["version"]
    uv_version = metadata["tool"]["uv"]["required-version"]
    just_version = next(item.removeprefix("rust-just==") for item in metadata["project"]["dependencies"] if item.startswith("rust-just=="))
    dev_pin = next(item for item in metadata["project"]["optional-dependencies"]["python-tools"] if item.startswith("ruff=="))
    wheel = dist / f"research_repo_tools-{version}-py3-none-any.whl"
    if not wheel.is_file():
        raise ValueError(f"Build artifact is missing: {wheel}")
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv must already be installed")
    just_program = binary(Path(sys.executable).parent, "just")
    generator_version = run(
        [str(just_program), "--justfile", str(ROOT / "justfile"), "--evaluate", "git_cliff_version"], cwd=ROOT, env=release_credentials.environment()
    ).strip()
    rust_channel = tomllib.loads((ROOT / "rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]["channel"]
    # Windows' user TEMP plus the managed Rust hierarchy can exceed link.exe's
    # path limit. RUNNER_TEMP provides a short, runner-owned workspace on all hosts.
    with native_workspace() as directory:
        consumer = directory / "consumer with spaces"
        consumer.mkdir()
        env = isolated_environment(directory)
        (consumer / "pyproject.toml").write_text(
            '[project]\nname="native-setup-consumer"\nversion="0.1.0"\nrequires-python=">=3.15,<3.16"\n'
            f'[dependency-groups]\ntooling=["research-repo-tools=={version}"]\ndev=[{{include-group="tooling"}}, "{dev_pin}"]\n'
            f'[tool.uv]\npackage=false\ndefault-groups=[]\nrequired-version="{uv_version}"\n'
            f"[tool.uv.sources]\nresearch-repo-tools={{path={string_literal(str(wheel.resolve()))}}}\n"
            '[tool.research-repo-tools.toolchain.cargo]\ncargo-deny="0.20.2"\ncargo-edit="0.13.13"\nclippy-sarif="0.8.0"\n'
            f'git-cliff="{generator_version}"\nsarif-fmt="0.8.0"\n'
            '[tool.research-repo-tools.toolchain.binaries]\ndprint="0.60.1"\ngitleaks="8.30.1"\nosv-scanner="2.6.0"\nrumdl="0.2.78"\n',
            encoding="utf-8",
            newline="\n",
        )
        (consumer / ".python-version").write_text("3.15\n", encoding="utf-8", newline="\n")
        (consumer / "rust-toolchain.toml").write_text(
            f'[toolchain]\nchannel="{rust_channel}"\nprofile="minimal"\ncomponents=["rustfmt"]\ntargets=["wasm32-unknown-unknown"]\n',
            encoding="utf-8",
            newline="\n",
        )
        run([uv, "lock", "--managed-python"], cwd=consumer, env=env)
        declarations = {name: (consumer / name).read_bytes() for name in (".python-version", "pyproject.toml", "rust-toolchain.toml", "uv.lock")}
        launch = [uv, "run", "--locked", "--managed-python", "--only-group", "tooling", "research-repo-tools"]
        initial = json.loads(run([*launch, "toolchain", "check", "--json"], cwd=consumer, env=env, expected=1))
        assert any(not status["ok"] for status in initial if status["name"] == "rustup"), initial
        assert not Path(env["RESEARCH_REPO_TOOLS_HOME"]).exists(), "read-only check installed tools"
        scripts = consumer / ".venv" / ("Scripts" if os.name == "nt" else "bin")
        assert not binary(scripts, "ruff").exists(), "tooling-only startup installed dev dependencies"
        # The first launch installed the wheel without credentials. Invoke its
        # Python directly so this authenticated operation cannot sync packages.
        binary_sync = [str(binary(scripts, "python")), "-I", "-X", "utf8", "-m", "research_repo_tools", "toolchain", "sync-binaries"]
        run(binary_sync, cwd=consumer, env=release_environment(env))
        run([*launch, "setup"], cwd=consumer, env=env)
        assert binary(scripts, "ruff").is_file(), "setup did not synchronize dev dependencies"
        assert not (consumer / "scripts").exists(), "setup generated obsolete bootstrap launchers"
        configured = shell_state()
        active = verify_shell(consumer, env, just_version)
        cli = str(binary(scripts, "research-repo-tools"))

        def tool_statuses() -> object:
            output = run([cli, "toolchain", "check", "--json"], cwd=consumer, env=active)
            return _load_json(output.encode("utf-8"), "toolchain check")

        statuses = tool_statuses()
        selected = _installed_paths(statuses)
        assert selected["just"] == binary(Path(env["UV_TOOL_BIN_DIR"]), "just")
        assert selected["Python"] == binary(scripts, "python")
        # A system installation must never satisfy the managed Rust/Cargo pins.
        for name in (
            "rustup",
            "rustc",
            "cargo",
            "cargo-deny",
            "cargo-edit-upgrade",
            "clippy-sarif",
            "dprint",
            "git-cliff",
            "sarif-fmt",
            "gitleaks",
            "osv-scanner",
            "rumdl",
        ):
            assert selected[name].is_relative_to(env["RESEARCH_REPO_TOOLS_HOME"]), selected[name]
        probe = (
            "import json, shutil, sys, research_repo_tools; "
            "print(json.dumps({'python': sys.executable, 'base_prefix': sys.base_prefix, 'package': research_repo_tools.__file__, "
            "**{name: shutil.which(name) for name in ('rustc', 'cargo', 'cargo-upgrade', 'git-cliff')}}))"
        )
        resolved = json.loads(run([cli, "toolchain", "run", "--", "python", "-c", probe], cwd=consumer, env=active))
        assert Path(resolved["python"]) == selected["Python"]
        assert Path(resolved["base_prefix"]).is_relative_to(env["UV_PYTHON_INSTALL_DIR"]), resolved
        assert Path(resolved["package"]).is_relative_to(consumer), "imported the source checkout instead of the installed wheel"
        for name in ("rustc", "cargo"):
            assert Path(resolved[name]) == binary(selected["rustup"].parent, name), resolved
        assert Path(resolved["git-cliff"]) == selected["git-cliff"], resolved
        assert Path(resolved["cargo-upgrade"]) == selected["cargo-edit-upgrade"], resolved
        assert run([cli, "toolchain", "run", "--", "cargo", "deny", "--version"], cwd=consumer, env=active).strip() == "cargo-deny 0.20.2"
        (consumer / "smoke.rs").write_text('fn main() { println!("native setup works"); }\n', encoding="utf-8", newline="\n")
        program = binary(consumer, "smoke")
        run([cli, "toolchain", "run", "--", "rustc", "smoke.rs", "-o", str(program)], cwd=consumer, env=active)
        assert run([str(program)], cwd=consumer, env=active).strip() == "native setup works"
        run([cli, "templates", "justfile", "--output", "justfile"], cwd=consumer, env=active)
        (consumer / "CHANGELOG.md").write_text("# Changelog\n\n## [0.1.0] - 2026-09-16\n\n- Native recipes work.\n", encoding="utf-8", newline="\n")
        just = shutil.which("just", path=active["PATH"])
        assert just is not None
        assert "release-notes" in run([just, "help"], cwd=consumer, env=active)
        assert run([just, "release-notes", "v0.1.0"], cwd=consumer, env=active).strip() == "- Native recipes work."
        # Compare installed executable identities, declarations, and shell state.
        # Checks may access caches; access timestamps are deliberately excluded.
        installed = {path: (path.stat().st_ino, path.stat().st_size, path.stat().st_mtime_ns) for path in selected.values()}
        run(binary_sync, cwd=consumer, env=release_environment(active))
        assert installed == {path: (path.stat().st_ino, path.stat().st_size, path.stat().st_mtime_ns) for path in installed}, "warm binary sync replaced tools"
        run([cli, "setup"], cwd=consumer, env=active)
        assert installed == {path: (path.stat().st_ino, path.stat().st_size, path.stat().st_mtime_ns) for path in installed}, "repeat setup replaced tools"
        assert declarations == {name: (consumer / name).read_bytes() for name in declarations}, "setup changed declarations or lockfile"
        assert shell_state() == configured, "repeat setup changed shell configuration"
        assert tool_statuses() == statuses
        verify_shell(consumer, env, just_version)
        check_uv_tool_owner(consumer, uv, cli, selected["Python"], uv_version.removeprefix("=="), active)
        assert shell_state() == configured, "uv owner updates changed shell configuration"
        check_clippy_sarif(consumer, cli, active)
        check_security_binaries(consumer, cli, active)
        check_cargo_update(consumer, cli, just, active)
        assert declarations == {name: (consumer / name).read_bytes() for name in declarations}, "dependency update changed tool or Python declarations"
        # Exercise explicit resolution, installation, declaration publication,
        # and managed execution on every native platform. Never use user Cargo.
        run([cli, "toolchain", "upgrade", "--dry-run"], cwd=consumer, env=release_environment(active))
        assert (consumer / "pyproject.toml").read_bytes() == declarations["pyproject.toml"]
        # Bypass uv/Just synchronization when providing release credentials.
        run([cli, "toolchain", "upgrade"], cwd=consumer, env=release_environment(active))
        upgraded = tomllib.loads((consumer / "pyproject.toml").read_text(encoding="utf-8"))
        cargo_pins = upgraded["tool"]["research-repo-tools"]["toolchain"]["cargo"]
        assert set(cargo_pins) == {"cargo-deny", "cargo-edit", "clippy-sarif", "git-cliff", "sarif-fmt"}
        assert run([cli, "toolchain", "run", "--", "cargo", "deny", "--version"], cwd=consumer, env=active).strip() == f"cargo-deny {cargo_pins['cargo-deny']}"
        assert run([cli, "toolchain", "run", "--", "cargo", "upgrade", "--version"], cwd=consumer, env=active).strip() == (
            f"cargo-edit-upgrade {cargo_pins['cargo-edit']}"
        )
        assert cargo_pins["git-cliff"] in run([cli, "toolchain", "run", "--", "git-cliff", "--version"], cwd=consumer, env=active)
        check_clippy_sarif(consumer, cli, active)
        assert _installed_paths(tool_statuses()).keys() == selected.keys(), "upgrade changed the checked tool inventory"
        for name in (".python-version", "rust-toolchain.toml", "uv.lock"):
            assert (consumer / name).read_bytes() == declarations[name]
        assert all(path.exists() for path in selected.values()), "upgrade removed old versioned tools"
        # Cleanup must also work through the installed recipe on native Windows.
        # This synthetic obsolete Cargo install belongs only to this disposable store.
        obsolete = selected["git-cliff"].parent.parent.with_name("0.0.1")
        obsolete.mkdir()
        (obsolete / "sentinel").write_bytes(b"obsolete installation fixture\r\n")
        assert str(obsolete) in run([just, "clean"], cwd=consumer, env=active)
        assert obsolete.is_dir(), "preview removed an installation"
        run([just, "clean", "--apply"], cwd=consumer, env=active)
        assert not obsolete.exists(), "cleanup retained an obsolete installation"
        assert _installed_paths(tool_statuses()).keys() == selected.keys(), "cleanup changed the checked tool inventory"
        print("PASS: native setup, managed execution, upgrade and cleanup, Cargo update, Rust compilation, user Just, and repeat setup", flush=True)


if __name__ == "__main__":
    try:
        check(ROOT / "dist")
    except subprocess.TimeoutExpired:
        # run() already reported the captured streams with credentials removed.
        raise SystemExit(1) from None
