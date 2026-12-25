"""Locate keys in validated TOML without treating value text as declarations."""

import re
import tomllib
from collections.abc import Iterator
from io import StringIO

from research_repo_tools._parsed_values import table
from research_repo_tools._toml_strings import string_literal as string_literal

KEY_PATTERN = r"""(?:[A-Za-z0-9_-]+|"(?:[^"\\]|\\.)*"|'[^']*')(?:\s*\.\s*(?:[A-Za-z0-9_-]+|"(?:[^"\\]|\\.)*"|'[^']*'))*"""
_KEY = re.compile(rf"(?P<key>{KEY_PATTERN})\s*=")
_STRING = re.compile(
    r'''"""(?:[^"\\]|\\[\s\S]|"(?!""))*"""(?:"{1,2})?'''
    r"|'''(?:[^']|'(?!''))*'''(?:'{1,2})?"
    r'''|"(?:[^"\\]|\\[^\r\n])*"'''
    r"|'[^'\r\n]*'"
)
_FIELD_TOKEN = re.compile(rf"#[^\n]*|{_KEY.pattern}[ \t]*|{_STRING.pattern}")


def uv_settings(document: dict[str, object]) -> dict[str, object]:
    """Read the optional [tool.uv] table from a project manifest."""
    return table(table(document.get("tool", {}), "tool").get("uv", {}), "tool.uv")


def inherits_workspace(value: object) -> bool:
    """Recognize the exact TOML table `{ workspace = true }` used by Cargo and uv."""
    return isinstance(value, dict) and value.keys() == {"workspace"} and value["workspace"] is True


def _statements(text: str) -> Iterator[tuple[int, str]]:
    """Split outside strings, comments, arrays, and inline tables."""
    start = position = depth = 0
    line = start_line = 1
    while position < len(text):
        char = text[position]
        if char in "\"'":
            match = _STRING.match(text, position)
            if match is None:
                raise ValueError(f"unsupported TOML string at line {line}")
            line += match.group().count("\n")
            position = match.end()
            continue
        if char == "#":
            position = text.find("\n", position)
            if position < 0:
                position = len(text)
            continue
        if char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == "\n":
            if depth == 0:
                statement = text[start:position].strip()
                if statement and not statement.startswith("#"):
                    yield start_line, statement
                start = position + 1
                start_line = line + 1
            line += 1
        position += 1
    statement = text[start:].strip()
    if statement and not statement.startswith("#"):
        yield start_line, statement


def _key_path(data: object) -> tuple[str, ...]:
    """Decode quoted/dotted names through tomllib, including array headers."""
    result: list[str] = []
    while isinstance(data, dict) and len(data) == 1:
        key, data = next(iter(data.items()))
        result.append(key)
        if isinstance(data, list):
            data = data[0]
    return tuple(result)


def key_line(text: str, table: str, key: str, *, index: int | None = None) -> int:
    """Locate a table key or array-table entry, respecting TOML lexical context.

    Full TOML validity is checked before scanning. Only declaration positions
    are tracked; values remain owned by tomllib and retain their original bytes.
    """
    document = tomllib.loads(text)
    target = _key_path(tomllib.loads(f"[{table}]"))
    current: tuple[str, ...] = ()
    array_indices: dict[tuple[str, ...], int] = {}
    current_index = None
    for line, statement in _statements(text):
        if statement.startswith("["):
            current = _key_path(tomllib.loads(statement))
            if statement.startswith("[["):
                current_index = array_indices.get(current, -1) + 1
                array_indices[current] = current_index
            else:
                current_index = None
            continue
        match = _KEY.match(statement)
        if match is None:
            continue
        path = _key_path(tomllib.loads(match.group("key") + " = 0"))
        if current + path == target + (key,) and current_index == index:
            return line
    label = f"[[{table}]] entry {index + 1}" if index is not None else f"[{table}]"
    if index is None:
        owner = document
        for part in target:
            owner = owner.get(part)
            if not isinstance(owner, dict):
                break
        else:
            if key in owner:
                raise ValueError(f"{label}.{key} has no standalone assignment. Expand inline tables before editing this key.")
    raise ValueError(f"{label} is missing {key}")


def replace_string(text: str, table: str, key: str, value: str) -> str:
    """Replace a standalone string assignment, retaining surrounding TOML bytes.

    Dotted and quoted keys work through key_line. Inline-table declarations are
    rejected rather than reserializing unrelated configuration and comments.
    """
    line = key_line(text, table, key)
    lines = StringIO(text, newline="\n").readlines()
    offset = sum(map(len, lines[: line - 1]))
    declaration = _KEY.match(text, offset + len(lines[line - 1]) - len(lines[line - 1].lstrip()))
    if declaration is None:
        raise ValueError(f"[{table}].{key} must use a standalone string assignment")
    start = declaration.end()
    while start < len(text) and text[start].isspace():
        start += 1
    match = _STRING.match(text, start)
    if match is None:
        raise ValueError(f"[{table}].{key} must be a string")
    # Retain ordinary quote style; multiline values become canonical scalars.
    quoted = string_literal(value, prefer_literal=text[start] == "'")
    result = text[:start] + quoted + text[match.end() :]
    tomllib.loads(result)
    return result


