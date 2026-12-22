"""Child workloads for stream forwarding, deadlines and inherited handles."""

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def wait_for_signal(path: Path, timeout: float = 12) -> None:
    """Give each child its own exit path if the parent fails before signalling."""
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("missing probe signal")
        time.sleep(0.01)


def spawn_holder(root: Path, stream: str) -> None:
    # Only the selected stream stays open after this process exits.
    subprocess.Popen(
        [sys.executable, "-I", __file__, "hold", str(root), stream],
        cwd=tempfile.gettempdir(),
        stdin=subprocess.DEVNULL,
        stdout=None if stream == "stdout" else subprocess.DEVNULL,
        stderr=None if stream == "stderr" else subprocess.DEVNULL,
    )
    wait_for_signal(root / "ready")


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["hold", directory, stream]:
            root = Path(directory)
            (root / "ready").touch()
            try:
                wait_for_signal(root / "release", timeout=20)
            finally:
                os.close(getattr(sys, stream).fileno())
                (root / "closed").touch()
        case ["descendant", directory, stream, mode, payload]:
            spawn_holder(Path(directory), stream)
            target = getattr(sys, stream).buffer
            target.write(bytes.fromhex(payload))
            target.flush()
            if mode in {"timeout", "interrupted"}:
                time.sleep(30)
            raise SystemExit(19 if mode == "failure" else 0)
        case ["events", path, status, *_]:
            for byte in Path(path).read_bytes():
                os.write(sys.stdout.fileno(), bytes([byte]))
            raise SystemExit(int(status))
        case ["heartbeat"]:
            print('{"type":"heartbeat","pid":%d}' % os.getpid(), flush=True)
            time.sleep(60)
        case ["echo"]:
            sys.stdout.buffer.write(sys.stdin.buffer.read())
            sys.stderr.buffer.write(b"err\xff\r\n")
        case ["live", stream, release]:
            target = getattr(sys, stream)
            print("visible", file=target, flush=True)
            wait_for_signal(Path(release))
            print("finished", file=target, flush=True)
        case ["emit", directory]:
            for stream in ("stdout", "stderr"):
                getattr(sys, stream).buffer.write((Path(directory) / stream).read_bytes())
        case ["timeout", stream, survivor]:
            print("started", file=getattr(sys, stream), flush=True)
            time.sleep(3)
            Path(survivor).touch()
        case ["backpressure", stream]:
            target = getattr(sys, stream)
            target.buffer.write(b"x" * 1000000)
            target.flush()
            time.sleep(30)
        case ["sleep"]:
            time.sleep(30)
        case _:
            raise ValueError(f"unexpected stream workload: {sys.argv[1:]}")
