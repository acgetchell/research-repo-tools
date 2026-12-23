"""Run project checks with the selected interpreter and its installed packages.

The controller supplies this file by path. The target can have a different
tooling version, or no tooling at all during scanner metadata discovery.
"""

import json
import os
import sys
import sysconfig
from importlib import import_module
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from typing import Literal


def isolated_args(*arguments: str) -> list[str]:
    """Build Python arguments for direct, uv and toolchain launches."""
    # -I ignores PYTHON* settings, so set bytecode and stream policies here.
    return ["-I", "-B", "-X", "utf8", *arguments]


def command(check: Literal["distribution", "ipykernel", "kernel", "python-tools", "semgrep", "semgrep-metadata"], *args: str) -> list[str]:
    """Isolate imports from the caller's environment and the working directory."""
    return isolated_args(__file__, check, *args)


def _semgrep_metadata() -> None:
    try:
        installed = version("semgrep")
        from packaging.markers import default_environment
    except (PackageNotFoundError, ModuleNotFoundError) as error:
        print(json.dumps({"error": str(error)}))
        return
    binary = Path(sysconfig.get_path("scripts")) / ("semgrep.exe" if os.name == "nt" else "semgrep")
    print(json.dumps({"path": str(binary), "version": installed, "markers": default_environment()}))


def main(args: list[str]) -> None:
    """Import only the dependencies required by the selected project check."""
    match args:
        case ["distribution", name]:
            installed = distribution(name)
            print(installed.version if installed.origin is None else "non-registry")
        case ["ipykernel"]:
            import_module("ipykernel")
        case ["kernel", directory, name]:
            from jupyter_client.kernelspec import KernelSpecManager

            manager = KernelSpecManager(kernel_dirs=[directory])
            print(json.dumps(manager.get_kernel_spec(name).argv))
        case ["python-tools"]:
            from research_repo_tools.python_tools import check

            check(Path.cwd())
        case ["semgrep"]:
            from research_repo_tools.semgrep_tool import verify

            try:
                verify(Path.cwd())
            except RuntimeError as error:
                raise SystemExit(str(error)) from None
        case ["semgrep-metadata"]:
            _semgrep_metadata()
        case _:
            raise SystemExit("Invalid Python environment probe arguments")


if __name__ == "__main__":
    main(sys.argv[1:])