def replace_flat_table_string(text: str, table: str, key: str, value: str) -> str:
    """Edit a string in a single flat TOML table, including inline and dotted declarations."""
    if tomllib.loads(text).keys() != {table}:
        raise ValueError(f"expected a string at [{table}].{key}")
    return replace_table_string(text, string_literal(table), key, value)


def _float_token(token: str) -> tuple[str]:
    """Compare float tokens by spelling. Separately decoded TOML NaNs are unequal."""
    return (token,)


def replace_table_string(text: str, table: str, key: str, value: str, *, index: int | None = None) -> str:
    """Replace one parsed string in a table or indexed array of tables, preserving surrounding bytes."""
    expected = tomllib.loads(text, parse_float=_float_token)
    path = _key_path(tomllib.loads(f"[{table}]")) + (key,)
    owner = expected
    for part in path[:-1]:
        if not isinstance(owner, dict):
            raise ValueError(f"expected a table at [{table}]")
        owner = owner.get(part)
    if index is not None:
        if not isinstance(owner, list) or not 0 <= index < len(owner):
            raise ValueError(f"expected entry {index} in [[{table}]]")
        owner = owner[index]
    if not isinstance(owner, dict):
        raise ValueError(f"expected a table at [{table}]")
    if not isinstance(owner.get(key), str):
        raise ValueError(f"expected a string at [{table}].{key}")
    if owner[key] == value:
        return text
    owner[key] = value
    spellings = {path[index:] for index in range(len(path))}
    for field in _FIELD_TOKEN.finditer(text):
        # Consume comments and whole string literals so their contents cannot look like keys.
        raw = field.group("key")
        if raw is None or _key_path(tomllib.loads(raw + " = 0")) not in spellings:
            continue
        literal = _STRING.match(text, field.end())
        if literal is not None:
            quoted = string_literal(value, prefer_literal=literal.group().startswith("'"))
            result = text[: literal.start()] + quoted + text[literal.end() :]
            if tomllib.loads(result, parse_float=_float_token) == expected:
                return result
    raise ValueError(f"could not locate string assignment [{table}].{key}")


def _encoded_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else string_literal(key)


def set_table_string(text: str, table: str, key: str, value: str) -> str:
    """Set a string even when a dotted or inline declaration prevents adding a table header."""
    path = _key_path(tomllib.loads(f"[{table}]"))
    expected = tomllib.loads(text, parse_float=_float_token)
    owner = expected
    for part in path:
        owner = owner.setdefault(part, {})
        if not isinstance(owner, dict):
            raise ValueError(f"expected a table at [{table}]")
    if key in owner:
        return replace_table_string(text, table, key, value)
    literal = string_literal(value)
    try:
        return set_value(text, table, key, literal)
    except tomllib.TOMLDecodeError:
        # TOML forbids reopening tables defined by dotted keys or inline literals.
        # Try inserting alongside the original assignment and verify the whole document.
        owner[key] = value
    newline = "\r\n" if "\r\n" in text else "\n"
    for field in _FIELD_TOKEN.finditer(text):
        if (raw := field.group("key")) is None:
            continue
        parts = _key_path(tomllib.loads(raw + " = 0"))
        for index, name in enumerate(path):
            if parts[-1] == name and text.startswith("{", field.end()):
                start = field.end() + 1
                while text[start] in " \t":
                    start += 1
                suffix = path[index + 1 :]
                separator = "" if text[start:].lstrip().startswith("}") else ", "
            elif parts[0] == name and len(parts) > 1:
                start = field.start()
                suffix = path[index:]
                separator = newline
            else:
                continue
            dotted = ".".join(map(_encoded_key, (*suffix, key)))
            result = text[:start] + f"{dotted} = {literal}" + separator + text[start:]
            try:
                if tomllib.loads(result, parse_float=_float_token) == expected:
                    return result
            except tomllib.TOMLDecodeError:
                continue
    raise ValueError(f"could not insert string assignment [{table}].{key}")


