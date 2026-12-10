"""Require explicit newline handling at Python text-file write boundaries.

Checks src, scripts, and tests, including parseable Python string literals used
for child scripts. This is a syntax check, not type inference or dataflow analysis:
method aliases, computed source, and computed newline values need code review.
"""

import argparse
import ast
import io
import stat
import sys
import textwrap
import tokenize
import warnings
from collections import ChainMap
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

from research_repo_tools.text_lines import _physical_lines, _source_column

ROOT = Path(__file__).resolve().parents[1]


def argument(call: ast.Call, name: str, position: int, default: ast.expr | None = None) -> ast.expr | None:
    """Find the named keyword or positional argument and use the supplied default when omitted."""
    return next((keyword.value for keyword in call.keywords if keyword.arg == name), call.args[position] if len(call.args) > position else default)


def qualified_name(node: ast.expr, imports: Mapping[str, str]) -> str:
    """Resolve an imported callable name or attribute chain for the newline checker."""
    if isinstance(node, ast.Name):
        return imports.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{qualified_name(node.value, imports)}.{node.attr}"
    return ""


def newline_position(call: ast.Call, imports: Mapping[str, str]) -> int | None:
    """Return the newline argument index only for a recognized text writer."""
    name = qualified_name(call.func, imports)
    if isinstance(call.func, ast.Attribute) and call.func.attr == "write_text":
        return 4 if name in {"pathlib.Path.write_text", "pathlib.PosixPath.write_text", "pathlib.WindowsPath.write_text"} else 3
    if name == "io.TextIOWrapper":
        return 3
    if name in {"open", "builtins.open", "io.open", "os.fdopen", "pathlib.Path.open", "pathlib.PosixPath.open", "pathlib.WindowsPath.open"}:
        mode_position, newline, default_mode = 1, 5, "r"
    elif name in {"tempfile.NamedTemporaryFile", "tempfile.TemporaryFile", "tempfile.SpooledTemporaryFile"}:
        mode_position = 1 if name == "tempfile.SpooledTemporaryFile" else 0
        newline, default_mode = mode_position + 3, "w+b"
    elif isinstance(call.func, ast.Attribute) and call.func.attr == "open":
        # Exclude module APIs such as tarfile.open and os.open. For unknown
        # receivers, recognize Path.open's literal mode rather than treating
        # archive member names or network requests as filesystem modes.
        receiver = qualified_name(call.func.value, imports).split(".")[0]
        if receiver in {module.split(".")[0] for module in imports.values()}:
            return None
        mode_position, newline, default_mode = 0, 4, "r"
        mode = argument(call, "mode", mode_position)
        if not isinstance(mode, ast.Constant) or not isinstance(mode.value, str) or not set(mode.value) <= set("rwaxbt+"):
            return None
    else:
        return None
    mode = argument(call, "mode", mode_position, ast.Constant(default_mode))
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return newline if "b" not in mode.value and any(character in mode.value for character in "wax+") else None
    # Known file APIs with a dynamic mode must make their newline policy clear.
    return newline


