"""Record the uv or Cargo steps of Just recipes without running the real updaters."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

if __name__ == "__main__":
    args = sys.argv[1:]
    log = Path("calls.jsonl")
    with log.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(args) + "\n")
    if args[:1] == ["upgrade"]:
        with Path("Cargo.toml").open("ab") as manifest:
            manifest.write(b"# upgraded\n")
        sys.exit(0)
    if args == ["update"]:
        assert Path("Cargo.toml").read_bytes().endswith(b"# upgraded\n")
        sys.exit(0)
    if "TEST_LOCKS" in os.environ:
        if "update-python" in args:
            for name in json.loads(os.environ["TEST_LOCKS"]):
                Path(name).write_bytes(b"final resolution\n")
        if "osv" in args:
            print(json.dumps([Path(name).read_bytes().decode() for name in args[args.index("osv") + 1 :]]))
            sys.exit(int(os.environ["TEST_AUDIT_FAILURE"]))
        sys.exit(0)
    if len(log.read_text(encoding="utf-8").splitlines()) == int(os.environ.get("FAIL_STEP", "0")):
        sys.exit(23)
    scripts = {"scripts/run_coverage.py", "scripts/check_install.py"}
    selected = scripts.intersection(args)
    if selected and os.environ.get("REQUIRE_OVERLAP", ""):
        script = selected.pop()
        Path(Path(script).name + ".started").touch()
        peer = Path(Path((scripts - {script}).pop()).name + ".started")
        deadline = time.monotonic() + 10
        while not peer.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert peer.exists(), "independent CI stages did not overlap"
    if os.environ.get("FAIL_SCRIPT") in args:
        sys.exit(23)
    if args[:3] == ["run", "--locked", "just"]:
        sys.exit(subprocess.run([os.environ["FIXTURE_JUST"], *args[3:]], check=False).returncode)
