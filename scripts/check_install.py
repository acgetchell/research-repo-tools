"""Build-independent wheel/sdist consumer checks using uv.

Run after `uv build`. Every environment and consumer lives outside the checkout.
No user-wide tools, sibling repositories, or project lockfiles are modified.
"""

import argparse
import json
import os
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import zipfile
from collections import ChainMap
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# The checker also runs before this package or its runtime dependencies are installed.
_toml = runpy.run_path(str(ROOT / "src/research_repo_tools/_toml_strings.py"))
string_literal = _toml["string_literal"]
string_array = _toml["string_array"]
TIMEOUT = 300
CONSUMER_TIMEOUT = 900
# Each class runs once per artifact, in the smallest dependency environment
# that can prove its contract. Keep both selections complete and disjoint.
NOTEBOOK_BASE_TESTS = ("TestInspection",)
NOTEBOOK_EXTRA_TESTS = ("TestAdvice", "TestExecutionPreflight", "TestIdPattern", "TestInstallPolicy")
PAPER_BASE_TESTS = ("TestDates", "TestMissingExtra")
PAPER_EXTRA_TESTS = ("TestPdf",)
# Native acquisition and candidate publication each need their own suite budget.
ACQUISITION_TEST_CLASSES = ("TestSuiteAcquisition", "TestCandidatePublication", "TestProgress")


def run(command: list[str], *, cwd: Path, env: Mapping[str, str], timeout: int = TIMEOUT, capture_output: bool = True) -> str:
    """Run a checked command with a timeout and decode captured output as UTF-8."""
    result = subprocess.run(command, cwd=cwd, env=env, check=True, capture_output=capture_output, encoding="utf-8", timeout=timeout)
    return result.stdout or ""


def run_isolated(python: Path, arguments: list[str], *, cwd: Path, env: Mapping[str, str], timeout: int = TIMEOUT, capture_output: bool = True) -> str:
    """Run the installed Python with isolated imports, UTF-8 streams, and bytecode writes disabled."""
    # -I ignores Python environment settings, so select these policies at startup.
    return run([str(python), "-I", "-B", "-X", "utf8", *arguments], cwd=cwd, env=env, timeout=timeout, capture_output=capture_output)


def run_consumer_suite(python: Path, arguments: list[str], *, cwd: Path, env: Mapping[str, str]) -> None:
    """Run the selected installed contracts with live pytest output and a per-suite timeout."""
    label = " ".join((Path(arguments[0]).name, *arguments[1:]))
    print(f"RUN: {cwd.name} {label} (timeout {CONSUMER_TIMEOUT}s)", flush=True)
    suite, *cases = arguments
    selected = [f"{suite}::{case}" for case in cases] or [suite]
    started = time.monotonic()
    try:
        run_isolated(
            python,
            ["-u", "-m", "pytest", "--disable-plugin-autoload", "-p", "no:cacheprovider", "-vs", *selected],
            cwd=cwd,
            env={k: v for k, v in env.items() if not k.upper().startswith("PYTEST_")},
            timeout=CONSUMER_TIMEOUT,
            capture_output=False,
        )
    finally:
        print(f"END: {cwd.name} {label} ({time.monotonic() - started:.2f}s)", flush=True)


def check_artifacts(artifacts: tuple[Path, Path], check_artifact: Callable[[Path, dict[str, str]], None], temporary: Path, env: dict[str, str]) -> None:
    """Overlap isolated artifacts, finish both, and retain every failure."""

    def timed_check(artifact: Path, isolated_env: dict[str, str]) -> None:
        started = time.monotonic()
        print(f"RUN ARTIFACT: {artifact.name}", flush=True)
        try:
            check_artifact(artifact, isolated_env)
        finally:
            print(f"END ARTIFACT: {artifact.name} ({time.monotonic() - started:.2f}s)", flush=True)

    failures = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(timed_check, artifact, {**env, "UV_CACHE_DIR": str(temporary / f"uv-cache-{index}")}) for index, artifact in enumerate(artifacts)
        ]
        for artifact, future in zip(artifacts, futures, strict=True):
            try:
                future.result()
            except Exception as error:
                error.add_note(f"Installed artifact: {artifact.name}")
                failures.append(error)
    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise ExceptionGroup("Installed distribution checks failed", failures)


def command_failures(error: Exception) -> Iterator[subprocess.CalledProcessError | subprocess.TimeoutExpired]:
    """Find captured command diagnostics inside concurrent artifact failures."""
    if isinstance(error, ExceptionGroup):
        for failure in error.exceptions:
            yield from command_failures(failure)
    elif isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        yield error


IMPORT_SMOKE = r"""
import importlib, pathlib, pkgutil, sys
requests = []
def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.gethostbyaddr", "socket.gethostbyname", "socket.getnameinfo", "socket.sendto", "socket.sendmsg"}:
        requests.append(event)
        raise AssertionError(f"imports attempted network access: {event}")
sys.addaudithook(offline)
sentinel = pathlib.Path("README.md")
original = b"# Consumer\r\n\xff\n"
sentinel.write_bytes(original)
import research_repo_tools
source = pathlib.Path(sys.argv[1]) / "src" / "research_repo_tools"
installed = pathlib.Path(research_repo_tools.__file__).parent
assert (source / "__init__.py").is_file(), f"source package is missing: {source}"
expected = {path.relative_to(source).as_posix() for path in source.rglob("*.py") if path.is_file()}
present = {path.relative_to(installed).as_posix() for path in installed.rglob("*.py") if path.is_file()}
assert not (missing := sorted(expected - present)), f"installed distribution is missing modules: {missing}"
for module in pkgutil.walk_packages(research_repo_tools.__path__, research_repo_tools.__name__ + "."):
    importlib.import_module(module.name)
assert not requests, f"imports attempted network access: {requests}"
assert set(pathlib.Path(".").iterdir()) == {sentinel} and sentinel.is_file() and not sentinel.is_symlink() and sentinel.read_bytes() == original, "imports changed consumer files"
"""

