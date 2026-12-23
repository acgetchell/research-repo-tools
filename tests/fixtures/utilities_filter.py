"""Git clean filters used by the public byte transport and diff inspection tests."""

import sys
from pathlib import Path


def main(args: list[str]) -> None:
    match args:
        case ["record"]:
            payload = sys.stdin.buffer.read()
            Path("filter-input").write_bytes(payload)
            sys.stdout.buffer.write(b"clean:" + payload)
        case ["clean"]:
            sys.stdout.buffer.write(sys.stdin.buffer.read().removeprefix(b"WORK:"))
        case _:
            Path("unexpected-helper").write_bytes(b"ran")
            raise SystemExit(97)


if __name__ == "__main__":
    main(sys.argv[1:])
