"""Installed 3.15 discovery, selective lazy imports, and eager/frozen operation."""

import sys

import pytest


def isolated_discovery():
    from research_repo_tools import cli

    assert "research_repo_tools.config" not in sys.modules
    args = cli.parser().parse_args(["python", "check"])
    assert args.group == "python" and args.action == "check"
    for name in (
        "research_repo_tools.config",
        "research_repo_tools.measurement",
        "research_repo_tools.release_assets",
        "research_repo_tools.publication",
        "nbclient",
        "nbformat",
        "pypdf",
    ):
        assert name not in sys.modules


def isolated_eager():
    import types

    from research_repo_tools import cli

    # Frozen application bundlers can force explicitly imported names.
    assert isinstance(cli.config, types.ModuleType)
    assert callable(cli._write_stdout)
    args = cli.parser().parse_args(["performance", "measure", "plan.toml", "--allow-git-mutations", "--payload", "a", "--manifest", "b"])
    assert (args.group, args.action) == ("performance", "measure")


def isolated_missing_optional(tmp_path, monkeypatch, capsys):
    from research_repo_tools.cli import main

    (tmp_path / "paper.pdf").write_bytes(b"%PDF")
    monkeypatch.setitem(sys.modules, "pypdf", None)
    assert main(["--root", str(tmp_path), "papers", "check", "paper.pdf"]) == 1
    diagnostic = capsys.readouterr().err
    assert "research-repo-tools:" in diagnostic
    assert "research-repo-tools[papers]" in diagnostic
    assert "install the optional extra" in diagnostic
    assert "Traceback" not in diagnostic


def isolated_annotations():
    from typing import get_type_hints

    from research_repo_tools import changelog, cli, performance, performance_workflows
    from research_repo_tools.config import Config

    functions = ((changelog.generate, "config"), (cli.run, "settings"), (performance.run, "settings"), (performance_workflows.run, "settings"))
    for function, parameter in functions:
        assert get_type_hints(function)[parameter] is Config, function


def isolated_signatures():
    import importlib
    import inspect

    names = {
        "archive_changelog": ("group_by_minor", "plan_archives"),
        "common_measurement": ("validate_run_policy",),
        "complete_runs": ("validate_run_evidence",),
        "coverage": ("coverage_entries", "filter_entries"),
        "measurement": ("load_measurement", "measure_pair"),
        "notebooks": ("Notebook", "generated_state", "clear_node", "serialize"),
        "release_metadata": ("main",),
        "release_publishing": ("check_metadata", "check_reviewed_release", "publish_reviewed_release", "verify_publication"),
    }
    for name, functions in names.items():
        module = importlib.import_module("research_repo_tools." + name)
        for function in functions:
            assert inspect.signature(getattr(module, function)).parameters, function
    assert "nbformat" not in sys.modules and "pypdf" not in sys.modules


class TestImports:
    def test_cross_module_annotations_resolve_to_package_types(self, subtests) -> None:
        from typing import get_type_hints

        from research_repo_tools import common_measurement, complete_runs, dependency_artifacts, measurement, release_publishing
        from research_repo_tools.config import Config
        from research_repo_tools.dependency_graphs import DependencyGraph
        from research_repo_tools.scheduled_runs import ScheduledRun
        from research_repo_tools.suite_measurement import SuiteMeasurementPlan
        from research_repo_tools.suite_runs import SuiteRun

        plans = measurement.MeasurementConfig | common_measurement.CompleteMeasurementPlan | SuiteMeasurementPlan
        runs = complete_runs.CompleteRun | SuiteRun | ScheduledRun
        for function, parameter, expected in (
            (measurement.load_measurement, "return", plans),
            (measurement.measure_pair, "configuration", plans),
            (common_measurement.validate_run_policy, "plan", plans),
            (common_measurement.validate_run_policy, "return", runs),
            (complete_runs.validate_run_evidence, "return", runs),
            (dependency_artifacts.python_environment_layout, "graph", DependencyGraph),
            (dependency_artifacts.verify_python_environment, "graph", DependencyGraph),
            (release_publishing.check_metadata, "config", Config),
            (release_publishing.check_release_source, "config", Config),
            (release_publishing.check_reviewed_release, "config", Config),
            (release_publishing.publish_reviewed_release, "config", Config),
            (release_publishing.verify_publication, "config", Config),
        ):
            with subtests.test(function=function.__name__, parameter=parameter):
                assert get_type_hints(function)[parameter] == expected

    @pytest.mark.parametrize(
        ("case", "frozen"),
        [
            (isolated_discovery, "on"),
            (isolated_eager, "on"),
            (isolated_eager, "off"),
            (isolated_missing_optional, "on"),
            (isolated_annotations, "on"),
            (isolated_signatures, "on"),
        ],
    )
    def test_fresh_imports(self, isolated_pytest, monkeypatch, case, frozen):
        monkeypatch.delenv("PYTHON_LAZY_IMPORTS", raising=False)
        isolated_pytest(case, "-X", f"frozen_modules={frozen}")