BASE_SMOKE = (
    IMPORT_SMOKE
    + r"""
import importlib.metadata, importlib.util
assert research_repo_tools.__version__ == importlib.metadata.version("research-repo-tools")
root = pathlib.Path(sys.argv[1]).resolve()
assert not pathlib.Path(research_repo_tools.__file__).resolve().is_relative_to(root)
for optional in ("nbformat", "nbclient", "pypdf", "matplotlib", "numpy", "pandas", "polars", "torch", "pytest", "ruff", "semgrep", "ty"):
    assert importlib.util.find_spec(optional) is None, optional
from research_repo_tools.changelog import TEMPLATES, template
for name in TEMPLATES:
    assert template(name).strip()
entry, = importlib.metadata.distribution("research-repo-tools").entry_points
assert (entry.group, entry.name, entry.value) == ("console_scripts", "research-repo-tools", "research_repo_tools.cli:entrypoint")
from research_repo_tools.cli import main
consumer = pathlib.Path.cwd() / "minimal consumer"
consumer.mkdir()
changelog = consumer / "CHANGELOG.md"
changelog.write_text("# Changelog\n\n## [1.1.0] - 2026-09-07\n\n- Current.\n\n## [1.0.0] - 2026-08-01\n\n- Prior.\n", newline="\n")
assert main(["--root", str(consumer), "changelog", "archive"]) == 0
assert (consumer / "docs/archives/changelog/1.0.md").is_file()
assert main(["--root", str(consumer), "changelog", "notes", "v1.0.0"]) == 0
notebook = consumer / "minimal.ipynb"
notebook.write_text('{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":[]}', newline="\n")
assert main(["--root", str(consumer), "notebooks", "group"]) == 0
assert main(["--root", str(consumer), "notebooks", "check", str(notebook)]) == 1
"""
)


