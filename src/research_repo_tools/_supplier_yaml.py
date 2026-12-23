"""Locate declared workflow pins in validated YAML without serializing the document."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from research_repo_tools import workflow_uses
from research_repo_tools.config import SupplierWorkflow
from research_repo_tools.python_baseline import PACKAGE
from research_repo_tools.tool_pins import STABLE

REPOSITORY = "acgetchell/research-repo-tools"
type Span = tuple[int, int]


@dataclass(frozen=True, slots=True)
class Runner:
    """Source spans of literal pins plus the optional managed interpreter selection."""

    uv: Span
    requirement: Span
    cutoff: Span
    python: str | None


def _scalar(node: Node | None, shared: set[int], label: str) -> ScalarNode:
    if not isinstance(node, ScalarNode) or id(node) in shared or node.tag != "tag:yaml.org,2002:str":
        raise ValueError(f"{label} must be an unaliased string")
    return node


def _span(node: ScalarNode) -> Span:
    if node.start_mark is None or node.end_mark is None:
        raise ValueError("supplier scalar lacks YAML source locations")
    return int(node.start_mark.index), int(node.end_mark.index)


def _literal(node: ScalarNode, text: str, label: str) -> int:
    start, end = _span(node)
    raw = text[start:end]
    if raw not in {node.value, f"'{node.value}'", f'"{node.value}"'}:
        raise ValueError(f"{label} requires an ordinary literal without anchors, tags or escapes")
    return start + int(node.style is not None)


_SPACE = r"(?:[ \t]|\\\r?\n)+"
_OPTION = re.compile(rf"""{_SPACE}(?P<name>--[a-z-]+)(?:(?:=|{_SPACE})(?P<quote>['"]?)(?P<value>[a-zA-Z0-9.=:+-]+)(?P=quote))?""")
_FLAGS = {"--no-config", "--isolated", "--managed-python"}


def _script_argument(node: ScalarNode, tail: str, *, shell: bool) -> bool:
    """Accept only a script placeholder or one quoted, terminated stdin document."""
    if shell:
        return re.fullmatch(r"""[ \t]+(["']?)\{0\}\1\s*""", tail) is not None
    header = re.match(r"""[ \t]+-[ \t]+<<[ \t]*(["'])([a-zA-Z_]\w*)\1[ \t]*\r?\n""", tail)
    if node.style != "|" or header is None:
        return False
    # YAML removes the block indent and normalizes line breaks. The first
    # closing delimiter must end the command. Leave the Python body opaque.
    lines = node.value.split("\n")
    for index, line in enumerate(lines):
        if line == header[2]:
            return not any(rest.strip() for rest in lines[index + 1 :])
    return False


def _command(text: str, node: ScalarNode, *, shell: bool, label: str, uv: Span) -> Runner:
    # Parse only a literal command prefix. Never interpret the job's Python or pass
    # arbitrary flags, expressions or environment settings to the resolution probe.
    start, end = _span(node)
    if node.style == "|":
        start = text.index("\n", start) + 1
        start = end - len(text[start:end].lstrip())
    else:
        start = _literal(node, text, label)
        end = start + len(node.value)
    command = text[start:end]
    if not command.startswith("uvx "):
        raise ValueError(f"{label}: missing or ambiguous isolated uvx command")
    options: dict[str, tuple[str, Span]] = {}
    position = len("uvx")
    while match := _OPTION.match(command, position):
        name = match["name"]
        if name in options:
            raise ValueError(f"{label}: ambiguous uvx option {name}")
        value = match["value"]
        if name in _FLAGS:
            # A valueless flag may be followed by another flag or the executable.
            position = match.end("name")
            options[name] = ("", (0, 0))
        elif name in {"--python", "--exclude-newer", "--from"} and value:
            position = match.end()
            options[name] = (value, (start + match.start("value"), start + match.end("value")))
        else:
            raise ValueError(f"{label}: unsupported isolated uvx option {name}")
    interpreter = re.match(rf"{_SPACE}python[ \t]+-I", command[position:])
    if not _FLAGS.union({"--from", "--exclude-newer"}) <= options.keys() or not interpreter:
        raise ValueError(f"{label}: require isolated uvx --no-config --isolated --managed-python --exclude-newer ... --from ... python -I")
    if not _script_argument(node, command[position + interpreter.end() :], shell=shell):
        raise ValueError(f"{label}: isolated python -I requires one script placeholder or a quoted stdin document")
    requirement, span = options["--from"]
    if not requirement.startswith(PACKAGE + "==") or not STABLE.fullmatch(requirement.removeprefix(PACKAGE + "==")):
        raise ValueError(f"{label}: expected an exact {PACKAGE} requirement")
    cutoff, cutoff_span = options["--exclude-newer"]
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z", cutoff):
        raise ValueError(f"{label}: require a literal UTC --exclude-newer timestamp")
    datetime.fromisoformat(cutoff)
    python = options["--python"][0] if "--python" in options else None
    if python is not None and not re.fullmatch(r"3\.[0-9]+(?:\.[0-9]+)?", python):
        raise ValueError(f"{label}: require a literal managed Python version")
    return Runner(uv, span, cutoff_span, python)


def _check_variable(key: str, label: str) -> None:
    if key.upper().startswith(("UV_", "PYTHON")) or key.upper() in {"VIRTUAL_ENV", "CONDA_PREFIX"}:
        raise ValueError(f"{label}: {key} conflicts with isolated uvx resolution")


def _check_environment(fields: dict[str, Node], path: Path, label: str) -> None:
    """Reject workflow overrides that would change the source or interpreter probed locally."""
    if "env" not in fields:
        return
    for key in workflow_uses._mapping(fields["env"], path):
        _check_variable(key, label)


def _runner_arguments(text: str) -> Iterator[str]:
    """Split ProcessStartInfo.Arguments as used by the Actions runner on Linux."""
    # The runner passes a single argument string to .NET, without a shell.
    # Only double quotes group words. Backslashes escape only before a quote.
    index = 0
    while index < len(text):
        if text[index] in " \t":
            index += 1
            continue
        word = []
        quoted = False
        while index < len(text) and (quoted or text[index] not in " \t"):
            start = index
            while index < len(text) and text[index] == "\\":
                index += 1
            count = index - start
            if text.startswith('"', index):
                word.append("\\" * (count // 2))
                index += 1
                if count % 2:
                    word.append('"')
                elif quoted and text.startswith('"', index):
                    word.append('"')
                    index += 1
                else:
                    quoted = not quoted
            elif count:
                word.append(text[start:index])
            else:
                word.append(text[index])
                index += 1
        yield "".join(word)


# docker container create options taking a separate value. Consume that value
# even when it resembles a flag. Unknown switches must not hide a following -e.
_DOCKER_VALUE_FLAGS = frozenset(
    """
    add-host annotation attach blkio-weight blkio-weight-device cap-add cap-drop cgroup-parent cgroupns cidfile cpu-count
    cpu-percent cpu-period cpu-quota cpu-rt-period cpu-rt-runtime cpu-shares cpus cpuset-cpus cpuset-mems device device-cgroup-rule
    device-read-bps device-read-iops device-write-bps device-write-iops dns dns-option dns-search domainname entrypoint expose gpus
    group-add health-cmd health-interval health-retries health-start-interval health-start-period health-timeout hostname
    io-maxbandwidth io-maxiops ip ip6 ipc isolation label label-file link link-local-ip log-driver log-opt mac-address memory
    memory-reservation memory-swap memory-swappiness mount name network network-alias oom-score-adj pid pids-limit platform
    publish pull restart runtime security-opt shm-size stop-signal stop-timeout storage-opt sysctl tmpfs ulimit umask user
    userns uts volume volume-driver volumes-from workdir
    """.split()
)


def _check_container_options(node: Node, label: str) -> None:
    """Inspect Docker environment flags without expanding expressions or reading files."""
    if not isinstance(node, ScalarNode) or "${{" in node.value:
        raise ValueError(f"{label}: require literal container options")
    options = _runner_arguments(node.value)
    for option in options:
        flag, separator, value = option.partition("=")
        if flag == "--env-file":
            raise ValueError(f"{label}: cannot verify container --env-file during isolated uvx resolution")
        if flag == "--env":
            assignment = value if separator else next(options, "")
        elif short := re.match(r"-[itPq]*([acehlmpuvw])", option):
            # After boolean switches the first value-taking flag owns the rest.
            value = option[short.end() :]
            assignment = value.removeprefix("=") if value else next(options, "")
            if short[1] != "e":
                continue
        else:
            if not separator and option.startswith("--") and option[2:] in _DOCKER_VALUE_FLAGS:
                next(options, None)
            continue
        key = assignment.partition("=")[0]
        if not key or key.startswith("-"):
            raise ValueError(f"{label}: expected a container environment variable name")
        _check_variable(key, label)


def _runner(path: Path, text: str, job: dict[str, Node], shared: set[int], uses: dict[int, workflow_uses.Use], label: str) -> Runner:
    _check_environment(job, path, label)
    container = job.get("container")
    if isinstance(container, MappingNode):
        fields = workflow_uses._mapping(container, path)
        _check_environment(fields, path, label)
        if "options" in fields:
            _check_container_options(fields["options"], label)
    steps = job.get("steps")
    if not isinstance(steps, SequenceNode) or "uses" in job:
        raise ValueError(f"{label}: expected checkout-free runner steps")
    version = None
    command = None
    for step in steps.value:
        fields = workflow_uses._mapping(step, path)
        if "uses" in fields:
            use = uses[id(fields["uses"])]
            if use.external is None or use.external.action == "actions/checkout":
                raise ValueError(f"{label}: require a checkout-free job without local or container actions")
            if use.external.action == "astral-sh/setup-uv":
                if version is not None or not workflow_uses.SHA.fullmatch(use.external.ref):
                    raise ValueError(f"{label}: require exactly one SHA-pinned setup-uv")
                inputs = workflow_uses._mapping(fields["with"], path) if "with" in fields else {}
                scalar = _scalar(inputs.get("version"), shared, f"{label} setup-uv version")
                if not STABLE.fullmatch(scalar.value):
                    raise ValueError(f"{label}: require one exact setup-uv version")
                for name in inputs:
                    if name.casefold() in {"version-file", "python-version", "python-arch"}:
                        raise ValueError(f"{label}: setup-uv {name} conflicts with isolated uvx resolution")
                offset = _literal(scalar, text, label)
                version = (offset, offset + len(scalar.value))
        # With a custom uvx shell, run contains Python, not a second command.
        for key in ("shell", "run"):
            node = fields.get(key)
            if not isinstance(node, ScalarNode) or "uvx" not in node.value:
                continue
            if command is not None or version is None or "run" not in fields:
                raise ValueError(f"{label}: require one unambiguous isolated command after setup-uv")
            _check_environment(fields, path, label)
            command = _command(text, _scalar(node, shared, label), shell=key == "shell", label=label, uv=version)
            break
    if command is None:
        raise ValueError(f"{label}: missing isolated uvx command")
    return command


def targets(path: Path, text: str, declarations: tuple[SupplierWorkflow, ...]) -> tuple[list[Runner], list[workflow_uses.Use]]:
    """Select exact jobs and reject shared or competing target nodes before resolution."""
    shared: set[int] = set()
    top = workflow_uses._document(path, text, shared=shared)
    uses = {id(item.node): item for item in workflow_uses._references(path, top, shared)}
    jobs = workflow_uses._mapping(top["jobs"], path) if "jobs" in top else {}
    runners: list[Runner] = []
    callers: list[workflow_uses.Use] = []
    for item in declarations:
        label = f"{path}: jobs.{item.job}"
        if item.job not in jobs or sum(name.casefold() == item.job.casefold() for name in jobs) != 1:
            raise ValueError(f"{label}: missing or ambiguous job")
        job = workflow_uses._mapping(jobs[item.job], path)
        if item.reusable is None:
            _check_environment(top, path, label)
            runners.append(_runner(path, text, job, shared, uses, label))
            continue
        identity = f"{REPOSITORY}/.github/workflows/{item.reusable}"
        use = uses.get(id(job.get("uses")))
        if "steps" in job or use is None or use.external is None or use.external.action != identity:
            raise ValueError(f"{label}: expected a reusable call to {identity}")
        callers.append(use)
    return runners, callers
