"""Runtime and CLI versions follow installed distribution metadata."""

import subprocess
import sys
from pathlib import Path

import research_repo_tools
from tests.fixtures import load_script


def test_runtime_and_cli_follow_distribution_version(tmp_path: Path, monkeypatch) -> None:
    metadata = tmp_path / "research_repo_tools-9.8.7.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Metadata-Version: 2.4\nName: research-repo-tools\nVersion: 9.8.7\n", encoding="utf-8", newline="\n")
    monkeypatch.syspath_prepend(tmp_path)
    assert load_script(Path(research_repo_tools.__file__)).__version__ == "9.8.7"
    result = subprocess.run([sys.executable, "-E", "-m", "research_repo_tools", "--version"], cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "9.8.7\n"
    assert result.stderr == ""
