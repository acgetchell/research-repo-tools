"""Consumer checks executed by the installed interpreter, with no checkout imports."""

import importlib.metadata
import importlib.util
import json
import pkgutil
import shutil
import sys
from pathlib import Path


def _modules(root: Path) -> set[str]:
    def fail(error: OSError) -> None:
        raise error

    return {
        (folder / name).relative_to(root).as_posix()
        for folder, _, files in root.walk(on_error=fail)
        for name in files
        if Path(name).match("*.py") and (folder / name).is_file()
    }


def check_imports(root: Path) -> None:
    """Check imports in a dedicated process with an empty scratch directory."""
    if any(Path.cwd().iterdir()):
        raise SystemExit("Installation probe requires an empty working directory")

    requests = []

    def offline(event, args):
        if event in {
            "socket.connect",
            "socket.getaddrinfo",
            "socket.gethostbyaddr",
            "socket.gethostbyname",
            "socket.getnameinfo",
            "socket.sendto",
            "socket.sendmsg",
        }:
            requests.append(event)
            raise AssertionError(f"imports attempted network access: {event}")

    sys.addaudithook(offline)
    sentinel = Path("README.md")
    original = b"# Consumer\r\n\xff\n"
    with sentinel.open("xb") as stream:
        stream.write(original)
    import research_repo_tools

    source = root / "src" / "research_repo_tools"
    installed = Path(research_repo_tools.__file__).parent
    assert (source / "__init__.py").is_file(), f"source package is missing: {source}"
    missing = sorted(_modules(source) - _modules(installed))
    assert not missing, f"installed distribution is missing modules: {missing}"
    for module in pkgutil.walk_packages(research_repo_tools.__path__, research_repo_tools.__name__ + "."):
        importlib.import_module(module.name)
    assert not requests, f"imports attempted network access: {requests}"
    assert set(Path(".").iterdir()) == {sentinel} and sentinel.is_file() and not sentinel.is_symlink() and sentinel.read_bytes() == original, (
        "imports changed consumer files"
    )


def check_base(root: Path) -> None:
    """Exercise the base distribution in a fresh process and empty scratch directory."""
    check_imports(root)
    import research_repo_tools
    from research_repo_tools.changelog import TEMPLATES, template
    from research_repo_tools.cli import main

    assert research_repo_tools.__version__ == importlib.metadata.version("research-repo-tools")
    assert not Path(research_repo_tools.__file__).resolve().is_relative_to(root.resolve())
    for optional in ("nbformat", "nbclient", "pypdf", "matplotlib", "numpy", "pandas", "polars", "torch", "pytest", "ruff", "semgrep", "ty"):
        assert importlib.util.find_spec(optional) is None, optional
    for name in TEMPLATES:
        assert template(name).strip()
    (entry,) = importlib.metadata.distribution("research-repo-tools").entry_points
    assert (entry.group, entry.name, entry.value) == ("console_scripts", "research-repo-tools", "research_repo_tools.cli:entrypoint")
    consumer = Path.cwd() / "minimal consumer"
    consumer.mkdir()
    changelog = consumer / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [1.1.0] - 2026-09-07\n\n- Current.\n\n## [1.0.0] - 2026-08-01\n\n- Prior.\n", encoding="utf-8", newline="\n")
    assert main(["--root", str(consumer), "changelog", "archive"]) == 0
    assert (consumer / "docs/archives/changelog/1.0.md").is_file()
    assert main(["--root", str(consumer), "changelog", "notes", "v1.0.0"]) == 0
    notebook = consumer / "minimal.ipynb"
    notebook.write_text('{"nbformat":4,"nbformat_minor":5,"metadata":{},"cells":[]}', encoding="utf-8", newline="\n")
    assert main(["--root", str(consumer), "notebooks", "group"]) == 0
    assert main(["--root", str(consumer), "notebooks", "check", str(notebook)]) == 1


def main(args: list[str]) -> None:
    """Run one named check with its positional arguments."""
    match args:
        case ["base", root]:
            check_base(Path(root))
        case ["versions", *packages]:
            versions = {name: importlib.metadata.version(name) for name in packages}
            print(json.dumps({"python": sys.version_info[:3], "packages": versions}))
        case ["constraints"]:
            from research_repo_tools.semgrep_tool import constraints

            print(json.dumps(constraints()))
        case ["development-dependency"]:
            from research_repo_tools.dependency_provenance import check_development_dependency

            before = check_development_dependency(Path.cwd())
            importlib.import_module("importlib_metadata")
            assert before is not None and check_development_dependency(Path.cwd()) == before
        case ["notebook"]:
            from research_repo_tools.notebook_testing import isolated_project

            notebook = Path("notebooks/smoke.ipynb")
            with isolated_project(Path.cwd(), [notebook], parent=Path.cwd().parent, environment=Path(sys.prefix)) as project:
                result = project.execute(notebook)
                assert result.returncode == 0, result.report
                assert result.report_path.is_file() and result.notebook_path.is_file()
        case ["toolchain"]:
            import research_repo_tools

            paths = {name: shutil.which(name) for name in ("rustc", "cargo", "cargo-upgrade", "git-cliff")}
            print(json.dumps({"python": sys.executable, "base_prefix": sys.base_prefix, "package": research_repo_tools.__file__, **paths}))
        case _:
            raise SystemExit("Invalid installation probe arguments")


if __name__ == "__main__":
    main(sys.argv[1:])
