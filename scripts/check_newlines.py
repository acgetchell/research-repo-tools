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
from collections.abc import Iterator, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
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
        receiver = qualified_name(call.func.value, imports)
        if receiver and receiver.partition(".")[0] in {module.partition(".")[0] for module in imports.values() if module}:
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


type _Binding = str | _Function | tuple[_Function, ...] | None
type _Bindings = dict[str, _Binding]
type _Scope = ChainMap[str, _Binding]


@dataclass(eq=False)
class _Function:
    node: ast.FunctionDef | ast.AsyncFunctionDef
    enclosing: _Scope
    visited: bool = False
    used_as_value: bool = False


def _call_sites(body: list[ast.stmt]) -> tuple[bool, dict[ast.AST, tuple[str, tuple[str, ...]]], dict[ast.Call, tuple[str, int]]]:
    """Find literal callback tables used only for calls at known indices."""
    has_global = False
    definitions: dict[ast.AST, tuple[str, tuple[str, ...]]] = {}
    indices = {}
    names: set[ast.Name] = set()
    table_uses: set[ast.Name] = set()
    parameters: set[str] = set()
    for statement in body:
        for node in ast.walk(statement):
            match node:
                case ast.Global():
                    has_global = True
                case ast.Name():
                    names.add(node)
                case ast.arg(arg=name):
                    parameters.add(name)
                case ast.Assign(targets=[ast.Name() as table], value=value) | ast.AnnAssign(target=ast.Name() as table, value=value):
                    if isinstance(value, (ast.List, ast.Tuple)):
                        members = tuple(item.id for item in value.elts if isinstance(item, ast.Name))
                        if len(members) == len(value.elts):
                            definitions[node] = (table.id, members)
                            table_uses.add(table)
                case ast.Call(func=ast.Subscript(value=ast.Name() as table, slice=index)):
                    match index:
                        case ast.Constant(value=int(slot)):
                            pass
                        case ast.UnaryOp(op=ast.USub(), operand=ast.Constant(value=int(magnitude))):
                            slot = -magnitude
                        case _:
                            continue
                    indices[node] = (table.id, slot)
                    table_uses.add(table)
                case _:
                    continue
    # A sequence passed elsewhere or mutated could contain different callees.
    # Leave such references to the existing conservative deferred-body check.
    assigned = {name for name, _ in definitions.values()}
    called = {name for name, _ in indices.values()}
    eligible = (assigned & called) - parameters - {node.id for node in names - table_uses}
    definitions = {node: entry for node, entry in definitions.items() if entry[0] in eligible}
    indices = {node: entry for node, entry in indices.items() if entry[0] in eligible}
    return has_global or bool(indices), definitions, indices


