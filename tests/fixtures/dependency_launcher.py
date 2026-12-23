"""Run the installed Python updater without upgrading host tools or contacting OSV."""

import os
import sys
import tomllib
from pathlib import Path

from research_repo_tools import cli

if __name__ == "__main__":
    args = sys.argv[sys.argv.index("research-repo-tools") + 1 :]
    homebrew = os.environ["FIXTURE_HOMEBREW_AHEAD"]
    if args == ["deps", "update-uv"] and homebrew:
        from subprocess import CompletedProcess

        import pytest

        from research_repo_tools import uv_update

        def installed(program, arguments, **kwargs):
            assert arguments == ["--version"], "unexpected package-manager mutation"
            return CompletedProcess(arguments, 0, f"uv {homebrew} (Homebrew)")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(uv_update, "run_safe_command", installed)
            sys.exit(cli.main(args))
    if args[:2] == ["deps", "update-python"]:
        assert "--locked" in sys.argv
        sys.exit(cli.main(args))
    if args[:2] == ["security", "osv"]:
        assert tomllib.loads(Path(args[2]).read_text(encoding="utf-8"))["package"]
    else:
        assert args in (["deps", "update-uv"], ["toolchain", "upgrade"]), args
