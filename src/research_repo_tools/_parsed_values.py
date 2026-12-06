"""Shared checks for scalar and mapping values in parsed documents."""

from typing import TypeIs


def is_string_mapping(value: object) -> TypeIs[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def table(value: object, context: str) -> dict[str, object]:
    """Require a TOML table and identify the field in diagnostics."""
    if not is_string_mapping(value):
        raise ValueError(f"{context} must be a table")
    return value


def positive_integer(value: object, context: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{context} must be a positive integer")
    return value
