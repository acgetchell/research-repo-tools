"""Keep an exclusive SQLite lock until calibration stops the entire process group."""

import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path


def workload() -> None:
    with closing(sqlite3.connect("workload.db")) as owner:
        owner.execute("BEGIN EXCLUSIVE")
        Path("ready").touch()
        while not Path("stop").exists():
            time.sleep(0.02)


def control() -> None:
    worker = subprocess.Popen([sys.executable, "-I", __file__, "worker"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while not Path("ready").is_file():
        time.sleep(0.01)
    if Path("exit-early").exists():
        os._exit(5)
    if sys.platform != "win32" and Path("interrupt-launcher").exists():
        assert os.getppid() == os.getpgrp()
        os.kill(os.getppid(), signal.SIGKILL)
    worker.wait()


if __name__ == "__main__":
    if sys.argv[1:] == ["worker"]:
        workload()
    else:
        control()