def check_python_update(consumer: Path, artifact: Path, registry_wheel: Path, version: str, uv: str, just: Path, env: dict[str, str]) -> None:
    """Prove exact pins, retained constraints, full lock upgrades, and dev sync."""
    consumer.mkdir()
    # Use the same disposable interpreter store for provisioning and offline updates.
    managed_env = ChainMap({"UV_PYTHON_INSTALL_DIR": str(consumer / "managed Python")}, env)
    wheels = consumer / "wheels"
    wheels.mkdir()
    # Retain the tested artifact source mapping; the local registry also supplies
    # its wheel for offline resolution without same-version PyPI metadata.
    shutil.copyfile(registry_wheel, wheels / registry_wheel.name)

    def fixture(name: str, release: str, requires_python: str = ">=3.15", *, dependencies: tuple[str, ...] = ()) -> None:
        distribution = name.replace("-", "_")
        info = f"{distribution}-{release}.dist-info"
        with zipfile.ZipFile(wheels / f"{distribution}-{release}-py3-none-any.whl", "w") as archive:
            metadata = f"Metadata-Version: 2.3\nName: {name}\nVersion: {release}\nRequires-Python: {requires_python}\n"
            archive.writestr(f"{info}/METADATA", metadata + "".join(f"Requires-Dist: {dependency}\n" for dependency in dependencies))
            archive.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            archive.writestr(f"{info}/RECORD", "")

    for name in ("update-fixture", "pin-fixture", "marker-fixture"):
        fixture(name, "1.0.0")
    uv_version = run([uv, "--version"], cwd=consumer, env=managed_env).split()[1]
    manifest = consumer / "pyproject.toml"
    manifest.write_text(
        '[project]\nname="update-consumer"\nversion="0.1.0"\nrequires-python=">=3.15"\n'
        f'[dependency-groups]\ntooling=["research-repo-tools=={version}"]\n'
        'dev=[{include-group="tooling"}, "update-fixture>=1,<3", "pin-fixture==1.0.0", "marker-fixture==1.0.0; python_version >= \'3.15\'"]\n'
        f'[tool.uv]\npackage=false\ndefault-groups=[]\nrequired-version="=={uv_version}"\nfind-links=["wheels"]\n'
        f"[tool.uv.sources]\nresearch-repo-tools={{path={string_literal(str(artifact.resolve()))}}}\n"
        '[tool.research-repo-tools.deps]\npython-projects=["tooling/scanner project"]\n',
        encoding="utf-8",
        newline="\n",
    )
    # Distinct patch releases expose interpreter substitution inside the supported minor.
    (consumer / ".python-version").write_text("3.15.1\n", encoding="utf-8", newline="\n")
    run([uv, "python", "install", "--no-bin", "--no-registry", "3.15.1", "3.15.0"], cwd=consumer, env=managed_env)
    # Dependencies of this exact artifact are already cached by the other checks.
    offline = managed_env.new_child({"UV_OFFLINE": "1"})
    scanner = consumer / "tooling/scanner project"
    scanner.mkdir(parents=True)
    scanner_manifest = (
        '[project]\nname="scanner-consumer"\nversion="0.0.0"\nrequires-python="==3.15.0"\n'
        'dependencies=["scanner-fixture==1.0.0"]\n'
        '[tool.uv]\npackage=false\nfind-links=["../../wheels"]\noverride-dependencies=["scanner-transitive>=1,<3"]\n'
    ).encode()
    (scanner / "pyproject.toml").write_bytes(scanner_manifest)
    (scanner / ".python-version").write_text("3.15.0\n", encoding="utf-8", newline="\n")
    fixture("scanner-fixture", "1.0.0", "==3.15.0", dependencies=("scanner-transitive==1.0.0",))
    fixture("scanner-transitive", "1.0.0")
    run([uv, "sync", "--managed-python"], cwd=scanner, env=offline)
    run([uv, "sync", "--managed-python", "--group", "dev"], cwd=consumer, env=offline)
    cli = [uv, "run", "--locked", "--no-sync", "research-repo-tools"]
    run([*cli, "templates", "justfile", "--output", "justfile"], cwd=consumer, env=offline)
    probe = [
        uv,
        "run",
        "--locked",
        "--no-sync",
        "python",
        "-c",
        'import json; from importlib.metadata import version; print(json.dumps({name: version(name) for name in ("update-fixture", "pin-fixture", "marker-fixture")}))',
    ]
    assert json.loads(run(probe, cwd=consumer, env=offline)) == dict.fromkeys(("update-fixture", "pin-fixture", "marker-fixture"), "1.0.0")
    original = tomllib.loads(manifest.read_text(encoding="utf-8"))
    fixture("pin-fixture", "2.0.0")
    fixture("marker-fixture", "2.0.0")
    fixture("scanner-fixture", "2.0.0", "==3.15.0", dependencies=("scanner-transitive>=3",))
    fixture("scanner-transitive", "2.0.0")
    # A missing declared project must fail before advancing the available root pin.
    source = manifest.read_bytes()
    manifest.write_bytes(source.replace(b"tooling/scanner project", b"tooling/missing project"))
    snapshot = manifest.read_bytes(), (consumer / "uv.lock").read_bytes()
    result = subprocess.run(
        [*cli, "deps", "update-python", "--all-projects"], cwd=consumer, env=offline, capture_output=True, encoding="utf-8", timeout=TIMEOUT
    )
    assert result.returncode == 1 and "existing file" in result.stderr, result.stdout + result.stderr
    assert "tooling/missing project:" in result.stderr, result.stderr
    assert (manifest.read_bytes(), (consumer / "uv.lock").read_bytes()) == snapshot
    manifest.write_bytes(source)
    scripts = consumer / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    redirected = offline.new_child(
        {
            "UV_CONFIG_FILE": str(consumer / "missing-config.toml"),
            "UV_PROJECT_ENVIRONMENT": str(consumer / ".venv"),
            "UV_PYTHON": str(python),
            "VIRTUAL_ENV": str(consumer / ".venv"),
        }
    )
    run_isolated(python, ["-m", "research_repo_tools", "deps", "update-python", "--all-projects"], cwd=consumer, env=redirected)
    expected = {"update-fixture": "1.0.0", "pin-fixture": "2.0.0", "marker-fixture": "1.0.0"}
    assert json.loads(run(probe, cwd=consumer, env=offline)) == expected
    original["dependency-groups"]["dev"][2] = "pin-fixture==2.0.0"
    assert tomllib.loads(manifest.read_text(encoding="utf-8")) == original, "update changed retained constraints or the shared package pin"
    retained_manifest = manifest.read_bytes()
    fixture("update-fixture", "2.0.0")
    # Once exact pins are current, only a full lock upgrade can select this release.
    run([str(just), "update-python-dependencies"], cwd=consumer, env=offline)
    assert manifest.read_bytes() == retained_manifest, "update changed retained constraints or the shared package pin"
    expected["update-fixture"] = "2.0.0"
    assert json.loads(run(probe, cwd=consumer, env=offline)) == expected, "updated lock was not synchronized into dev"
    locked = tomllib.loads((consumer / "uv.lock").read_text(encoding="utf-8"))
    assert next(package["version"] for package in locked["package"] if package["name"] == "update-fixture") == "2.0.0"
    assert (scanner / "pyproject.toml").read_bytes() == scanner_manifest, "update changed the independent project's exact scanner pin"
    scanner_versions = run(
        [
            uv,
            "run",
            "--locked",
            "--no-sync",
            "python",
            "-c",
            'import sys; from importlib.metadata import version; print(sys.version_info[:3], version("scanner-fixture"), version("scanner-transitive"))',
        ],
        cwd=scanner,
        env=offline,
    )
    assert scanner_versions.strip() == "(3, 15, 0) 1.0.0 2.0.0", scanner_versions
    assert run_isolated(python, ["-c", "import sys; print(sys.version_info[:3])"], cwd=consumer, env=offline).strip() == "(3, 15, 1)"
    scanner_lock = tomllib.loads((scanner / "uv.lock").read_text(encoding="utf-8"))
    assert next(package["version"] for package in scanner_lock["package"] if package["name"] == "scanner-transitive") == "2.0.0"
    snapshot = manifest.read_bytes(), (consumer / "uv.lock").read_bytes()
    # Universal resolution needs two versions across this project's Python range.
    # Refuse to replace its single exact pin with a host-dependent choice.
    fixture("pin-fixture", "3.0.0", ">=3.16")
    result = subprocess.run([*cli, "deps", "update-python"], cwd=consumer, env=offline, capture_output=True, encoding="utf-8", timeout=TIMEOUT)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "selected multiple versions for pin-fixture" in result.stderr, result.stderr
    assert (manifest.read_bytes(), (consumer / "uv.lock").read_bytes()) == snapshot


