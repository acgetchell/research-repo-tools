"""Native Gitleaks fixtures for source scans and installed candidate checks."""

import shutil
import subprocess
from pathlib import Path

import pytest

TUKEY = b"[11.271191650128,42.109473156828,63.92017853742,109.98362476981]"


def pinned_gitleaks() -> Path:
    executable = shutil.which("gitleaks")
    if executable is None:
        pytest.skip("requires pinned Gitleaks")
    binary = Path(executable).resolve()
    version = subprocess.run([binary, "version"], capture_output=True, check=True, timeout=30)
    if version.stdout.strip() != b"8.30.1":
        pytest.skip("requires Gitleaks 8.30.1")
    return binary
