"""Synthetic installed module with one deliberate import effect."""

import os
import socket
import sys
from pathlib import Path


def deny(event, args):
    if event == "os.scandir" and Path(args[0]) == Path(os.environ["INSTALL_FIXTURE_SOURCE"]):
        raise PermissionError("blocked source scan")


match os.environ.get("INSTALL_FIXTURE_EFFECT"):
    case "deny":
        sys.addaudithook(deny)
    case "create":
        Path("generated").touch()
    case "replace":
        Path("README.md").write_bytes(b"replaced")
    case "network":
        try:
            socket.getaddrinfo("127.0.0.1", 0, flags=socket.AI_NUMERICHOST)
        except AssertionError:
            pass
    case _:
        pass
