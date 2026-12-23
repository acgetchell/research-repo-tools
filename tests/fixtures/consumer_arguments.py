"""Report the environment and exact arguments received from a launcher."""

import json
import os
import sys
from pathlib import Path


def report(**details: object) -> None:
    if "RRT_VERIFIER_MARKER" in os.environ:
        Path(os.environ["RRT_VERIFIER_MARKER"]).touch()
    launch = {"virtual_env": os.environ.get("VIRTUAL_ENV"), "args": sys.argv[1:], "path": str(Path(__file__).resolve()), "isolated": sys.flags.isolated}
    print(json.dumps(launch | details))


def uv_main() -> int:
    """Only the synthetic uv console entry point signals a failed command."""
    report()
    return 37


if __name__ == "__main__":
    if "RRT_LAB_EXIT" in os.environ:
        keys = ("IPYTHONDIR", "MPLCONFIGDIR", "JUPYTER_CONFIG_DIR", "JUPYTER_DATA_DIR", "JUPYTER_RUNTIME_DIR")
        caches = {key: os.environ[key] for key in keys}
        assert all(Path(path).is_dir() for path in caches.values())
        report(prefix=sys.prefix, cwd=str(Path.cwd()), caches=caches, group=os.environ["UV_PROJECT_ENVIRONMENT"])
        raise SystemExit(int(os.environ["RRT_LAB_EXIT"]))
    report()
