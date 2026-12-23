"""Validate timing arguments and log each invocation before a selected failure."""

import json
import os
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    if Path("timeout").exists():
        time.sleep(30)
    assert sys.argv[2:] == ["a b; $(literal)", "", "café"]
    assert os.environ["TIMING_VAR"] == "café"
    events = Path("events")
    with events.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(sys.argv[1:]) + "\n")
    failure = Path("fail-at")
    if failure.exists() and len(events.read_text(encoding="utf-8").splitlines()) == int(failure.read_bytes()):
        raise SystemExit(27)
