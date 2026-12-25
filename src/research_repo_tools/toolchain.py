"""Explicit, versioned tool installation and execution for consumer checkouts."""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from importlib.metadata import version
from pathlib import Path
from typing import TextIO

from packaging.specifiers import SpecifierSet

from research_repo_tools import release_credentials
from research_repo_tools._console import console_text, write_json_stdout
from research_repo_tools._http import open_https
from research_repo_tools._venv_config import environment_python
from research_repo_tools.process import ExecutableNotFoundError, resolve_executable, run_safe_command
from research_repo_tools.tool_pins import SEMVER
from research_repo_tools.toolchain_config import RUSTUP_VERSION, BinaryTool, CargoTool, Toolchain, executable, home, host_target

INSTALL_TIMEOUT = 3600
FAILURES = (ExecutableNotFoundError, OSError, ValueError, subprocess.SubprocessError)


@dataclass(frozen=True)
class Status:
    """A tool probe's required and observed versions, executable path, and pass status."""

    name: str
    required: str
    actual: str
    path: str
    ok: bool


def _probe_key(paths: list[Path]) -> tuple[object, ...]:
    """Notice environment edits, symlink changes, and replaced managed files."""
    files = []
    for path in paths:
        try:
            stat = path.stat()
            files.append((path, path.resolve(), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_mode))
        except OSError as error:
            files.append((path, error.errno))
    return tuple(sorted(os.environ.items())), tuple(files)


def _probe(
    path: str | Path,
    name: str,
    required: str,
    args: tuple[str, ...] = ("--version",),
    *,
    env: dict[str, str],
    cwd: Path,
    version_label: str | None = None,
) -> Status:
    try:
        selected = str(resolve_executable(path, cwd=cwd, env=env))
    except ExecutableNotFoundError:
        return Status(name, required, "missing", str(path), False)
    try:
        output = run_safe_command(selected, list(args), env=env, cwd=cwd, timeout=30).stdout.strip()
        platform_suffix = r"(?:\.windows\.\d+)?" if name == "git version" else ""
        label = name if version_label is None else version_label
        prefix = re.escape(label) + r"\s+" if label else ""
        match = re.match(rf"^{prefix}({SEMVER.pattern}){platform_suffix}(?=\s|$)", output)
        if match is None:
            raise ValueError(f"unrecognized {name} version output: {output[:200]}")
        actual = match[1]
        return Status(name, required, actual, selected, actual == required if required else True)
    except FAILURES as error:
        return Status(name, required, release_credentials.diagnostics(error, single_line=True), selected, False)


def _select(plan: Toolchain, tools: Sequence[str]) -> Toolchain:
    """Resolve exact catalog names before any discovery or installation effects."""
    if not isinstance(tools, Sequence) or isinstance(tools, (str, bytes)) or not tools:
        raise ValueError("tool selection must be a nonempty sequence of catalog names")
    selected: set[str] = set()
    for name in tools:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
            raise ValueError("tool selections must be exact catalog names, or cargo for the pinned Rust toolchain")
        if name in selected:
            raise ValueError(f"duplicate tool selection: {name}")
        matches = sum(tool.package == name for tool in plan.cargo) + sum(tool.name == name for tool in plan.binaries)
        matches += int(name == "cargo" and plan.rust is not None)
        if matches != 1:
            raise ValueError(f"tool selection {name!r} must resolve to exactly one declared tool; found {matches}")
        selected.add(name)
    cargo = tuple(tool for tool in plan.cargo if tool.package in selected)
    needs_rust = bool(cargo) or "cargo" in selected
    if needs_rust and plan.rust is None:
        raise ValueError("selected Cargo tools require a declared Rust toolchain")
    rust = replace(plan.rust, profile="minimal", components=(), targets=()) if needs_rust and plan.rust else None
    return replace(plan, rust=rust, cargo=cargo, binaries=tuple(tool for tool in plan.binaries if tool.name in selected))


