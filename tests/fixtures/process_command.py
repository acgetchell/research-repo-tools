"""Small command-line workloads for subprocess argument, stream and exit-status tests."""

import os
import sys
import time
from pathlib import Path

COMMAND = str(Path(__file__).resolve())


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["arguments", *values]:
            print(*values, sep="\n")
        case ["streams", out, *errors, status]:
            print(out)
            for err in errors:
                print(err, file=sys.stderr)
            raise SystemExit(int(status))
        case ["exit", status]:
            raise SystemExit(int(status))
        case ["echo"]:
            sys.stdout.buffer.write(sys.stdin.buffer.read())
        case ["bytes", out, err, status]:
            sys.stdout.buffer.write(bytes.fromhex(out))
            sys.stderr.buffer.write(bytes.fromhex(err))
            raise SystemExit(int(status))
        case ["stdout", data, count]:
            sys.stdout.buffer.write(bytes.fromhex(data) * int(count))
        case ["sleep", seconds]:
            time.sleep(float(seconds))
        case ["timeout"]:
            print("started", flush=True)
            print("waiting", file=sys.stderr, flush=True)
            time.sleep(30)
        case ["touch", path]:
            Path(path).touch()
        case ["environment", argument]:
            print(os.getcwd())
            print(argument)
            print(os.environ["API_MARKER"])
        case _:
            raise ValueError(f"unexpected process arguments: {sys.argv[1:]}")
