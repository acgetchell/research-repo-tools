"""Reject stale or incomplete publication inputs before installation begins."""

import io
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from importlib.metadata import version
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from research_repo_tools import _python_probe
from tests.doubles import Recorder, returns
from tests.fixture_environment import uv_environment
from tests.fixtures import FIXTURES, deny_scan, load_script

pytest_plugins = ("pytester",)
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def install_checker():
    return load_script(ROOT / "scripts/check_install.py")


def test_install_manifest_preserves_native_path_characters(install_checker):
    paths = [r"C:\Research 📈\wheel file.whl", 'quoted "name"\twith DEL\x7f']
    manifest = f"artifact = {install_checker.string_literal(paths[0])}\ninputs = {install_checker.string_array(paths)}\n"
    assert tomllib.loads(manifest) == {"artifact": paths[0], "inputs": paths}


def test_consumer_inventory_distinguishes_same_named_suites_and_ignores_support_files(tmp_path, install_checker):
    completed = {"releases/public_validation_consumer.py"}
    missing = "validation/public_validation_consumer.py"
    for name in (*completed, missing, "support.py"):
        module = tmp_path / name
        module.parent.mkdir(exist_ok=True)
        module.touch()
    with pytest.raises(ValueError, match="installed consumer suite inventory differs") as rejected:
        install_checker.verify_consumer_inventory(tmp_path, completed)
    assert missing in str(rejected.value)
    install_checker.verify_consumer_inventory(tmp_path, completed | {missing})


def test_consumer_inventory_rejects_a_partial_scan(tmp_path, install_checker):
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "public_missing_consumer.py").touch()
    with deny_scan(blocked), pytest.raises(PermissionError, match="denied inventory"):
        install_checker.verify_consumer_inventory(tmp_path, set())


def collected_selections(pytester: pytest.Pytester, suite: str) -> set[str]:
    """Return the top-level selectors for tests pytest actually collected."""
    module = pytester.getmodulecol(ROOT / "tests" / suite, configargs=["--disable-plugin-autoload", "-p", "no:cacheprovider"])
    return {node.name.partition("[")[0] for node in module.collect() if pytester.genitems([node])}


@pytest.mark.parametrize(
    ("suite", "prefix", "base_classes"),
    [
        ("notebooks/public_notebook_consumer.py", "NOTEBOOK", ("TestInspection",)),
        ("papers/public_paper_consumer.py", "PAPER", ("TestDates", "TestMissingExtra")),
    ],
)
def test_optional_consumer_selections_cover_each_test_once(install_checker, pytester, suite: str, prefix: str, base_classes: tuple[str, ...]) -> None:
    base = getattr(install_checker, f"{prefix}_BASE_TESTS")
    extra = getattr(install_checker, f"{prefix}_EXTRA_TESTS")
    assert base == base_classes, "base-install contracts must run before optional dependencies are installed"
    assert Counter((*base, *extra)) == Counter(collected_selections(pytester, suite))


def test_installed_acquisition_selections_cover_each_test_once(install_checker, pytester) -> None:
    selectors = collected_selections(pytester, "performance/public_suite_acquisition_consumer.py")
    assert Counter(install_checker.ACQUISITION_TEST_CLASSES) == Counter(selectors)


