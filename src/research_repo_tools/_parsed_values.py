"""Shared checks for scalar and mapping values in parsed documents."""

from typing import TypeIs


def is_string_mapping(value: object) -> TypeIs[dict[str, object]]:
    """Return whether value is a dictionary whose keys are all strings."""
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def table(value: object, context: str) -> dict[str, object]:
    """Require a TOML table and identify the field in diagnostics."""
    if not is_string_mapping(value):
        raise ValueError(f"{context} must be a table")
    return value


def positive_integer(value: object, context: str) -> int:
    """Require a positive built-in integer and identify the field in a ValueError."""
    if type(value) is not int or value <= 0:
        raise ValueError(f"{context} must be a positive integer")
    return value


def typed_entries[T](value: object, item_type: type[T], context: str) -> tuple[T, ...]:
    """Own a snapshot of a sequence after checking its element type at runtime."""
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{context} must be an array")
    entries: list[T] = []
    for item in value:
        if not isinstance(item, item_type):
            raise ValueError(f"{context} requires {item_type.__name__} entries")
        entries.append(item)
    return tuple(entries)