def check_semgrep_update(
    consumer: Path, artifact: Path, version: str, uv: str, env: dict[str, str], constraints: list[str], suite: Path, pytest_requirement: str
) -> None:
    """Run the managed updater from a real prior scanner lock and scan with the installed artifact."""
    consumer.mkdir()
    uv_version = run([uv, "--version"], cwd=consumer, env=env).split()[1]
    manifest = consumer / "pyproject.toml"
    previous, expected = "1.188.0", "1.189.0"
    legacy_scanner = f"semgrep>={previous},<2"
    policy = (
        '[project]\nname="scanner-consumer"\nversion="0.1.0"\nrequires-python=">=3.15"\n'
        f'[dependency-groups]\ntooling=["research-repo-tools=={version}"]\n'
        f'dev=[{{include-group="tooling"}}, "{legacy_scanner}"]\n'
        f'[tool.uv]\npackage=false\nrequired-version="=={uv_version}"\n'
        f"override-dependencies={string_array(constraints)}\n"
        f'constraint-dependencies=["semgrep<={expected}"]\n'
        'no-build-package=["semgrep"]\n'
        f"[tool.uv.sources]\nresearch-repo-tools={{path={string_literal(str(artifact.resolve()))}}}\n"
    )
    old_constraints = [*constraints, "pywin32==312; sys_platform == 'win32'"]
    previous_policy = policy.replace(string_array(constraints), string_array(old_constraints))
    manifest.write_text(previous_policy, encoding="utf-8", newline="\n")
    (consumer / ".python-version").write_bytes(b"3.15\n")
    # A direct scanner requirement can represent a lock older than the new extra allows.
    run([uv, "lock", "--upgrade-package", f"semgrep=={previous}", "--managed-python"], cwd=consumer, env=env)
    run([uv, "sync", "--locked", "--managed-python", "--group", "dev"], cwd=consumer, env=env)
    cli = [uv, "run", "--locked", "--no-sync", "research-repo-tools"]
    scripts = consumer / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    scanner_version = ["-c", "from importlib.metadata import version; print(version('semgrep'))"]
    assert run_isolated(python, scanner_version, cwd=consumer, env=env).strip() == previous
    run([*cli, "templates", "justfile", "--output", "justfile"], cwd=consumer, env=env)
    run([uv, "run", "--locked", "--no-sync", "just", "update-python-dependencies"], cwd=consumer, env=env, capture_output=False)
    assert manifest.read_bytes() == previous_policy.encode()
    lock = consumer / "uv.lock"
    locked = {package["version"] for package in tomllib.loads(lock.read_text(encoding="utf-8"))["package"] if package["name"] == "semgrep"}
    assert locked == {expected}, locked
    assert run_isolated(python, scanner_version, cwd=consumer, env=env).strip() == expected
    manifest.write_text(policy.replace(legacy_scanner, f"research-repo-tools[semgrep]=={version}"), encoding="utf-8", newline="\n")
    run([uv, "lock", "--managed-python"], cwd=consumer, env=env)
    run([uv, "sync", "--locked", "--managed-python", "--group", "dev"], cwd=consumer, env=env)
    assert run_isolated(python, scanner_version, cwd=consumer, env=env).strip() == expected
    original_lock = lock.read_bytes()
    run([uv, "pip", "install", "--python", str(python), pytest_requirement], cwd=consumer, env=env)
    # Semgrep can delegate to pysemgrep by name. Keep that child in this
    # consumer's environment even when the checkout has a newer scanner.
    local_env = ChainMap({"PATH": str(scripts) + os.pathsep + env.get("PATH", "")}, env)
    run_consumer_suite(python, [str(suite)], cwd=consumer, env=local_env)
    assert lock.read_bytes() == original_lock


def check_update_bootstrap(consumer: Path, uv: str, just: Path, env: dict[str, str]) -> None:
    """Keep a native build out of update launchers until the checked final sync."""
    run([uv, "run", "--locked", "--no-sync", "research-repo-tools", "templates", "justfile", "--output", "justfile"], cwd=consumer, env=env)
    cargo = consumer / "Cargo.toml"
    cargo.write_text("[workspace]\nmembers=[]\n", encoding="utf-8", newline="\n")
    # Execute real uv, Just, and toolchain run. Replace only the inner Cargo
    # workload: this boundary check needs no Rust installation or registry.
    recorder = consumer / "record_cargo.py"
    recorder.write_text(
        "import json, pathlib, sys\n"
        'cargo = pathlib.Path("Cargo.toml")\n'
        'if sys.argv[1] == "upgrade": cargo.write_text(cargo.read_text() + "# upgraded\\n", newline="\\n")\n'
        'else: assert "# upgraded" in cargo.read_text()\n'
        'with pathlib.Path("cargo_calls.jsonl").open("a", newline="\\n") as stream: stream.write(json.dumps(sys.argv[1:]) + "\\n")\n',
        encoding="utf-8",
        newline="\n",
    )
    justfile = consumer / "justfile"
    justfile.write_text(justfile.read_text(encoding="utf-8").replace("-- cargo ", "-- python record_cargo.py "), encoding="utf-8", newline="\n")
    # The empty Cargo tool table must also be usable before the project builds.
    run([str(just), "update-cargo-tools"], cwd=consumer, env=env)
    result = subprocess.run([str(just), "update-dependencies"], cwd=consumer, env=env, capture_output=True, encoding="utf-8", timeout=TIMEOUT)
    calls = consumer / "cargo_calls.jsonl"
    assert calls.is_file(), result.stderr
    assert [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()] == [["upgrade", "--incompatible", "allow"], ["update"]]
    # The intentionally missing backend must be reached only by the final sync,
    # after both Cargo commands and the Python pin/lock updates have completed.
    assert result.returncode != 0, "the unavailable native backend unexpectedly built"
    assert "deps update-python --all-projects" in result.stderr, result.stderr
    assert "intentionally_missing_native_backend" in result.stderr, result.stderr