def _scoped_nodes(body: list[ast.stmt]) -> Iterator[tuple[ast.AST, Mapping[str, str]]]:
    """Pair calls and literals with import bindings at their evaluation boundaries."""
    module: dict[str, str] = {}
    top = ChainMap[str, str | None]()
    deferred: list[tuple[list[ast.AST], ChainMap[str, str | None]]] = []

    def scan(nodes: Sequence[ast.AST], scope: ChainMap[str, str | None], enclosing: ChainMap[str, str | None]) -> Iterator[tuple[ast.AST, Mapping[str, str]]]:
        pending = list(reversed(nodes))
        while pending:
            node = pending.pop()
            if isinstance(node, ast.Global):
                scope.maps[0].update(dict.fromkeys(node.names))
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if isinstance(node, ast.Import):
                        name = alias.asname or alias.name.split(".")[0]
                        binding = alias.name if alias.asname is not None else name
                    else:
                        name = alias.asname or alias.name
                        binding = "." * node.level + (node.module + "." if node.module is not None else "") + alias.name
                    if scope is top or (name in scope.maps[0] and scope.maps[0][name] is None):
                        module[name] = binding
                    else:
                        scope[name] = binding
            elif isinstance(node, ast.Call):
                # A declared global masks outer function locals and falls through to the module.
                local = {name: binding for name, binding in scope.items() if binding is not None}
                yield node, ChainMap(local, module)
            elif isinstance(node, ast.Constant):
                yield node, module
            if isinstance(node, ast.ClassDef):
                yield from scan([*node.decorator_list, *node.bases, *node.keywords, *node.type_params], scope, enclosing)
                yield from scan(node.body, enclosing.new_child(), enclosing)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                args = node.args
                eager: list[ast.AST] = [*args.defaults, *(value for value in args.kw_defaults if value is not None)]
                if isinstance(node, ast.Lambda):
                    deferred.append(([node.body], enclosing.new_child()))
                else:
                    eager.extend(node.decorator_list)
                    eager.extend(node.type_params)
                    parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
                    annotations = [arg.annotation for arg in parameters if arg is not None and arg.annotation is not None]
                    if node.returns is not None:
                        annotations.append(node.returns)
                    deferred.append((list(annotations), scope))
                    deferred.append((list(node.body), enclosing.new_child()))
                pending.extend(reversed(eager))
            elif isinstance(node, ast.AnnAssign):
                deferred.append(([node.annotation], scope))
                pending.extend(reversed([node.target] if node.value is None else [node.target, node.value]))
            else:
                pending.extend(reversed(list(ast.iter_child_nodes(node))))

    yield from scan(body, top, top)
    # A sibling can install an explicitly global alias regardless of definition order.
    # Call sites retain their lexical bindings and share the final module bindings.
    calls = []
    for nodes, scope in deferred:
        for node, imports in scan(nodes, scope, scope):
            if isinstance(node, ast.Call):
                calls.append((node, imports))
            else:
                yield node, imports
    yield from calls


def violations(source: str | bytes, filename: str, *, embedded: bool = False) -> list[str]:
    """Find Python text writers that omit explicit newline behavior, including embedded source where selected."""
    try:
        if isinstance(source, bytes):
            encoding, _ = tokenize.detect_encoding(io.BytesIO(source).readline)
            source = source.decode(encoding)
        with warnings.catch_warnings():
            # Regexes and other data strings can look like Python expressions.
            # Only real source diagnostics should escape this embedded scan.
            if embedded:
                warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source, filename=filename)
    except (SyntaxError, ValueError) as error:
        if embedded:
            return []  # Ordinary data literals need not be Python source.
        return [f"{filename}:{getattr(error, 'lineno', 1)}: invalid Python: {error}"]
    result: list[str] = []
    lines = _physical_lines(source)
    for node, imports in _scoped_nodes(tree.body):
        if isinstance(node, ast.Call):
            position = newline_position(node, imports)
            if position is not None:
                newline = argument(node, "newline", position)
                if newline is None or isinstance(newline, ast.Constant) and newline.value is None:
                    result.append(
                        f"{filename}:{node.lineno}:{_source_column(lines[node.lineno - 1], node.col_offset)}: implicit-newline: "
                        'specify newline="\\n" for portable text, an intentional newline policy, or write bytes'
                    )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # Adjacent literals are already joined by the parser. Parse only;
            # never evaluate fixture data or execute embedded child programs.
            result.extend(violations(textwrap.dedent(node.value), f"{filename}:{node.lineno}:literal", embedded=True))
    return result


def main() -> int:
    """Scan the selected Python sources and report newline policy violations."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="*", default=[ROOT / name for name in ("src", "scripts", "tests")])
    args = parser.parse_args()
    paths: set[Path] = set()
    errors: list[str] = []

    def scan_error(error: OSError) -> None:
        """Record unreadable subtrees so a partial scan cannot pass the gate."""
        errors.append(f"cannot enumerate Python sources: {error}")

    for path in args.paths:
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            errors.append(f"{path}: input does not exist")
            continue
        except OSError as error:
            scan_error(error)
            continue
        if stat.S_ISDIR(mode):
            for directory, _, names in path.walk(on_error=scan_error):
                paths.update(directory / name for name in names if name.endswith((".py", ".pyi")))
        else:
            paths.add(path)
    for path in sorted(paths):
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                errors.append(f"{path}: Python source must be a regular file")
                continue
            errors.extend(violations(path.read_bytes(), str(path)))
        except OSError as error:
            errors.append(f"{path}: cannot read Python source: {error}")
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
