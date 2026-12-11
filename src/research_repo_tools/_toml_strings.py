"""TOML string literals shared by manifest editors and the install-free distribution checker."""

import json
import re
from collections.abc import Iterable

_INVALID_LITERAL = re.compile(r"['\x00-\x08\x0a-\x1f\x7f]")


def string_literal(value: str, *, prefer_literal: bool = False) -> str:
    """Encode a Unicode scalar string, keeping single quotes when they can represent it."""
    value.encode("utf-8")
    if prefer_literal and _INVALID_LITERAL.search(value) is None:
        return f"'{value}'"
    # JSON's basic string escapes are valid TOML. Keep Unicode scalars intact
    # and escape DEL, which TOML forbids even inside a quoted string.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def string_array(values: Iterable[str]) -> str:
    """Render a single-line TOML array of strings."""
    return "[" + ", ".join(string_literal(value) for value in values) + "]"