def check_git_calibration(consumer: Path, sdist: Path, suite: Path, uv: str, python: Path, env: dict[str, str], version: str, pytest_requirement: str) -> None:
    """Install the tested source from an exact Git commit through uv's normal consumer path."""
    supplier = consumer / "git supplier"
    with tarfile.open(sdist) as archive:
        archive.extractall(supplier, filter="data")
    (source,) = supplier.iterdir()
    for args in (
        ["init", "--quiet", "--template="],
        ["-c", "core.autocrlf=false", "add", "."],
        ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "calibration fixture"],
    ):
        run(["git", *args], cwd=source, env=env)
    commit = run(["git", "--no-pager", "rev-parse", "HEAD"], cwd=source, env=env).strip()
    project = consumer / "Git pinned study"
    project.mkdir()
    url = "https://github.com/example/calibration-fixture.git"
    (project / "pyproject.toml").write_bytes(
        (
            '[project]\nname="study"\nversion="1"\nrequires-python=">=3.15"\n'
            f'[dependency-groups]\ntooling=["research-repo-tools=={version}", "importlib-metadata==10.2.0"]\n[tool.uv.sources]\nresearch-repo-tools={{git="{url}", rev="{commit}"}}\n'
            '[tool.research-repo-tools.release]\npublished-dependencies=["research-repo-tools"]\n'
        ).encode()
    )
    git_env = dict(env)
    index = int(git_env.get("GIT_CONFIG_COUNT", "0"))
    git_env.update(
        {
            f"GIT_CONFIG_KEY_{index}": f"url.{source.resolve().as_uri()}.insteadOf",
            f"GIT_CONFIG_VALUE_{index}": url,
            "GIT_CONFIG_COUNT": str(index + 1),
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    run([uv, "lock", "--python", str(python)], cwd=project, env=git_env)
    run([uv, "sync", "--locked", "--only-group", "tooling", "--python", str(python)], cwd=project, env=git_env)
    installed = project / ".venv" / python.parent.name / python.name
    run_isolated(
        installed,
        [
            "-c",
            "from pathlib import Path\nfrom research_repo_tools.dependency_provenance import check_development_dependency\n"
            "before = check_development_dependency(Path.cwd())\nimport importlib_metadata\n"
            "assert before is not None and check_development_dependency(Path.cwd()) == before",
        ],
        cwd=project,
        env=env,
    )
    run([uv, "pip", "install", "--python", str(installed), pytest_requirement], cwd=project, env=env)
    run_consumer_suite(
        installed,
        [str(suite), "TestCalibration::test_trials_resume_and_offline_report"],
        cwd=project,
        env=ChainMap({"RRT_TEST_CALIBRATION_PROJECT": str(project), "RRT_TEST_CALIBRATION_COMMIT": commit}, env),
    )


def check(dist: Path, *, changelog_only: bool = False) -> None:
    """Install wheel and sdist into separate environments and verify the installed consumer commands."""
    if not __debug__:
        raise RuntimeError("installation checks require enabled Python assertions; remove -O or PYTHONOPTIMIZE")
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = metadata["project"]["version"]
    expected_just = next(item.removeprefix("rust-just==") for item in metadata["project"]["dependencies"] if item.startswith("rust-just=="))
    pytest_requirement = next(item for item in metadata["project"]["optional-dependencies"]["python-tools"] if item.startswith("pytest=="))
    validation_checkers = [next(item for item in metadata["dependency-groups"]["dev"] if isinstance(item, str) and item.startswith("zizmor=="))]
    wheel = dist / f"research_repo_tools-{version}-py3-none-any.whl"
    sdist = dist / f"research_repo_tools-{version}.tar.gz"
    artifacts = {path.name for path in dist.iterdir() if path.name.lower().endswith((".whl", ".tar.gz"))}
    if artifacts != {wheel.name, sdist.name}:
        raise ValueError(f"Expected only {wheel.name} and {sdist.name}; found {sorted(artifacts)}")
    for path in (wheel, sdist):
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"distribution must be a regular file: {path.name}")
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert "research_repo_tools/templates/cliff.toml" in names
        assert "research_repo_tools/toolchain_setup.py" in names
        assert "research_repo_tools/py.typed" in names
        assert not any("/compat/" in name or name.startswith("tests/") for name in names)
        assert sum(name.endswith("/LICENSE") for name in names) == 1
    with tarfile.open(sdist) as archive:
        names = archive.getnames()
        assert any(name.endswith("/tests/changelog/test_contract.py") for name in names)
        assert sum(name.endswith("/LICENSE") for name in names) == 1
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv must be installed to check distributions")
    if changelog_only and shutil.which("git-cliff") is None:
        raise RuntimeError("git-cliff must be installed for changelog-only distribution checks")
    # Keep network settings, but never let the caller redirect these
    # temporary consumers into another project, environment, or working directory.
    external_locations = {
        "CONDA_PREFIX",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONOPTIMIZE",
        "VIRTUAL_ENV",
        "UV_CONFIG_FILE",
        "UV_ENV_FILE",
        "UV_NO_CONFIG",
        "UV_PROJECT",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PYTHON",
        "UV_SYSTEM_PYTHON",
        "UV_WORKING_DIR",
        "UV_WORKING_DIRECTORY",
    }
    fixture_environment = runpy.run_path(str(ROOT / "tests/fixture_environment.py"))
    env = {key: value for key, value in fixture_environment["git_environment"]().items() if key not in external_locations}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONNOUSERSITE="1")
    env["RUSTUP_TOOLCHAIN"] = fixture_environment["rust_channel"]()
    if env.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1":
        print("Git-mutating consumer tests are skipped by RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS=1 (wheel and sdist).")
    with tempfile.TemporaryDirectory(prefix="research-repo-tools-installed-") as directory:
        temporary = Path(directory)

        # Each artifact gets an empty cache: neither the user's cache nor the
        # other artifact may supply missing offline fixture dependencies.
        def check_artifact(artifact: Path, env: dict[str, str]) -> None:
            name = "wheel" if artifact == wheel else "sdist"
            consumer = temporary / name
            consumer.mkdir()
            # Only the copied test tree is available to standalone fixture imports.
            tests = consumer / "consumer suites" / "tests"
            tests.mkdir(parents=True)
            # A single selected module must still discover the shared tests/conftest.py.
            (tests.parent / "pytest.ini").write_bytes(b"[pytest]\ncollect_imported_tests = false\nverbosity_subtests = 0\n")
            for support_file in ("__init__.py", "conftest.py", "fixture_environment.py"):
                shutil.copyfile(ROOT / "tests" / support_file, tests / support_file)
            shutil.copytree(ROOT / "tests/fixtures", tests / "fixtures", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copyfile(ROOT / "rust-toolchain.toml", tests.parent / "rust-toolchain.toml")
            environment = consumer / "environment"
            run([uv, "venv", "--python", "3.15", str(environment)], cwd=consumer, env=env)
            scripts = environment / ("Scripts" if os.name == "nt" else "bin")
            python = scripts / ("python.exe" if os.name == "nt" else "python")
            run([uv, "pip", "install", "--python", str(python), str(artifact)], cwd=consumer, env=env)
            local_env = ChainMap({"PATH": str(scripts) + os.pathsep + env.get("PATH", "")}, env)

            def copy_suite(relative: str) -> Path:
                source = ROOT / "tests" / relative
                target = tests / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read_bytes())
                return target

            if not changelog_only:
                smoke = consumer / "import smoke"
                smoke.mkdir()
                run_isolated(python, ["-c", BASE_SMOKE, str(ROOT)], cwd=smoke, env=local_env)
            run([uv, "pip", "install", "--python", str(python), pytest_requirement], cwd=consumer, env=env)
            if changelog_only:
                publishing_suite = copy_suite("releases/public_publishing_consumer.py")
                run_consumer_suite(
                    python,
                    [str(publishing_suite), "TestPublishingConsumer::test_installed_cli_generation_with_real_external_generator"],
                    cwd=consumer,
                    env=local_env,
                )
                print(f"PASS: installed {name} changelog CLI with real git-cliff")
                return
            if artifact == sdist and env.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") != "1":
                check_git_calibration(consumer, sdist, copy_suite("performance/public_calibration_consumer.py"), uv, python, env, version, pytest_requirement)
            import_suite = copy_suite("validation/public_import_consumer.py")
            run_consumer_suite(python, [str(import_suite)], cwd=consumer, env=local_env)
            notebook_suite = copy_suite("notebooks/public_notebook_consumer.py")
            run_consumer_suite(python, [str(notebook_suite), *NOTEBOOK_BASE_TESTS], cwd=consumer, env=local_env)
            # Run the same consumer suite against each installed artifact, using
            # the copied test tree and the package installed in this consumer.
            shutil.copytree(ROOT / "tests/dependencies/fixtures", tests / "dependencies/fixtures")
            for suite in (
                "notebooks/public_workflows_consumer.py",
                "utilities/public_api_consumer.py",
                "utilities/public_git_inspection_consumer.py",
                "cargo_examples/public_cargo_examples_consumer.py",
                "cargo_docs/public_cargo_docs_consumer.py",
                "performance/public_calibration_consumer.py",
                "performance/public_cargo_fingerprint_consumer.py",
                "performance/public_command_timing_consumer.py",
                "dependencies/public_actions_consumer.py",
                "dependencies/public_python_updates_consumer.py",
                "dependencies/public_dependency_recipes_consumer.py",
                "toolchain/public_owners_consumer.py",
                "utilities/public_just_consumer.py",
                "utilities/public_path_identity_consumer.py",
                "review/public_review_consumer.py",
                "releases/public_release_consumer.py",
                "releases/public_validation_consumer.py",
                "releases/public_dependency_provenance_consumer.py",
                "dependencies/public_sources_consumer.py",
                "dependencies/public_builds_consumer.py",
                "dependencies/public_runtime_policy_consumer.py",
                "toolchain/public_tooling_runtime_consumer.py",
                "changelog/public_dates_consumer.py",
                "releases/public_receipts_consumer.py",
                "releases/public_evidence_consumer.py",
                "performance/public_host_consumer.py",
                "releases/public_reuse_consumer.py",
                "releases/public_publishing_consumer.py",
                "performance/public_preparation_consumer.py",
                "performance/public_report_inventory_consumer.py",
                "performance/public_performance_consumer.py",
                "performance/public_workflows_consumer.py",
                "performance/public_release_target_consumer.py",
                "releases/public_workflow_consumer.py",
                "releases/public_registry_workflow_consumer.py",
                "performance/public_complete_consumer.py",
                "performance/public_rendering_consumer.py",
                "performance/public_acquisition_consumer.py",
            ):
                run_consumer_suite(python, [str(copy_suite(suite))], cwd=consumer, env=local_env)
            acquisition_suite = copy_suite("performance/public_suite_acquisition_consumer.py")
            for test_class in ACQUISITION_TEST_CLASSES:
                run_consumer_suite(python, [str(acquisition_suite), test_class], cwd=consumer, env=local_env)
            for suite in (
                "performance/public_criterion_consumer.py",
                "performance/public_suites_consumer.py",
                "publication/public_publication_consumer.py",
                "security/public_security_consumer.py",
                "security/public_sarif_consumer.py",
                "semgrep/public_scan_consumer.py",
                "semgrep/public_semgrep_tool_consumer.py",
            ):
                run_consumer_suite(python, [str(copy_suite(suite))], cwd=consumer, env=local_env)
            # Exercise a real locked update using the installed wheel or sdist.
            installed_constraints = run_isolated(
                python,
                ["-c", "import json; from research_repo_tools.semgrep_tool import constraints; print(json.dumps(constraints()))"],
                cwd=consumer,
                env=local_env,
            )
            check_semgrep_update(
                consumer / "scanner consumer",
                artifact,
                version,
                uv,
                env,
                json.loads(installed_constraints),
                copy_suite("semgrep/public_native_semgrep_consumer.py"),
                pytest_requirement,
            )
            for suite in (
                "toolchain/public_toolchain_consumer.py",
                "toolchain/public_selected_tools_consumer.py",
                "validation/public_text_consumer.py",
                "papers/public_native_consumer.py",
            ):
                run_consumer_suite(python, [str(copy_suite(suite))], cwd=consumer, env=local_env)
            # Date/discovery APIs work in base installs; PDF operations fail
            # clearly until the opt-in extra from the same distribution resolves.
            paper_suite = copy_suite("papers/public_paper_consumer.py")
            run_consumer_suite(python, [str(paper_suite), *PAPER_BASE_TESTS], cwd=consumer, env=local_env)
            run([uv, "pip", "install", "--python", str(python), f"{artifact}[papers]"], cwd=consumer, env=env)
            run_consumer_suite(python, [str(paper_suite), *PAPER_EXTRA_TESTS], cwd=consumer, env=local_env)
            command = scripts / ("research-repo-tools.exe" if os.name == "nt" else "research-repo-tools")
            assert run([str(command), "--version"], cwd=consumer, env=local_env).strip() == version
            help_text = run([str(command), "--help"], cwd=consumer, env=local_env)
            assert "changelog" in help_text
            assert "setup" in help_text
            just = scripts / ("just.exe" if os.name == "nt" else "just")
            assert run([str(just), "--version"], cwd=consumer, env=local_env).strip() == f"just {expected_just}"
            # Exercise the installed recipe template after a default sync that
            # excludes tooling. Recipes must explicitly restore their own group.
            recipe_consumer = consumer / "recipe consumer"
            recipe_consumer.mkdir()
            uv_version = run([uv, "--version"], cwd=consumer, env=local_env).split()[1]
            notebook_group = "notebook" if artifact == wheel else "analysis"
            (recipe_consumer / "pyproject.toml").write_text(
                '[project]\nname="recipe-consumer"\nversion="0.1.0"\nrequires-python=">=3.15"\n'
                f'[dependency-groups]\ntooling=["research-repo-tools[python-tools]=={version}"]\ndev=[{{include-group="tooling"}}, {", ".join(map(json.dumps, validation_checkers))}]\n'
                f'{notebook_group}=["research-repo-tools[notebooks]=={version}"]\n'
                f'[tool.uv]\npackage=false\ndefault-groups=[]\nrequired-version="=={uv_version}"\n'
                f"[tool.uv.sources]\nresearch-repo-tools={{path={string_literal(str(artifact.resolve()))}}}\n"
                f'[tool.research-repo-tools.notebooks]\ngroup="{notebook_group}"\n',
                encoding="utf-8",
                newline="\n",
            )
            run([uv, "lock", "--python", str(python)], cwd=recipe_consumer, env=env)
            run([uv, "sync", "--locked", "--python", str(python)], cwd=recipe_consumer, env=env)
            recipe_cli = recipe_consumer / ".venv" / scripts.name / command.name
            assert not recipe_cli.exists(), "default sync unexpectedly installed the non-default tooling group"
            lock = (recipe_consumer / "uv.lock").read_bytes()
            run([str(command), "templates", "justfile", "--output", "justfile"], cwd=recipe_consumer, env=env)
            (recipe_consumer / "CHANGELOG.md").write_text("# Changelog\n\n## [0.1.0] - 2026-09-16\n\n- Recipe works.\n", encoding="utf-8", newline="\n")
            assert "release-notes" in run([str(just), "help"], cwd=recipe_consumer, env=local_env)
            assert run([str(just), "release-notes", "v0.1.0"], cwd=recipe_consumer, env=env).strip() == "- Recipe works."
            assert recipe_cli.is_file(), "recipe did not install its declared tooling group"
            assert (recipe_consumer / "uv.lock").read_bytes() == lock, "recipe changed the lockfile"
            (recipe_consumer / ".python-version").write_text("3.15\n", encoding="utf-8", newline="\n")
            # Install the extra from this same distribution, exercise locked sync
            # and a real project kernel without touching the user's kernels.
            run([str(just), "notebook-sync"], cwd=recipe_consumer, env=env)
            recipe_python = recipe_consumer / ".venv" / scripts.name / python.name
            run_consumer_suite(recipe_python, [str(notebook_suite), *NOTEBOOK_EXTRA_TESTS], cwd=recipe_consumer, env=env)
            testing_suite = copy_suite("notebooks/public_testing_consumer.py")
            run_consumer_suite(recipe_python, [str(testing_suite)], cwd=recipe_consumer, env=env)
            validation_suite = copy_suite("validation/public_validation_consumer.py")
            validation_env = ChainMap({"PATH": str(recipe_python.parent) + os.pathsep + env.get("PATH", "")}, env)
            run_consumer_suite(recipe_python, [str(validation_suite)], cwd=recipe_consumer, env=validation_env)
            tools_suite = copy_suite("validation/public_python_tools_consumer.py")
            registry = consumer / "registry"
            registry.mkdir()
            if artifact == wheel:
                shutil.copyfile(artifact, registry / artifact.name)
            else:
                # A published wheel at the same version can outrank a local sdist
                # in find-links. Rebuild this tested sdist into a registry wheel
                # so adoption must exercise the candidate rather than PyPI code.
                run([uv, "build", "--wheel", "--out-dir", str(registry), str(artifact)], cwd=consumer, env=env)
            profile_env = validation_env.new_child(
                {
                    "RESEARCH_REPO_TOOLS_HOME": str(consumer / "profile tools"),
                    "RRT_TEST_REGISTRY": str(registry),
                    "UV_PYTHON_INSTALL_DIR": str(consumer / "profile python"),
                }
            )
            run_consumer_suite(recipe_python, [str(tools_suite)], cwd=recipe_consumer, env=profile_env)
            copy_suite("toolchain/adoption_support.py")
            minimum_suite = copy_suite("toolchain/public_python_minimum_consumer.py")
            run_consumer_suite(python, [str(minimum_suite)], cwd=consumer, env=profile_env.new_child({"RRT_TEST_NOTEBOOK_PYTHON": str(recipe_python)}))
            notebook = recipe_consumer / "notebooks" / "smoke.ipynb"
            notebook.parent.mkdir()
            notebook.write_text(
                json.dumps(
                    {
                        "nbformat": 4,
                        "nbformat_minor": 5,
                        "metadata": {},
                        "cells": [
                            {
                                "cell_type": "code",
                                "id": "smoke",
                                "metadata": {},
                                "source": 'print("installed notebook works")',
                                "outputs": [],
                                "execution_count": None,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
                newline="\n",
            )
            original_notebook = notebook.read_bytes()
            inventory = json.loads(run([str(just), "notebook-inspect", "notebooks/smoke.ipynb", "--json", "--no-preview"], cwd=recipe_consumer, env=env))
            assert inventory["schema"] == 1 and len(inventory["notebooks"][0]["cells"]) == 1
            run([str(just), "notebook-advise", "notebooks/smoke.ipynb", "--strict"], cwd=recipe_consumer, env=env)
            run([str(just), "notebook-check", "notebooks/smoke.ipynb"], cwd=recipe_consumer, env=env)
            run([str(just), "notebook-clear", "notebooks/smoke.ipynb"], cwd=recipe_consumer, env=env)
            run([str(just), "notebook-lint", "notebooks/smoke.ipynb"], cwd=recipe_consumer, env=env)
            run([str(just), "notebook-execute", "notebooks/smoke.ipynb"], cwd=recipe_consumer, env=env)
            report = json.loads((recipe_consumer / "target/notebooks/notebooks/smoke.report.json").read_text(encoding="utf-8"))
            assert report["status"] == "passed", report
            assert notebook.read_bytes() == original_notebook
            assert (recipe_consumer / "uv.lock").read_bytes() == lock
            assert (recipe_consumer / ".venv/share/jupyter/kernels/research-repo-tools/kernel.json").is_file()
            # A representative public fixture integration borrows this already
            # synchronized environment and complete consumer lock unchanged.
            run_isolated(
                recipe_python,
                [
                    "-c",
                    "import sys; from pathlib import Path; "
                    "from research_repo_tools.notebook_testing import isolated_project\n"
                    "with isolated_project(Path.cwd(), [Path('notebooks/smoke.ipynb')], "
                    "parent=Path.cwd().parent, environment=Path(sys.prefix)) as project:\n"
                    "    result = project.execute(Path('notebooks/smoke.ipynb'))\n"
                    "    assert result.returncode == 0, result.report\n"
                    "    assert result.report_path.is_file() and result.notebook_path.is_file()\n",
                ],
                cwd=recipe_consumer,
                env=env,
            )
            # A real locked tooling group must start before the consumer's native
            # build backend exists. A full installation of this project would fail.
            setup_consumer = consumer / "setup consumer"
            setup_consumer.mkdir()
            (setup_consumer / ".python-version").write_text("3.15\n", encoding="utf-8", newline="\n")
            (setup_consumer / "pyproject.toml").write_text(
                '[project]\nname="setup-consumer"\nversion="0.1.0"\nrequires-python=">=3.15"\n'
                '[build-system]\nrequires=[]\nbuild-backend="intentionally_missing_native_backend"\n'
                f'[dependency-groups]\ntooling=["research-repo-tools=={version}"]\ndev=[{{include-group="tooling"}}]\n'
                f'[tool.uv]\nrequired-version="=={uv_version}"\ndefault-groups=[]\ncache-keys=[{{file="pyproject.toml"}}, {{file="Cargo.toml"}}]\n'
                f"[tool.uv.sources]\nresearch-repo-tools={{path={string_literal(str(artifact.resolve()))}}}\n",
                encoding="utf-8",
                newline="\n",
            )
            # The artifact path is an isolated pre-publication test fixture only.
            setup_env = {key: value for key, value in local_env.items() if key != "VIRTUAL_ENV"}
            run([uv, "lock", "--python", str(python)], cwd=setup_consumer, env=setup_env)
            setup = [uv, "run", "--locked", "--only-group", "tooling", "research-repo-tools", "setup"]
            assert "setup" in run([*setup, "--help"], cwd=setup_consumer, env=setup_env)
            # Exercise the installed command's prerequisite failure without
            # installing user tools or modifying shell startup files.
            setup_scripts = setup_consumer / ".venv" / scripts.name
            prerequisite_env = ChainMap({"PATH": str(setup_scripts)}, setup_env)
            result = subprocess.run(setup, cwd=setup_consumer, env=prerequisite_env, capture_output=True, encoding="utf-8", timeout=TIMEOUT)
            assert result.returncode == 1, result.stderr
            assert "must be installed and available on PATH" in result.stderr, result.stderr
            assert not (setup_consumer / "scripts").exists()
            check_update_bootstrap(setup_consumer, uv, just, setup_env)
            update_consumer = consumer / "update consumer"
            check_python_update(update_consumer, artifact, registry / wheel.name, version, uv, just, env)
            run_consumer_suite(
                python,
                [
                    str(copy_suite("dependencies/public_builds_consumer.py")),
                    "TestSourceBuilds::test_two_python_projects_use_independent_locks_environments_and_receipts",
                ],
                cwd=consumer,
                env=local_env.new_child({"RRT_TEST_NESTED_PYTHON_STORE": str(update_consumer / "managed Python")}),
            )
            print(f"PASS: installed {name} outside checkout; bundled just")

        check_artifacts((wheel, sdist), check_artifact, temporary, env)


def main() -> int:
    """Run the requested full or changelog-only distribution installation check."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    parser.add_argument("--changelog-only", action="store_true", help="require git-cliff and run only installed CLI generation against both distributions")
    args = parser.parse_args()
    try:
        check(args.dist.resolve(), changelog_only=args.changelog_only)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ExceptionGroup) as error:
        # This checker can run before the project itself has been installed.
        console_text = runpy.run_path(str(ROOT / "src/research_repo_tools/_console.py"))["console_text"]
        for failure in command_failures(error):
            for output, stream in ((failure.stdout, sys.stdout), (failure.stderr, sys.stderr)):
                if output not in (None, "", b""):
                    message = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else output
                    stream.write(console_text(message, stream))
                    stream.flush()
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
