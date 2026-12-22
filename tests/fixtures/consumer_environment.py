"""Inspect the selected interpreter, its metadata and installed consumer imports."""

import json
import os
import runpy
import shutil
import subprocess
import sys
import sysconfig
from importlib import import_module
from importlib.metadata import distribution, version
from importlib.util import find_spec
from io import TextIOWrapper
from pathlib import Path


def interpreter(**details):
    """The installed console script and its caller report their own interpreter."""
    flags = dict(isolated=sys.flags.isolated, no_site=sys.flags.no_site, package=find_spec("research_repo_tools") is not None)
    print(json.dumps(dict(prefix=sys.prefix, version=sys.version_info, **flags, **details)), flush=True)


def check_streams() -> None:
    assert sys.flags.isolated == 1
    assert sys.flags.utf8_mode == 1
    assert sys.dont_write_bytecode
    assert sys.stdout.encoding == sys.stderr.encoding == "utf-8"


class TestTransport:
    """Selected by the installation checker's live pytest runner."""

    def test_utf8(self, tmp_path):
        assert tmp_path.is_dir()
        check_streams()
        assert isinstance(sys.stdout, TextIOWrapper) and sys.stdout.write_through
        print("分析 café stdout")
        print("分析 café stderr", file=sys.stderr)


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["imports", probe, root, site]:
            sys.path.insert(0, site)
            runpy.run_path(probe)["check_imports"](Path(root))
        case ["streams"]:
            check_streams()
            print("分析 café")
            print("分析 café", file=sys.stderr)
        case ["purelib"]:
            print(sysconfig.get_path("purelib"))
        case ["interpreter"]:
            interpreter()
        case ["interpreter", executable]:
            interpreter(executable=shutil.which(executable))
            subprocess.run([executable], check=True)
        case ["version", name]:
            print(version(name))
        case ["direct-url", name]:
            print(distribution(name).read_text("direct_url.json"))
        case ["setup", *args] if len(args) <= 1:
            assert "GITHUB_TOKEN" not in os.environ and "GH_TOKEN" not in os.environ
            if not args:
                assert os.environ["SDKROOT"] == "synthetic-native-sdk"
            else:
                scanner = Path(args[0]).read_bytes()
                print("osv-scanner version:", "2.6.0" if scanner == b"checksum-verified synthetic scanner" else "0.0.0")
        case ["pin"]:
            installed = version("research-repo-tools")
            app = import_module("pin_consumer")
            assert app.describe(with_tools=True) == f"{app.CONTRACT} with research-repo-tools {installed}"
            print(installed)
        case ["minimum"]:
            assert import_module("minimum_consumer").describe() == "unchanged scientific application"
            assert find_spec("research_repo_tools") is None
        case _:
            raise SystemExit("Unknown interpreter probe")