@pytest.mark.parametrize(
    ("entry", "effect", "diagnostic"),
    [
        ("__init__", "none", None),
        ("omitted", None, "AssertionError: installed distribution is missing modules: ['omitted.py']"),
        ("__init__", "deny", "PermissionError: blocked source scan"),
        ("__init__", "create", "AssertionError: imports changed consumer files"),
        ("handler", "replace", "AssertionError: imports changed consumer files"),
        ("__init__", "network", "AssertionError: imports attempted network access: ['socket.getaddrinfo']"),
    ],
)
def test_install_import_probe_checks_module_inventory_and_side_effects(tmp_path: Path, install_checker, entry, effect, diagnostic) -> None:
    site = tmp_path / "candidate site"
    package = site / "research_repo_tools"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    source = tmp_path / "src/research_repo_tools"
    source.mkdir(parents=True)
    (source / "__init__.py").touch()
    (source / f"{entry}.py").touch()
    if effect is not None:
        (package / f"{entry}.py").write_bytes((FIXTURES / "install_effect.py").read_bytes())
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    args = _python_probe.isolated_args(str(FIXTURES / "consumer_environment.py"), "imports", install_checker.INSTALL_PROBE, str(tmp_path), str(site))
    result = subprocess.run(
        [sys.executable, *args],
        cwd=consumer,
        env={**os.environ, "INSTALL_FIXTURE_EFFECT": effect or "none", "INSTALL_FIXTURE_SOURCE": str(source)},
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.stdout == ""
    if diagnostic is None:
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
    else:
        assert result.returncode == 1
        assert diagnostic in result.stderr


def test_install_probe_preserves_an_existing_readme(tmp_path: Path, install_checker) -> None:
    readme = tmp_path / "README.md"
    original = b"# Existing consumer\r\n\xfe\n"
    readme.write_bytes(original)
    with pytest.raises(subprocess.CalledProcessError) as failure:
        install_checker.run([sys.executable, *install_checker.probe_command("base", str(ROOT))], cwd=tmp_path, env=os.environ)
    assert readme.read_bytes() == original
    assert set(tmp_path.iterdir()) == {readme}
    assert "requires an empty working directory" in failure.value.stderr


def test_probe_versions_use_the_selected_interpreter_directly_and_through_uv(tmp_path: Path, install_checker) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    env = uv_environment(tmp_path / "uv-cache")
    env.update(PYTHONHOME=str(tmp_path / "absent interpreter"), UV_OFFLINE="1")
    install_checker.check_versions([sys.executable], {}, cwd=tmp_path, env=env, python=sys.version_info[:3])
    command = [uv, "run", "--no-project", "--python", sys.executable, "python"]
    packages = {name: version(name) for name in ("pytest", "pluggy")}
    install_checker.check_versions(command, packages, cwd=tmp_path, env=env, python=sys.version_info[:3])


def test_probes_reject_extra_arguments_before_running_checks(tmp_path: Path, install_checker) -> None:
    extra = "unexpected argument 分析"
    for args in (install_checker.probe_command("constraints", extra), _python_probe.command("ipykernel", extra)):
        with pytest.raises(subprocess.CalledProcessError) as failure:
            install_checker.run([sys.executable, *args], cwd=tmp_path, env=os.environ)
        assert failure.value.returncode == 1
        assert failure.value.stdout == ""
        assert "Invalid" in failure.value.stderr and "probe arguments" in failure.value.stderr


@pytest.mark.parametrize("utf8_setting", ["0", "1"])
def test_isolated_consumers_use_utf8_transport(tmp_path: Path, install_checker, utf8_setting: str) -> None:
    env = {
        **os.environ,
        "PYTHONHOME": str(tmp_path / "absent interpreter"),
        "PYTHONPATH": str(tmp_path),
        "PYTHONUTF8": utf8_setting,
        "PYTHONIOENCODING": "cp1252:strict",
        "PYTHONDONTWRITEBYTECODE": "0",
    }
    assert install_checker.run_isolated(Path(sys.executable), [str(FIXTURES / "consumer_environment.py"), "streams"], cwd=tmp_path, env=env) == "分析 café\n"


def test_consumer_suite_outlasting_command_budget_completes_with_live_output(tmp_path: Path, install_checker, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """Model the healthy 328-second Windows suite without waiting five minutes."""
    command = [str(sys.executable), "--version"]
    suite = tmp_path / "consumer café.py"
    env = {"PYTHONUTF8": "0"}
    calls = []

    def healthy_process(command, **kwargs):
        calls.append((command, kwargs))
        if kwargs["timeout"] < 328:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(install_checker.subprocess, "run", healthy_process)
    ticks = iter((0.0, 328.0))
    monkeypatch.setattr(install_checker, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        install_checker.run(command, cwd=tmp_path, env=env)
    assert raised.value.timeout == 300
    install_checker.run_consumer_suite(Path(sys.executable), [str(suite), "TestTransport"], cwd=tmp_path, env=env)
    actual, settings = calls[-1]
    assert actual == [
        str(sys.executable),
        "-I",
        "-B",
        "-X",
        "utf8",
        "-u",
        "-m",
        "pytest",
        "--disable-plugin-autoload",
        "-p",
        "no:cacheprovider",
        "-vs",
        f"{suite}::TestTransport",
    ]
    assert settings["timeout"] == 900
    assert settings["capture_output"] is False
    assert settings["check"] is True
    assert settings["cwd"] == tmp_path
    assert settings["env"] == env
    output = capsys.readouterr()
    assert "consumer café.py TestTransport (timeout 900s)" in output.out
    assert "consumer café.py TestTransport (328.00s)" in output.out
    assert output.err == ""


def test_consumer_suite_hang_remains_bounded_and_reports_elapsed_time(tmp_path: Path, install_checker, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    def hung_process(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(install_checker.subprocess, "run", hung_process)
    ticks = iter((0.0, 900.0))
    monkeypatch.setattr(install_checker, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        install_checker.run_consumer_suite(Path(sys.executable), [str(tmp_path / "hung.py")], cwd=tmp_path, env={})
    assert raised.value.timeout == 900
    assert "hung.py (900.00s)" in capsys.readouterr().out


def test_consumer_suite_streams_verbose_utf8_stdout_and_stderr(tmp_path: Path, install_checker, capfd) -> None:
    suite = tmp_path / "consumer café.py"
    shutil.copyfile(FIXTURES / "consumer_environment.py", suite)
    env = {
        **os.environ,
        "PYTHONUTF8": "0",
        "PYTHONIOENCODING": "cp1252:strict",
        "PYTHONDONTWRITEBYTECODE": "0",
        "PYTEST_ADDOPTS": "-k unrelated_outer_selection",
    }
    install_checker.run_consumer_suite(Path(sys.executable), [str(suite), "TestTransport"], cwd=tmp_path, env=env)
    output = capfd.readouterr()
    assert "RUN:" in output.out and "END:" in output.out
    assert "分析 café stdout" in output.out
    assert "分析 café stderr" in output.err
    assert "test_utf8" in output.out and "1 passed" in output.out
    assert not (tmp_path / "__pycache__").exists()


@pytest.mark.parametrize("failure", ["timeout", "nonzero"])
@pytest.mark.parametrize("transport", ["text", "bytes", "empty"])
def test_install_failure_preserves_partial_output_and_original_error(
    install_checker, monkeypatch: pytest.MonkeyPatch, capsys, failure: str, transport: str
) -> None:
    stdout, stderr = {
        "text": ("suite progress café\n", "failing test café\n"),
        "bytes": (b"suite progress caf\xc3\xa9\r\n", b"partial UTF-8 \xe5\x88"),
        "empty": (None, None),
    }[transport]
    error = (
        subprocess.TimeoutExpired(["consumer"], 900, output=stdout, stderr=stderr)
        if failure == "timeout"
        else subprocess.CalledProcessError(23, ["consumer"], output=stdout, stderr=stderr)
    )

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(install_checker, "check", fail)
    monkeypatch.setattr(sys, "argv", ["check_install.py"])
    with pytest.raises(type(error)) as raised:
        install_checker.main()
    assert raised.value is error
    output = capsys.readouterr()
    expected_stdout, expected_stderr = {
        "text": ("suite progress café\n", "failing test café\n"),
        "bytes": ("suite progress café\r\n", "partial UTF-8 �"),
        "empty": ("", ""),
    }[transport]
    assert output.out == expected_stdout
    assert output.err == expected_stderr


def test_install_failure_survives_strict_console_encoding(install_checker, monkeypatch):
    failure = subprocess.CalledProcessError(23, ["installer"], output="résultat\n", stderr="分析\n".encode())

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(install_checker, "check", fail)
    monkeypatch.setattr(sys, "argv", ["check_install.py"])
    out, err = io.BytesIO(), io.BytesIO()
    with io.TextIOWrapper(out, encoding="ascii", newline="\n") as stdout, io.TextIOWrapper(err, encoding="cp1252", newline="\n") as stderr:
        with redirect_stdout(stdout), redirect_stderr(stderr), pytest.raises(subprocess.CalledProcessError) as raised:
            install_checker.main()
        assert raised.value is failure
        assert out.getvalue() == b"r\\xe9sultat\n"
        assert err.getvalue() == b"\\u5206\\u6790\n"


@pytest.mark.parametrize("inventory", ["empty", "wheel-only", "sdist-only", "stale-wheel", "stale-sdist", "wrong-case", "uppercase-extra"])
def test_install_check_rejects_unexpected_distribution_set(tmp_path: Path, inventory: str) -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    wheel = f"research_repo_tools-{version}-py3-none-any.whl"
    sdist = f"research_repo_tools-{version}.tar.gz"
    names = {
        "empty": [],
        "wheel-only": [wheel],
        "sdist-only": [sdist],
        "stale-wheel": [wheel, sdist, "research_repo_tools-0.0.0-py3-none-any.whl"],
        "stale-sdist": [wheel, sdist, "research_repo_tools-0.0.0.tar.gz"],
        "wrong-case": [wheel.upper(), sdist],
        "uppercase-extra": [wheel, sdist, "stale.WHL"],
    }[inventory]
    for name in names:
        (tmp_path / name).touch()
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/check_install.py"), "--dist", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode != 0
    assert f"Expected only {wheel} and {sdist}" in result.stderr
    assert "BadZipFile" not in result.stderr
    assert "PASS:" not in result.stdout


@pytest.mark.parametrize("checker", ["check_install.py", "check_setup.py"])
def test_optimized_python_cannot_silently_skip_validation(tmp_path, checker):
    """Reject an optimized interpreter before opening artifacts or installing tools."""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-O", str(ROOT / "scripts" / checker)],
        cwd=tmp_path,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode != 0
    assert b"require enabled Python assertions" in result.stderr
    assert b"RUN ARTIFACT" not in result.stdout and b"Running:" not in result.stdout


@pytest.fixture
def distribution_inventory(tmp_path: Path) -> Path:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    with zipfile.ZipFile(tmp_path / f"research_repo_tools-{version}-py3-none-any.whl", "w") as archive:
        for name in ("templates/cliff.toml", "toolchain_setup.py", "py.typed", "LICENSE"):
            archive.writestr(f"research_repo_tools/{name}", "")
    with tarfile.open(tmp_path / f"research_repo_tools-{version}.tar.gz", "w:gz") as archive:
        for name in ("tests/changelog/test_contract.py", "LICENSE"):
            archive.addfile(tarfile.TarInfo(f"research_repo_tools-{version}/{name}"))
    return tmp_path


def test_changelog_only_requires_external_generator_before_installing(distribution_inventory: Path, monkeypatch: pytest.MonkeyPatch, install_checker) -> None:
    monkeypatch.setattr(install_checker.shutil, "which", lambda program: "uv" if program == "uv" else None)
    with pytest.raises(RuntimeError, match="git-cliff must be installed"):
        install_checker.check(distribution_inventory, changelog_only=True)


def test_changelog_only_runs_one_installed_generation_contract_per_artifact(
    distribution_inventory: Path, monkeypatch: pytest.MonkeyPatch, install_checker, capsys
) -> None:
    monkeypatch.setattr(install_checker.shutil, "which", lambda program: program)
    monkeypatch.setattr(install_checker, "run", lambda *args, **kwargs: "")
    calls = []

    def record_suite(python, args, **kwargs):
        copied_tests = Path(args[0]).parents[1]
        for helper in ("conftest.py", "doubles.py", "fixture_environment.py"):
            assert (copied_tests / helper).read_bytes() == (ROOT / "tests" / helper).read_bytes()
        calls.append((python, args))

    monkeypatch.setattr(install_checker, "run_consumer_suite", record_suite)
    install_checker.check(distribution_inventory, changelog_only=True)
    assert len(calls) == 2
    assert {python.parent.parent.parent.name for python, _ in calls} == {"wheel", "sdist"}
    for _, args in calls:
        assert Path(args[0]).name == "public_publishing_consumer.py"
        assert args[1:] == ["TestPublishingConsumer::test_installed_cli_generation_with_real_external_generator"]
    output = capsys.readouterr().out.splitlines()
    for artifact in ("wheel", "sdist"):
        assert f"PASS: installed {artifact} changelog CLI with real git-cliff" in output


@pytest.mark.parametrize("disabled", [False, True], ids=["default", "skip-git"])
def test_sdist_git_calibration_honors_mutation_control(distribution_inventory, install_checker, monkeypatch, disabled):
    """Stop at the first ordinary suite and observe Git selection without running any commands."""
    control = "RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS"
    if disabled:
        monkeypatch.setenv(control, "1")
    else:
        monkeypatch.delenv(control, raising=False)
    monkeypatch.setattr(install_checker.shutil, "which", lambda program: program)
    revision = "a" * 40
    run = Recorder(returns(revision + "\n"))
    calibrations = []

    class ReachedImports(Exception):
        pass

    def observe(python, arguments, *, cwd, env):
        if Path(arguments[0]).name == "public_import_consumer.py":
            raise ReachedImports(cwd.name)
        project = tomllib.loads((cwd / "pyproject.toml").read_text(encoding="utf-8"))
        assert project["tool"]["uv"]["sources"]["research-repo-tools"]["rev"] == env["RRT_TEST_CALIBRATION_COMMIT"] == revision
        calibrations.append(cwd.parent.name)

    monkeypatch.setattr(install_checker, "run", run)
    monkeypatch.setattr(install_checker, "run_consumer_suite", observe)
    with pytest.raises(ExceptionGroup) as stopped:
        install_checker.check(distribution_inventory)
    assert all(isinstance(exc, ReachedImports) for exc in stopped.value.exceptions)
    assert sorted(map(str, stopped.value.exceptions)) == ["sdist", "wheel"]
    assert calibrations == ([] if disabled else ["sdist"])
    git = [call for call in run.calls if Path(call.args[0][0]).stem.casefold() == "git"]
    assert {call.kwargs["cwd"].parent.parent.name for call in git} == set(calibrations)
    for call in git:
        assert "commit.gpgsign=false" in call.args[0]
        assert call.kwargs["env"]["GIT_CONFIG_GLOBAL"] == os.devnull


def test_artifact_checks_overlap_with_separate_empty_caches_and_environments(
    distribution_inventory: Path, monkeypatch: pytest.MonkeyPatch, install_checker
) -> None:
    monkeypatch.setattr(install_checker.shutil, "which", lambda program: program)
    monkeypatch.setattr(install_checker, "run", lambda *args, **kwargs: "")
    both_running = Barrier(2, timeout=10)
    observations = []

    def check_suite(python, arguments, *, cwd, env):
        cache = Path(env["UV_CACHE_DIR"])
        assert not cache.exists(), "each artifact must start without cached fixture dependencies"
        assert not cache.is_relative_to(cwd), "the cache must not enter consumer source inventories"
        cache.mkdir()
        payload = cwd.name.encode()
        (cache / "same-name.whl").write_bytes(payload)
        env["ARTIFACT_PROBE"] = cwd.name
        both_running.wait()
        assert (cache / "same-name.whl").read_bytes() == payload
        assert env["ARTIFACT_PROBE"] == cwd.name
        observations.append((cwd, cache))

    monkeypatch.setattr(install_checker, "run_consumer_suite", check_suite)
    install_checker.check(distribution_inventory, changelog_only=True)
    assert {cwd.name for cwd, _ in observations} == {"wheel", "sdist"}
    assert len({cache for _, cache in observations}) == 2
    assert all(not path.exists() for pair in observations for path in pair), "cleanup must follow both checks"
    assert "ARTIFACT_PROBE" not in os.environ


def test_failed_artifact_does_not_cancel_the_other_or_clean_up_early(tmp_path: Path, install_checker) -> None:
    wheel, sdist = tmp_path / "fixture.whl", tmp_path / "fixture.tar.gz"
    failure = subprocess.CalledProcessError(7, ["wheel probe"], output=b"wheel progress\r\n")
    wheel_failed, sdist_finished = Event(), Event()
    original_env = {"UV_CACHE_DIR": str(tmp_path / "warm cache"), "preserved": "yes"}

    def check_artifact(artifact, env):
        if artifact == wheel:
            wheel_failed.set()
            raise failure
        assert wheel_failed.wait(10)
        assert tmp_path.is_dir()
        assert env["preserved"] == "yes"
        Path(env["UV_CACHE_DIR"]).mkdir()
        sdist_finished.set()

    with pytest.raises(subprocess.CalledProcessError) as raised:
        install_checker.check_artifacts((wheel, sdist), check_artifact, tmp_path, original_env)
    assert raised.value is failure
    assert sdist_finished.is_set()
    assert failure.__notes__ == ["Installed artifact: fixture.whl"]
    assert original_env == {"UV_CACHE_DIR": str(tmp_path / "warm cache"), "preserved": "yes"}


def test_both_artifact_failures_retain_their_captured_diagnostics(tmp_path: Path, install_checker, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    wheel, sdist = tmp_path / "fixture.whl", tmp_path / "fixture.tar.gz"
    failures = (
        subprocess.CalledProcessError(7, ["wheel probe"], output=b"wheel caf\xc3\xa9\r\n", stderr="wheel error\n"),
        subprocess.TimeoutExpired(["sdist probe"], 900, output="sdist progress\n", stderr=b"partial \xe5\x88"),
    )
    both_running = Barrier(2, timeout=10)

    def check_artifact(artifact, env):
        both_running.wait()
        raise failures[0 if artifact == wheel else 1]

    def check(*args, **kwargs):
        install_checker.check_artifacts((wheel, sdist), check_artifact, tmp_path, {})

    monkeypatch.setattr(install_checker, "check", check)
    monkeypatch.setattr(sys, "argv", ["check_install.py"])
    with pytest.raises(ExceptionGroup) as raised:
        install_checker.main()
    assert raised.value.exceptions == failures
    assert [failure.__notes__ for failure in failures] == [["Installed artifact: fixture.whl"], ["Installed artifact: fixture.tar.gz"]]
    assert list(install_checker.command_failures(ExceptionGroup("nested", [raised.value, ValueError("other failure")]))) == list(failures)
    output = capsys.readouterr()
    assert output.out.endswith("wheel café\r\nsdist progress\n")
    for artifact in (wheel, sdist):
        assert f"RUN ARTIFACT: {artifact.name}" in output.out
        assert f"END ARTIFACT: {artifact.name}" in output.out
    assert output.err == "wheel error\npartial �"


def test_install_check_does_not_forward_external_project_locations(distribution_inventory: Path, monkeypatch: pytest.MonkeyPatch, install_checker) -> None:
    module = install_checker
    tmp_path = distribution_inventory
    # Intercept the first subprocess before it can create an environment or
    # honor inherited project-directory overrides.
    external = tmp_path / "external project"
    external.mkdir()
    sentinel = external / "uv.lock"
    sentinel.write_bytes(b"do not modify\n")
    selectors = (
        "CONDA_PREFIX",
        "UV_CONFIG_FILE",
        "UV_NO_CONFIG",
        "UV_PYTHON",
        "UV_SYSTEM_PYTHON",
        "UV_PROJECT",
        "UV_PROJECT_ENVIRONMENT",
        "UV_WORKING_DIR",
        "UV_WORKING_DIRECTORY",
        "UV_ENV_FILE",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
    )
    for name in selectors:
        monkeypatch.setenv(name, str(external))
    monkeypatch.setenv("UV_HTTP_TIMEOUT", "123")
    monkeypatch.setenv("PYTHONIOENCODING", "ascii")
    monkeypatch.setenv("PYTHONUTF8", "0")
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS", "1")
    monkeypatch.setattr(module.shutil, "which", lambda _: "uv")

    class CheckedEnvironment(Exception):
        pass

    def intercept(command: list[str], *, cwd: Path, env: dict[str, str]) -> str:
        assert command[:2] == ["uv", "venv"]
        assert not cwd.is_relative_to(external)
        assert not set(selectors).intersection(env)
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_TEMPLATE_DIR"] == ""
        assert env["GIT_CONFIG_KEY_0"] == "core.hooksPath"
        assert env["GIT_CONFIG_VALUE_0"] == os.devnull
        assert env["UV_HTTP_TIMEOUT"] == "123"
        assert env["PYTHONIOENCODING"] == "utf-8"
        assert env["PYTHONUTF8"] == "1"
        assert env["RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS"] == "1"
        raise CheckedEnvironment

    monkeypatch.setattr(module, "run", intercept)
    with pytest.raises(ExceptionGroup) as raised:
        module.check(tmp_path)
    assert len(raised.value.exceptions) == 2
    assert all(isinstance(error, CheckedEnvironment) for error in raised.value.exceptions)
    assert sentinel.read_bytes() == b"do not modify\n"
