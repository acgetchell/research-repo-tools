"""Reject ambiguous JSON without including keys or numeric payloads in diagnostics."""

import json
import math
from typing import Any


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


def loads(text: str) -> Any:
    """Reject duplicate keys, nonstandard constants and overflowing finite literals."""
    return json.loads(text, object_pairs_hook=_object, parse_constant=_finite, parse_float=_finite)