def _scoped_nodes(body: list[ast.stmt]) -> Iterator[tuple[ast.AST, Mapping[str, str]]]:
    """Pair calls and literals with import bindings at their evaluation boundaries."""
    module: _Bindings = {}
    top: _Scope = ChainMap()
    deferred: list[tuple[Sequence[ast.AST], _Scope, _Bindings, _Function | None]] = []
    active: set[_Function] = set()
    effects = {}
    follow_calls, callback_tables, indexed_calls = _call_sites(body)
    possible: dict[str, str] = {}

    def scan(nodes: Sequence[ast.AST], scope: _Scope, enclosing: _Scope, namespace: _Bindings) -> Iterator[tuple[ast.AST, Mapping[str, str]]]:
        def owner(name: str) -> MutableMapping[str, _Binding]:
            return namespace if scope is top or (name in scope.maps[0] and scope.maps[0][name] is None) else scope.maps[0]

        pending = list(reversed(nodes))
        while pending:
            node = pending.pop()
            if node in callback_tables:
                name, members = callback_tables[node]
                bindings = (scope.get(member) or namespace.get(member) for member in members)
                callbacks = tuple(binding for binding in bindings if isinstance(binding, _Function))
                if len(callbacks) == len(members):
                    owner(name)[name] = callbacks
                    if isinstance(node, ast.AnnAssign):
                        deferred.append(([node.annotation], scope, namespace, None))
                    continue
                owner(name)[name] = ""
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
                    target_scope = owner(name)
                    target_scope[name] = binding
                    if scope is not top and target_scope is namespace:
                        possible[name] = binding
            elif isinstance(node, ast.Call):
                visible = namespace | {name: value for name, value in scope.items() if value is not None}
                yield node, {name: value if isinstance(value, str) else "" for name, value in visible.items()}
                target = visible.get(node.func.id) if follow_calls and isinstance(node.func, ast.Name) else None
                if node in indexed_calls:
                    name, index = indexed_calls[node]
                    table = visible.get(name)
                    if isinstance(table, tuple) and -len(table) <= index < len(table):
                        target = table[index]
                if isinstance(target, _Function):
                    # Evaluate arguments before allowing the callee to update globals.
                    yield from scan([*node.args, *node.keywords], scope, enclosing, namespace)
                    if not isinstance(target.node, ast.FunctionDef) or target in active:
                        continue
                    signature = (target, frozenset(namespace.items()), frozenset(target.enclosing.items()))
                    if signature in effects:
                        namespace.update(effects[signature])
                        continue
                    target.visited = True
                    active.add(target)
                    frame = target.enclosing.new_child()
                    yield from scan(target.node.body, frame, frame, namespace)
                    active.remove(target)
                    effects[signature] = namespace.copy()
                    continue
            elif follow_calls and isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                target = scope.get(node.id) or namespace.get(node.id)
                if isinstance(target, _Function) and not target.used_as_value:
                    # References passed or stored as callbacks may run after globals change.
                    target.used_as_value = True
                    deferred.append((target.node.body, target.enclosing.new_child(), namespace, None))
            elif isinstance(node, ast.Constant):
                yield node, dict[str, str]()
            if isinstance(node, ast.ClassDef):
                yield from scan([*node.decorator_list, *node.bases, *node.keywords, *node.type_params], scope, enclosing, namespace)
                yield from scan(node.body, enclosing.new_child(), enclosing, namespace)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                args = node.args
                defaults = [*args.defaults, *(value for value in args.kw_defaults if value is not None)]
                if isinstance(node, ast.Lambda):
                    deferred.append(([node.body], enclosing.new_child(), namespace, None))
                    pending.extend(reversed(defaults))
                else:
                    yield from scan([*node.decorator_list, *node.type_params, *defaults], scope, enclosing, namespace)
                    parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
                    annotations = [arg.annotation for arg in parameters if arg is not None and arg.annotation is not None]
                    if node.returns is not None:
                        annotations.append(node.returns)
                    deferred.append((annotations, scope, namespace, None))
                    function = _Function(node, enclosing)
                    if follow_calls:
                        owner(node.name)[node.name] = function
                    deferred.append((node.body, enclosing.new_child(), namespace, function))
            elif isinstance(node, ast.AnnAssign):
                deferred.append(([node.annotation], scope, namespace, None))
                pending.extend(reversed([node.target] if node.value is None else [node.target, node.value]))
            else:
                pending.extend(reversed(list(ast.iter_child_nodes(node))))

    yield from scan(body, top, top, module)
    calls = []
    for nodes, scope, namespace, function in deferred:
        if function is not None and (function.visited or function.used_as_value):
            continue
        # Inspect uncalled bodies independently. Their imports can suggest a
        # previously unknown global, but cannot replace an established binding.
        for node, imports in scan(nodes, scope, scope, namespace.copy()):
            if isinstance(node, ast.Call):
                calls.append((node, ChainMap(dict(imports), possible)))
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
    return list(dict.fromkeys(result))


def main() -> int:
    """Scan the selected Python sources and report newline policy violations."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", type=Path, nargs="*", default=[ROOT / name for name in ("src", "scripts", "tests")])
    args = parser.parse_args()
    paths: set[Path] = set()
    errors: list[str] = []

    def scan_error(error: OSError) -> None:
        """Record unreadable subtrees so a partial scan cannot pass the gate."""
        # OSError quotes its filename and doubles Windows path separators.
        if error.filename is None:
            errors.append(f"cannot enumerate Python sources: {error}")
        else:
            errors.append(f"{error.filename}: cannot enumerate Python sources: {error.strerror or error}")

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
