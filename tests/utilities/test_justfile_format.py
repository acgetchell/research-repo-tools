"""Just formatter input must survive native Git newline conversion."""

from functools import partial
from pathlib import Path

import pytest

from tests.fixtures import fixture_git


@pytest.mark.parametrize("name", ["justfile", "src/research_repo_tools/templates/justfile"])
def test_justfile_policy_keeps_crlf_out_of_formatter_input(name: str) -> None:
    root = Path(__file__).resolve().parents[2]
    source = (root / name).read_bytes()
    assert b"\r" not in source
    crlf = source.replace(b"\n", b"\r\n")
    assert crlf.count(b"\r\n") == source.count(b"\n")

    # Without -w, hash-object only reads. The fixture disables autocrlf so
    # automatic conversion cannot mask a missing explicit file rule.
    git = partial(fixture_git, root)
    attributes = git("check-attr", "text", "eol", "--", name).decode().splitlines()
    assert f"{name}: text: set" in attributes
    assert f"{name}: eol: lf" in attributes
    expected = git("hash-object", "--no-filters", "--stdin", input=source)
    assert git("hash-object", "--no-filters", "--stdin", input=crlf) != expected
    assert git("hash-object", f"--path={name}", "--stdin", input=crlf) == expected
