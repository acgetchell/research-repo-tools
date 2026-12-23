"""Read workflow/composite references from YAML, retaining scalar source spans."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from research_repo_tools.files import _directory_link, _glob_paths

IDENTITY = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
SHA = re.compile(r"[a-fA-F0-9]{40}")


def identity(value: object) -> str:
    """Canonicalize the owner and repository of an exact Action identity while preserving its subpath."""
    if not isinstance(value, str) or IDENTITY.fullmatch(value) is None or any(part in {".", ".."} for part in value.split("/")):
        raise ValueError(f"expected exact owner/repo[/path] identity: {value!r}")
    owner, repo, *path = value.split("/")
    return "/".join([owner.lower(), repo.lower(), *path])


class ActionRef(NamedTuple):
    """The canonical identity and selected ref of an external action."""

    action: str
    ref: str


@dataclass(frozen=True, slots=True)
class Use:
    """A workflow reference with its YAML location and character offsets for targeted edits."""

    path: Path
    node: ScalarNode
    context: str
    external: ActionRef | None
    line: int
    column: int
    start: int
    end: int
    shared: bool = False

    @property
    def location(self) -> str:
        """Format the workflow path, line, column, and context for diagnostics."""
        return f"{self.path}:{self.line}:{self.column} ({self.context})"


def version_comment(use: Use, text: str) -> re.Match[str]:
    """Locate an inline version token, preserving offsets for the updater."""
    line_end = text.find("\n", use.end)
    line_end = len(text) if line_end < 0 else line_end
    suffix = text[use.end : line_end]
    comment = re.match(r"([ \t]*#[ \t]*)(v?\d+(?:\.\d+){0,2})(?=[ \t\r]|$)", suffix)
    if use.node.style in {"|", ">"} or comment is None:
        raise ValueError(f"{use.location}: selected uses requires an inline version comment such as '# v1.2.3'")
    return comment


def _mapping(node: Node, path: Path) -> dict[str, Node]:
    if not isinstance(node, MappingNode):
        raise ValueError(f"{path}:{node.start_mark.line + 1}: expected a YAML mapping")
    result: dict[str, Node] = {}
    for key, value in node.value:
        if not isinstance(key, ScalarNode) or key.value == "<<" or key.value in result:
            raise ValueError(f"{path}:{key.start_mark.line + 1}: duplicate, merge, or complex YAML mapping key")
        result[key.value] = value
    return result


def _validate(node: Node, path: Path, active: set[int], visited: set[int], shared: set[int]) -> None:
    if id(node) in active:
        raise ValueError(f"{path}:{node.start_mark.line + 1}: recursive YAML aliases are unsupported")
    if id(node) in shared:
        return
    # A second visit also marks descendants of an aliased step, job or sequence.
    # Those source spans can affect other uses or unrelated workflow data.
    if id(node) in visited:
        shared.add(id(node))
    visited.add(id(node))
    active.add(id(node))
    if isinstance(node, MappingNode):
        _mapping(node, path)
        children = [child for pair in node.value for child in pair]
    elif isinstance(node, SequenceNode):
        children = node.value
    else:
        children = []
    for child in children:
        _validate(child, path, active, visited, shared)
    active.remove(id(node))


def _document(path: Path, text: str, *, shared: set[int] | None = None) -> dict[str, Node]:
    """Parse inert Actions YAML without duplicate/merge keys or recursive aliases."""
    try:
        document = yaml.compose(text, Loader=yaml.SafeLoader)
        if document is not None:
            _validate(document, path, set(), set(), shared if shared is not None else set())
    except RecursionError as error:
        raise ValueError(f"{path}: Actions YAML nesting exceeds supported depth") from error
    except yaml.YAMLError as error:
        raise ValueError(f"{path}: invalid Actions YAML: {error}") from error
    if document is None:
        raise ValueError(f"{path}: empty Actions YAML")
    return _mapping(document, path)


def references(path: Path, text: str) -> tuple[Use, ...]:
    """Reject ambiguous YAML; inspect workflow calls and workflow/composite steps.

    Aliases retain the anchor's source location. This is reference inspection,
    not an actionlint replacement. Local and same-repository references and
    containers are out of scope.
    """
    shared: set[int] = set()
    top = _document(path, text, shared=shared)
    return _references(path, top, shared)


def _references(path: Path, top: dict[str, Node], shared: set[int]) -> tuple[Use, ...]:
    """Collect references from a validated document, retaining its node identities."""
    uses: list[Use] = []

    def collect(node: Node, context: str) -> None:
        if not isinstance(node, ScalarNode) or node.tag != "tag:yaml.org,2002:str":
            raise ValueError(f"{path}:{node.start_mark.line + 1}: uses must be a string")
        if node.start_mark is None or node.end_mark is None:
            raise ValueError(f"{path}: uses scalar has no YAML source location")
        value = node.value.strip()
        external = None
        if not value.startswith(("./", "$/", "docker://")):
            raw_action, separator, ref = value.partition("@")
            if not separator or not ref or re.search(r"\s|@|\$", ref):
                raise ValueError(f"{path}:{node.start_mark.line + 1}: unsupported uses reference: {value!r}")
            try:
                external = ActionRef(identity(raw_action), ref)
            except ValueError as error:
                raise ValueError(f"{path}:{node.start_mark.line + 1}: {error}") from error
        uses.append(
            Use(
                path,
                node,
                context,
                external,
                node.start_mark.line + 1,
                node.start_mark.column + 1,
                node.start_mark.index,
                node.end_mark.index,
                id(node) in shared,
            )
        )

    def collect_steps(steps: Node, context: str) -> None:
        if not isinstance(steps, SequenceNode):
            raise ValueError(f"{path}:{steps.start_mark.line + 1}: steps must be a sequence")
        for index, step in enumerate(steps.value):
            fields = _mapping(step, path)
            if "uses" in fields:
                collect(fields["uses"], f"{context}[{index}].uses")

    if "jobs" in top and "runs" in top:
        raise ValueError(f"{path}: cannot mix workflow jobs and action runs")
    if "jobs" in top:
        for name, job in _mapping(top["jobs"], path).items():
            fields = _mapping(job, path)
            if "uses" in fields:
                collect(fields["uses"], f"jobs.{name}.uses")
            if "steps" in fields:
                collect_steps(fields["steps"], f"jobs.{name}.steps")
    elif "runs" in top:
        runs = _mapping(top["runs"], path)
        using = runs.get("using")
        if not isinstance(using, ScalarNode) or using.tag != "tag:yaml.org,2002:str" or using.value != "composite":
            raise ValueError(f"{path}:{top['runs'].start_mark.line + 1}: action requires runs.using: composite")
        if "steps" not in runs:
            raise ValueError(f"{path}:{top['runs'].start_mark.line + 1}: composite action requires runs.steps")
        collect_steps(runs["steps"], "runs.steps")
    else:
        raise ValueError(f"{path}: expected workflow jobs or composite action runs")
    return tuple(uses)


def decode_workflow(path: Path, payload: bytes) -> str:
    """Decode without changing the BOM or line endings used by YAML source spans."""
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"{path}: invalid UTF-8 at byte {error.start}") from error


def workflow_paths(root: Path, inputs: list[str]) -> tuple[Path, ...]:
    """Expand workflow/composite directories to YAML without following links."""
    paths: set[Path] = set()
    for value in inputs:
        path = Path(value)
        path = path if path.is_absolute() else root / path
        if path.is_symlink() or path.is_junction():
            raise ValueError(f"workflow input must not be a symlink or junction: {path}")
        path = path.resolve()
        if path.is_dir():
            for item in _glob_paths(path, "**/*"):
                if _directory_link(item):
                    raise ValueError(f"workflow directory contains a symlink or junction: {item}")
                if item.suffix not in {".yml", ".yaml"}:
                    continue
                if item.is_symlink():
                    raise ValueError(f"workflow directory contains symlinked YAML: {item}")
                if item.is_file():
                    paths.add(item)
        elif path.is_file():
            paths.add(path)
        else:
            raise ValueError(f"workflow input does not exist: {path}")
    if not paths:
        raise ValueError("no workflow YAML files selected")
    return tuple(sorted(paths))
