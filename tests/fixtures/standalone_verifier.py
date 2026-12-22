"""Run standalone release checks with only the standard library available."""

import json
import runpy
import sys
from pathlib import Path
from unittest.mock import patch


def verify_distributions(script: str, valid: str, invalid: str, *filenames: str) -> None:
    verify = runpy.run_path(script)["verify_distributions"]
    hashes = verify(Path(valid), "v1.2.3", package="example-app", filenames=filenames)
    try:
        verify(Path(invalid), "v1.2.3", package="example-app", filenames=filenames)
    except ValueError as error:
        print(json.dumps({"hashes": hashes, "error": str(error)}))
    else:
        raise AssertionError("accepted a Windows device path")


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["freshness", script, now]:
            with patch("time.time_ns", return_value=int(now)):
                runpy.run_path(script, run_name="__main__")
        case ["help", entry]:
            sys.argv = ["release_assets.py", "evidence", "--help"]
            runpy.run_path(entry)["main"]()
        case ["verify", script, valid, invalid, *filenames]:
            verify_distributions(script, valid, invalid, *filenames)
        case _:
            raise SystemExit("Unknown release validation operation")