class Runtime:
    """Keep manager homes and Cargo installations separate from user-owned tools.

    Construction and inspection do not create directories or install anything.
    Installations are keyed by host, toolchain, package, and package version.
    Cargo compilation is shared per host/toolchain with Cargo fingerprinting.
    ``tools=None`` retains full contributor setup. Explicit catalog names select
    only those tools; ``cargo`` selects the pinned minimal Rust/Cargo toolchain.
    Cargo packages also include that prerequisite, without extra components or
    targets. Selection never synchronizes the consumer's Python environment.
    """

    def __init__(self, plan: Toolchain, *, tools: Sequence[str] | None = None):
        self.plan = plan if tools is None else _select(plan, tools)
        self._selected = tools is not None
        self.base = home()
        build_home = os.environ.get("RESEARCH_REPO_TOOLS_CARGO_BUILD_HOME")
        self.build_home = Path(build_home).expanduser() if build_home not in (None, "") else self.base / "cargo-build"
        if not self.build_home.is_absolute():
            raise ValueError("RESEARCH_REPO_TOOLS_CARGO_BUILD_HOME must be absolute")
        self.host = host_target()
        self.manager = self.base / "rustup" / RUSTUP_VERSION / self.host
        self.rustup = executable(self.manager / "cargo" / "bin", "rustup")
        self._probes: ContextVar[dict[str, tuple[tuple[object, ...], Status]] | None] = ContextVar("toolchain_probes", default=None)

    @contextmanager
    def _operation(self) -> Generator[None]:
        """Share probes only within this operation, including nested helpers."""
        if self._probes.get() is not None:
            yield
            return
        token = self._probes.set({})
        try:
            yield
        finally:
            self._probes.reset(token)

    def _cached_probe(self, name: str, paths: list[Path], probe: Callable[[], Status]) -> Status:
        cache = self._probes.get()
        if cache is None:
            return probe()
        previous = cache.get(name)
        if previous is not None:
            key, status = previous
            if key == _probe_key([*paths, *([Path(status.path)] if status.path else [])]):
                return status
        status = probe()
        # Failed discovery may be repaired outside the selected paths, so retry
        # failures rather than caching evidence about an absent interpreter.
        if status.ok:
            cache[name] = (_probe_key([*paths, *([Path(status.path)] if status.path else [])]), status)
        else:
            cache.pop(name, None)
        return status

    def cargo_root(self, tool: CargoTool) -> Path:
        """Locate the managed Cargo installation for the requested tool, version, and host."""
        assert self.plan.rust is not None
        return self.base / "cargo" / self.host / self.plan.rust.channel / tool.package / tool.version

    def binary_path(self, tool: BinaryTool) -> Path:
        """Locate the expected executable for a pinned prebuilt tool."""
        return executable(self.base / "binaries" / self.host / tool.name / tool.version / "bin", tool.name)

    def binary_status(self, tool: BinaryTool) -> Status:
        """Inspect the managed binary and report a version mismatch or probe failure as status."""
        from research_repo_tools.prebuilt_tools import version_at

        path = self.binary_path(tool)
        try:
            actual = version_at(path, tool, cwd=self.plan.root, env=release_credentials.environment())
            return Status(tool.name, tool.version, actual, str(path), actual == tool.version)
        except FAILURES as error:
            return Status(tool.name, tool.version, release_credentials.diagnostics(error, single_line=True), str(path), False)

    def environment(self) -> dict[str, str]:
        """Build PATH from managed tool locations and any successfully probed Python and uv executables."""
        with self._operation():
            python = None if self._selected else self.python_status(self.uv_status())
            return self._environment(python)

    def export_environment(self, destination: Path) -> None:
        """Verify this selection, then append checked assignments to a command file."""
        from research_repo_tools.ci import export_environment

        if not report(self.inspect(), stream=sys.stderr):
            raise ValueError("toolchain is incomplete; run toolchain sync before exporting")
        environment = self.environment()
        environment["RESEARCH_REPO_TOOLS_HOME"] = str(self.base)
        names = ["RESEARCH_REPO_TOOLS_HOME"]
        if not self._selected:
            names.append("UV_PYTHON_INSTALL_DIR")
        names.append("PATH")
        if self.plan.rust:
            names.extend(["CARGO_HOME", "CARGO_NET_GIT_FETCH_WITH_CLI", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "RUSTUP_AUTO_INSTALL", "RUSTUP_NO_UPDATE_CHECK"])
        export_environment(destination, names, environment=environment)

    def setup_environment(self) -> dict[str, str]:
        """Select managed tools while withholding release-lookup credentials."""
        return release_credentials.environment(self.environment())

    def project_environment(self) -> dict[str, str]:
        """Keep project synchronization rooted here while preserving its venv override."""
        env = self.setup_environment()
        for name in ("UV_PROJECT", "UV_WORKING_DIR", "UV_WORKING_DIRECTORY", "UV_ENV_FILE"):
            env.pop(name, None)
        return env

    def _managed_environment(self) -> tuple[dict[str, str], list[Path]]:
        """Compose managed locations without probing or installing tools."""
        env = dict(os.environ)
        # Private by default so shared cleanup can distinguish package-owned
        # interpreters from uv installations used by unrelated projects.
        if not self._selected:
            env.setdefault("UV_PYTHON_INSTALL_DIR", str(self.base / "python"))
        paths = [self.cargo_root(tool) / "bin" for tool in self.plan.cargo]
        paths.extend(self.binary_path(tool).parent for tool in self.plan.binaries)
        if self.plan.rust:
            paths.append(self.rustup.parent)
            env.setdefault("CARGO_NET_GIT_FETCH_WITH_CLI", "true")
            env.update(
                CARGO_HOME=str(self.manager / "cargo"),
                RUSTUP_HOME=str(self.manager / "toolchains"),
                RUSTUP_TOOLCHAIN=self.plan.rust.channel,
                RUSTUP_AUTO_INSTALL="0",
                RUSTUP_NO_UPDATE_CHECK="1",
            )
        return env, paths

    def _environment(self, python: Status | None = None) -> dict[str, str]:
        """Build probe environments without recursively looking up Python."""
        env, paths = self._managed_environment()
        if python is not None and python.ok:
            paths.append(Path(python.path).parent)
        if not self._selected:
            uv = self.uv_status()
            if uv.ok:
                paths.append(Path(uv.path).parent)
        env["PATH"] = os.pathsep.join([*map(str, paths), env.get("PATH", "")])
        return env

    def uv_status(self) -> Status:
        """Inspect the uv executable selected by PATH and compare its version with the plan."""
        # uv is an external prerequisite, never installed or replaced by setup.
        env = release_credentials.environment()
        try:
            selected = resolve_executable("uv", cwd=self.plan.root, env=env)
        except ExecutableNotFoundError:
            return Status("uv", self.plan.uv, "missing", "uv", False)
        return self._cached_probe("uv", [selected], lambda: _probe(selected, "uv", self.plan.uv, env=env, cwd=self.plan.root))

    def python_status(self, uv: Status) -> Status:
        """Check the project interpreter's version, falling back to uv's managed interpreter."""
        environment = Path(os.environ.get("UV_PROJECT_ENVIRONMENT") or ".venv")
        if not environment.is_absolute():
            environment = self.plan.root / environment
        paths = [environment, environment / "pyvenv.cfg", environment_python(environment)]
        paths.append(Path(os.environ.get("UV_PYTHON_INSTALL_DIR") or self.base / "python"))
        # Include the uv executable: changing it can change interpreter discovery.
        if uv.path:
            paths.append(Path(uv.path))
        return self._cached_probe("python", paths, lambda: self._python_status(uv, environment))

    def _python_status(self, uv: Status, environment: Path) -> Status:
        required = self.plan.python_request
        if not uv.ok:
            return Status("Python", required, "uv unavailable", "", False)
        if (environment / "pyvenv.cfg").is_file():
            status = self._python_probe(environment_python(environment))
            if status.ok:
                return status
        try:
            result = run_safe_command(
                uv.path,
                ["python", "find", "--system", "--managed-python", "--no-python-downloads", required],
                cwd=self.plan.root,
                env=release_credentials.environment(self._environment()),
                timeout=30,
            )
            path = result.stdout.strip()
            if not path or not Path(path).is_absolute():
                raise ValueError("uv python find did not return an absolute interpreter path")
            return self._python_probe(path)
        except FAILURES as error:
            return Status("Python", required, release_credentials.diagnostics(error, single_line=True), "", False)

    def _python_probe(self, path: str | Path) -> Status:
        required = self.plan.python_request
        status = _probe(path, "Python", "", env=release_credentials.environment(self._environment()), cwd=self.plan.root)
        return Status("Python", required, status.actual, status.path, status.ok and status.actual in SpecifierSet(required))

    def rust_statuses(self) -> list[Status]:
        """Inspect the pinned Rust manager and toolchain, or return no statuses for a Python-only plan."""
        rust = self.plan.rust
        if rust is None:
            return []
        env = self.setup_environment()
        manager = _probe(self.rustup, "rustup", RUSTUP_VERSION, env=env, cwd=self.plan.root)
        statuses = [manager]
        if not manager.ok:
            return [*statuses, Status("Rust", rust.channel, "rustup unavailable", "", False)]
        for binary in ("rustc", "cargo"):
            try:
                selected = self._rustup(["which", "--toolchain", rust.channel, binary]).stdout.strip()
                if not selected or not Path(selected).is_absolute():
                    raise ValueError(f"rustup which did not return an absolute {binary} path")
                # Cargo's patch version can differ from the Rust release containing it.
                status = _probe(selected, binary, rust.channel if binary == "rustc" else "", env=env, cwd=self.plan.root)
                statuses.append(status)
            except FAILURES as error:
                statuses.append(Status(binary, rust.channel, release_credentials.diagnostics(error, single_line=True), "", False))
        for kind, names in (("component", rust.components), ("target", rust.targets)):
            if not names:
                continue
            try:
                installed = self._rustup([kind, "list", "--installed", "--toolchain", rust.channel]).stdout.splitlines()
                for name in names:
                    canonical = name.removesuffix("-preview") if name in {"llvm-tools-preview", "rustfmt-preview", "clippy-preview"} else name
                    present = any(item == canonical or (kind == "component" and item == f"{canonical}-{self.host}") for item in installed)
                    statuses.append(Status(f"Rust {kind} {name}", "installed", "installed" if present else "missing", str(self.rustup), present))
            except FAILURES as error:
                statuses.append(Status(f"Rust {kind}s", ", ".join(names), release_credentials.diagnostics(error, single_line=True), str(self.rustup), False))
        return statuses

    def cargo_status(self, tool: CargoTool) -> Status:
        """Probe the managed Cargo tool using its declared version command."""
        env = self.setup_environment()
        # cargo-machete changes argument parsing when CARGO is set. Probes invoke
        # executables directly, so never inherit Cargo's subcommand dispatch marker.
        env.pop("CARGO", None)
        return _probe(
            executable(self.cargo_root(tool) / "bin", tool.binary),
            tool.version_label or tool.binary,
            tool.version,
            tool.version_args,
            env=env,
            cwd=self.plan.root,
            version_label=tool.version_label,
        )

    def shell_status(self) -> Status:
        """Check the shell used by the packaged Just recipes on the user's PATH."""
        env = release_credentials.environment()
        try:
            selected = str(resolve_executable("sh", cwd=self.plan.root, env=env))
        except ExecutableNotFoundError:
            return Status("sh", "POSIX shell", "missing", "", False)
        try:
            run_safe_command(selected, ["-cu", ":"], cwd=self.plan.root, env=env, timeout=30)
        except FAILURES as error:
            return Status("sh", "POSIX shell", release_credentials.diagnostics(error, single_line=True), selected, False)
        return Status("sh", "POSIX shell", "available", selected, True)

    def inspect(self) -> list[Status]:
        """Inspect configured tools using a shared cache for the duration of this operation."""
        with self._operation():
            return self._inspect()

    def _inspect(self) -> list[Status]:
        if self._selected:
            return [
                *self.rust_statuses(),
                *(self.cargo_status(tool) for tool in self.plan.cargo),
                *(self.binary_status(tool) for tool in self.plan.binaries),
            ]
        uv = self.uv_status()
        just = _probe("just", "just", version("rust-just"), env=release_credentials.environment(), cwd=self.plan.root)
        # Git is a system prerequisite; no implicit installation or repository mutation.
        git = _probe("git", "git version", "", ("--no-pager", "--version"), env=release_credentials.environment(), cwd=self.plan.root)
        return [
            uv,
            self.python_status(uv),
            just,
            git,
            self.shell_status(),
            *self.rust_statuses(),
            *(self.cargo_status(tool) for tool in self.plan.cargo),
            *(self.binary_status(tool) for tool in self.plan.binaries),
        ]

    def _rustup(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Capture rustup output for toolchain discovery."""
        return run_safe_command(str(self.rustup), args, cwd=self.plan.root, env=self.setup_environment(), timeout=30)

    def sync(self) -> None:
        """Converge on declared versions, then verify every selected executable."""
        with self._operation():
            self._sync()

    def _sync(self) -> None:
        if not self._selected:
            uv = self.uv_status()
            if not uv.ok:
                raise RuntimeError(f"uv {self.plan.uv} must be installed and available on PATH before setup; found {uv.actual}")
            shell = self.shell_status()
            if not shell.ok:
                raise RuntimeError(
                    f"Just recipes require a working POSIX sh on PATH before setup; found {shell.actual}. "
                    "On Windows, add Git for Windows' bin directory (containing sh.exe) to PATH, then rerun setup."
                )
            if not self.python_status(uv).ok:
                self._install(uv.path, ["python", "install", "--no-bin", "--no-registry", self.plan.python_request])
                if not self.python_status(uv).ok:
                    raise RuntimeError("Python installation did not supply the declared interpreter")
        rust = self.plan.rust
        if rust:
            if not _probe(self.rustup, "rustup", RUSTUP_VERSION, env=self.setup_environment(), cwd=self.plan.root).ok:
                self._install_rustup()
            states = self.rust_statuses()
            if not all(status.ok for status in states):
                args = ["toolchain", "install", rust.channel, "--profile", rust.profile, "--no-self-update"]
                if rust.components:
                    args += ["--component", ",".join(rust.components)]
                if rust.targets:
                    args += ["--target", ",".join(rust.targets)]
                self._install(str(self.rustup), args)
                failed = [status for status in self.rust_statuses() if not status.ok]
                if failed:
                    raise RuntimeError(f"Rust installation failed verification: {failed}")
            for tool in self.plan.cargo:
                if self.cargo_status(tool).ok:
                    continue
                self._install(
                    str(self.rustup),
                    [
                        "run",
                        rust.channel,
                        "cargo",
                        "install",
                        "--locked",
                        "--profile",
                        "release",
                        "--version",
                        f"={tool.version}",
                        "--root",
                        str(self.cargo_root(tool)),
                        "--target-dir",
                        str(self.build_home / self.host / rust.channel),
                        "--force",
                        tool.package,
                    ],
                )
                result = self.cargo_status(tool)
                if not result.ok:
                    raise RuntimeError(
                        f"{tool.package} installation failed verification: {result.actual}; rerun toolchain sync to repair the managed installation"
                    )

        self.sync_binaries()

    def sync_binaries(self) -> list[Status]:
        """Verify/repair only pinned release binaries; never sync or build packages."""
        from research_repo_tools.prebuilt_tools import install

        statuses = []
        for tool in self.plan.binaries:
            status = self.binary_status(tool)
            if not status.ok:
                try:
                    install(tool, self.host, self.binary_path(tool), cwd=self.plan.root, env=release_credentials.environment())
                except (*FAILURES, RuntimeError) as error:
                    raise RuntimeError(f"{tool.name} installation failed: {release_credentials.diagnostics(error)}") from None
                status = self.binary_status(tool)
                if not status.ok:
                    raise RuntimeError(f"{tool.name} installation failed verification")
            statuses.append(status)
        return statuses

    def _install(self, command: str, args: list[str]) -> None:
        print(console_text(f"Installing: {Path(command).name} {' '.join(args)}", sys.stderr), file=sys.stderr, flush=True)
        try:
            run_safe_command(command, args, cwd=self.plan.root, env=self.setup_environment(), timeout=INSTALL_TIMEOUT, capture_output=False)
        except FAILURES as error:
            native_hint = ""
            if args[-1:] == ["tectonic"]:
                native_hint = (
                    " Tectonic also requires native font/Unicode/compression/TLS libraries discoverable through pkg-config "
                    "or vcpkg (TECTONIC_DEP_BACKEND=vcpkg on Windows). Provision them using "
                    "https://tectonic-typesetting.github.io/book/latest/howto/build-tectonic/external-dep-install.html."
                )
            raise RuntimeError(
                f"Installation failed: {release_credentials.diagnostics(error)}\n"
                "Earlier successful installations are retained. Fix the reported cause and rerun toolchain sync. "
                "Native builds require Xcode Command Line Tools on macOS, a C/C++ compiler and development libraries on Linux, "
                f"or Visual Studio C++ Build Tools and a Windows SDK on Windows.{native_hint}"
            ) from error
        finally:
            # Failed installers can also leave partially changed environments.
            if (cache := self._probes.get()) is not None:
                cache.clear()

    def _install_rustup(self) -> None:
        suffix = ".exe" if os.name == "nt" else ""
        url = f"https://static.rust-lang.org/rustup/archive/{RUSTUP_VERSION}/{self.host}/rustup-init{suffix}"
        with tempfile.TemporaryDirectory(prefix="research-repo-tools-rustup-") as temporary:
            installer = Path(temporary) / f"rustup-init{suffix}"
            with open_https(url + ".sha256", timeout=30) as response:
                fields = response.read(1024).decode("ascii").split()
                checksum = fields[0] if fields else ""
            if re.fullmatch(r"[a-fA-F0-9]{64}", checksum) is None:
                raise ValueError("rustup checksum response must contain a SHA-256 digest")
            with open_https(url, timeout=60) as response:
                payload = response.read(64 * 1024 * 1024 + 1)
            if len(payload) > 64 * 1024 * 1024 or hashlib.sha256(payload).hexdigest() != checksum.lower():
                raise ValueError("rustup installer checksum mismatch; installer was not executed")
            installer.write_bytes(payload)
            installer.chmod(0o700)
            # The installer also uses its own manager homes when Rust isn't selected yet.
            self._install(str(installer), ["-y", "--no-modify-path", "--default-toolchain", "none", "--profile", "minimal"])


def report(statuses: Iterable[Status], *, json_output: bool = False, stream: TextIO | None = None) -> bool:
    """Write toolchain status and return whether all checked tools meet the plan."""
    statuses = tuple(statuses)
    output = sys.stdout if stream is None else stream
    if json_output:
        rows = [asdict(status) for status in statuses]
        if output is sys.stdout:
            write_json_stdout(rows, indent=2)
        else:
            print(json.dumps(rows, indent=2), file=output)
    else:
        for status in statuses:
            print(
                console_text(
                    f"{'OK' if status.ok else 'FAIL'} {status.name}: expected {status.required or 'available'}; found {status.actual}; path {status.path or '(none)'}",
                    output,
                ),
                file=output,
            )
    return all(status.ok for status in statuses)


def run_command(runtime: Runtime, command: Sequence[str]) -> int:
    """Execute one argument vector with the verified managed paths and return its exit status."""
    if not isinstance(command, Sequence) or isinstance(command, (str, bytes)):
        raise TypeError("command must be a sequence of individual arguments")
    command = list(command)
    if any(not isinstance(arg, str) or "\0" in arg for arg in command):  # ty: ignore[redundant-condition-strict]  Validate untyped argument vectors before tool probes.
        raise TypeError("command arguments must be strings without NUL")
    if command[:1] == ["--"]:
        command = command[1:]
    if not command or not command[0]:
        raise ValueError("toolchain run requires a command after --")
    if command[0] in {"gitleaks", "osv-scanner"} and not any(tool.name == command[0] for tool in runtime.plan.binaries):
        raise ValueError(f"{command[0]} requires an exact pin in toolchain.binaries; declare it and run just setup")
    if (command[:2] == ["cargo", "upgrade"] or command[0] == "cargo-upgrade") and not any(tool.package == "cargo-edit" for tool in runtime.plan.cargo):
        raise ValueError("cargo upgrade requires an exact cargo-edit pin in [tool.research-repo-tools.toolchain.cargo]; declare it and run just setup")
    if (command[:2] == ["cargo", "deny"] or command[0] == "cargo-deny") and not any(tool.package == "cargo-deny" for tool in runtime.plan.cargo):
        raise ValueError("cargo deny requires an exact cargo-deny pin in [tool.research-repo-tools.toolchain.cargo]; declare it and run just setup")
    if not report(runtime.inspect(), stream=sys.stderr):
        raise ValueError("toolchain is incomplete; run toolchain sync before running commands")
    env = runtime.environment()
    selected = resolve_executable(command[0], cwd=runtime.plan.root, env=env)
    result = run_safe_command(str(selected), command[1:], cwd=runtime.plan.root, env=env, capture_output=False, timeout=None, check=False)
    return result.returncode if result.returncode >= 0 else 128 - result.returncode