def set_value(text: str, table: str, key: str, value: str) -> str:
    """Set a TOML literal, retaining unrelated bytes and rejecting inline owners."""
    tomllib.loads("value = " + value)
    encoded_key = _encoded_key(key)
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = StringIO(text, newline="\n").readlines()
    try:
        line = key_line(text, table, key)
    except ValueError:
        for number, statement in _statements(text):
            if statement.startswith("[") and not statement.startswith("[[") and _key_path(tomllib.loads(statement)) == _key_path(tomllib.loads(f"[{table}]")):
                if not lines[number - 1].endswith("\n"):
                    lines[number - 1] += newline
                lines.insert(number, f"{encoded_key} = {value}{newline}")
                result = "".join(lines)
                break
        else:
            result = text.rstrip("\r\n") + newline + newline + f"[{table}]{newline}{encoded_key} = {value}{newline}"
    else:
        offset = sum(map(len, lines[: line - 1]))
        match = _KEY.match(text, offset + len(lines[line - 1]) - len(lines[line - 1].lstrip()))
        if match is None:
            raise ValueError(f"[{table}].{key} must use a standalone assignment")
        start = end = match.end()
        while text[start].isspace():
            start += 1
        end = start
        depth = 0
        while end < len(text):
            char = text[end]
            if char in "\"'":
                literal = _STRING.match(text, end)
                if literal is None:
                    raise ValueError("unsupported TOML literal")
                end = literal.end()
                continue
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
            elif char == "#":
                if depth == 0:
                    break
                end = text.find("\n", end)
                if end < 0:
                    raise ValueError("unterminated TOML value")
                continue
            elif char in "\r\n" and depth == 0:
                break
            end += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        result = text[:start] + value + text[end:]
    tomllib.loads(result)
    return result


def _array_tokens(text: str, table: str, key: str) -> Iterator[tuple[int, int]]:
    """Yield spans of direct strings, separators and the closing bracket of a validated array."""
    line = key_line(text, table, key)
    lines = StringIO(text, newline="\n").readlines()
    offset = sum(map(len, lines[: line - 1]))
    match = _KEY.match(text, offset + len(lines[line - 1]) - len(lines[line - 1].lstrip()))
    if match is None:
        raise ValueError(f"[{table}].{key} requires a standalone array")
    position = match.end()
    while text[position].isspace():
        position += 1
    if text[position] != "[":
        raise ValueError(f"[{table}].{key} requires a standalone array")
    depth = 0
    while position < len(text):
        char = text[position]
        if char == "#":
            position = text.find("\n", position)
            if position < 0:
                raise ValueError("unterminated array")
        elif char in "\"'":
            literal = _STRING.match(text, position)
            if literal is None:
                raise ValueError("unsupported TOML string")
            if depth == 1:
                yield position, literal.end()
            position = literal.end()
            continue
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
            if depth == 0:
                yield position, position + 1
                return
        elif char == "," and depth == 1:
            yield position, position + 1
        position += 1
    raise ValueError("unterminated array")


def append_array_strings(text: str, table: str, key: str, values: list[str]) -> str:
    """Extend a string array in place, keeping existing literals and comments verbatim."""
    if not values:
        return text
    tokens = list(_array_tokens(text, table, key))
    close, _ = tokens.pop()
    trailing = bool(tokens and text[tokens[-1][0]] == ",")
    last = tokens[-2 if trailing else -1] if tokens else None
    encoded = [string_literal(value) for value in values]
    line = text.rfind("\n", 0, close) + 1
    if text[line:close].strip():
        # The closing bracket shares a line with the array's contents.
        offset = tokens[-1][1] if tokens else close
        separator = (" " if trailing else ", ") if last else ""
        addition = separator + ", ".join(encoded) + ("," if trailing else "")
        result = text[:offset] + addition + text[offset:]
    else:
        newline = "\r\n" if text[:line].endswith("\r\n") else "\n"
        indent = text[line:close] + "    "
        if last:
            prefix = text[text.rfind("\n", 0, last[0]) + 1 : last[0]]
            if not prefix.strip():
                indent = prefix
        addition = ("," + newline).join(indent + value for value in encoded) + ("," if trailing else "") + newline
        result = text[:line] + addition + text[line:]
        if last and not trailing:
            # Insert before any inline comment on the former last element.
            result = result[: last[1]] + "," + result[last[1] :]
    tomllib.loads(result)
    return result


def replace_array_strings(text: str, table: str, key: str, replacements: dict[str, str]) -> str:
    """Replace exact string array entries without changing comments or includes."""
    edits = []
    for start, end in _array_tokens(text, table, key):
        if text[start] in "\"'":
            value = tomllib.loads("value = " + text[start:end])["value"]
            if value in replacements:
                quoted = string_literal(replacements[value], prefer_literal=text[start] == "'")
                edits.append((start, end, quoted))
    for start, end, value in reversed(edits):
        text = text[:start] + value + text[end:]
    tomllib.loads(text)
    return text


def remove_value(text: str, table: str, key: str) -> str:
    """Remove one standalone assignment while preserving its trailing comment."""
    marker = '"research-repo-tools-remove-value"'
    candidate = set_value(text, table, key, marker)
    line = key_line(candidate, table, key)
    lines = StringIO(candidate, newline="\n").readlines()
    declaration = lines[line - 1]
    offset = declaration.index(marker) + len(marker)
    remainder = declaration[offset:]
    lines[line - 1] = remainder.lstrip(" \t")
    result = "".join(lines)
    tomllib.loads(result)
    return result
