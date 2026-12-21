"""Preview and apply a pinned shared Python migration with recoverable state."""

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from io import StringIO
from pathlib import Path

from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from research_repo_tools import config, files, python_baseline, python_tools, rust_msrv, toolchain, toolchain_config
from research_repo_tools._venv_config import environment_python
from research_repo_tools.config import _table
from research_repo_tools.dependencies import setup_dev_group
from research_repo_tools.dependency_workflows import _pin_python_requirements
from research_repo_tools.process import ExecutableNotFoundError, get_safe_executable, run_safe_command
from research_repo_tools.python_resolution import group_names
from research_repo_tools.release_policy import relative_path
from research_repo_tools.selection import select_files
from research_repo_tools.toml_source import key_line, set_value, string_literal, uv_settings


@dataclass(frozen=True, slots=True)
class PythonAdoptionPlan:
    """Proposed consumer manifest and environment changes bound to the inputs used to plan them."""

    root: Path
    baseline: python_baseline.PythonBaseline
    originals: tuple[tuple[str, bytes | None], ...]
    inventory: tuple[str, ...]
    replacements: tuple[tuple[str, bytes], ...]
    tools: toolchain_config.Toolchain
    groups: tuple[str, ...]
    notebook_group: str | None
    inherit_tools: bool = False

    def __post_init__(self) -> None:
        # Keep the public plan a value snapshot even when an untyped caller
        # supplies lists, and repeat these checks for dataclasses.replace.
        for values in (self.originals, self.replacements, self.inventory, self.groups):
            if not isinstance(values, (tuple, list)):
                raise TypeError("adoption snapshots and selections must be tuples or lists")
        object.__setattr__(self, "originals", tuple(tuple(item) for item in self.originals))
        object.__setattr__(self, "replacements", tuple(tuple(item) for item in self.replacements))
        object.__setattr__(self, "inventory", tuple(self.inventory))
        object.__setattr__(self, "groups", tuple(self.groups))
        for entries, context in ((self.originals, "originals"), (self.replacements, "replacements")):
            names = []
            for name, payload in entries:
                relative_path(name)
                if not isinstance(payload, bytes) and not (context == "originals" and payload is None):
                    raise ValueError(f"adoption {context} require exact bytes")
                names.append(name)
            files.require_distinct_paths(names, f"adoption {context}")
        for name in self.inventory:
            relative_path(name)
        files.require_distinct_paths(self.inventory, "adoption inventory")
        originals = dict(self.originals)
        if set(self.inventory) - originals.keys() or any(originals[name] is None for name in self.inventory):
            raise ValueError("adoption inventory requires captured source bytes")
        if any(name not in originals for name, _ in self.replacements):
            raise ValueError("adoption replacements require a captured source snapshot")
        if any(not isinstance(group, str) or not group or "\0" in group for group in self.groups) or len(self.groups) != len(set(self.groups)):  # ty: ignore[redundant-condition-strict] Runtime boundary also protects untyped callers.
            raise ValueError("adoption groups must be unique nonempty names without NUL")
        if self.notebook_group is not None and self.notebook_group not in self.groups:
            raise ValueError("adoption notebook group must be selected for synchronization")
        if type(self.inherit_tools) is not bool:
            raise TypeError("adoption inherit_tools must be boolean")
        if self.tools.root != self.root:
            raise ValueError("adoption tools must belong to the plan root")

    @property
    def changed_paths(self) -> tuple[str, ...]:
        """List relative paths whose proposed bytes differ from the captured consumer files."""
        before = dict(self.originals)
        return tuple(name for name, value in self.replacements if before.get(name) != value)


def _environment(root: Path, source: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in (os.environ if source is None else source).items()
        if key
        not in {
            "UV_PROJECT",
            "UV_WORKING_DIR",
            "UV_WORKING_DIRECTORY",
            "UV_ENV_FILE",
            "UV_PROJECT_ENVIRONMENT",
            "UV_PYTHON",
            "VIRTUAL_ENV",
            "CONDA_PREFIX",
        }
    }
    env["UV_PROJECT_ENVIRONMENT"] = str(root / ".venv")
    env.setdefault("UV_PYTHON_INSTALL_DIR", str(toolchain_config.home() / "python"))
    return env


def _sync(uv: str, root: Path, request: str, groups: tuple[str, ...], *, check: bool = False, environment: dict[str, str] | None = None):
    arguments = ["sync", "--locked", "--managed-python", "--python", request]
    for group in groups:
        arguments += ["--group", group]
    if check:
        arguments.append("--check")
    return run_safe_command(uv, arguments, cwd=root, env=_environment(root, environment), timeout=3600, check=not check)


def _manifest(text: str, authority: python_baseline.PythonBaseline, old_selector: str, *, inherit_python: bool, inherit_tools: bool) -> tuple[str, str]:
    """Render the adopted manifest and its matching interpreter selector."""
    from research_repo_tools import semgrep_tool

    text = semgrep_tool.adopt_manifest(text)
    if inherit_tools:
        text = python_tools.adopt_manifest(text)
    document = tomllib.loads(text)
    project = _table(document.get("project", {}), "project")
    requirement = python_baseline.reconcile_requirement(project.get("requires-python"), authority)
    selected = _development_selector(old_selector, requirement, authority, inherit_python=inherit_python)
    if problems := python_baseline.target_problems(document, selected):
        raise ValueError("; ".join(problems))
    groups = python_baseline.package_groups(document)
    text, _ = _pin_python_requirements(text, document, python_baseline.PACKAGE, authority.package_version)
    uv = uv_settings(document)
    group_constraints = _table(uv.get("dependency-groups", {}), "tool.uv.dependency-groups")
    names = group_names(group_constraints)
    text = set_value(text, "project", "requires-python", string_literal(requirement))
    selector = _selector_requirement(selected)
    for declared in groups:
        group = names.get(canonicalize_name(declared), declared)
        existing = group_constraints.get(group, {})
        if not isinstance(existing, dict) or set(existing) - {"requires-python"}:
            raise ValueError(f"unsupported uv dependency-group constraints for {group}")
        local = existing.get("requires-python", "")
        if not isinstance(local, str):
            raise ValueError(f"tool.uv.dependency-groups.{group}.requires-python must be a version specifier string")
        constraint = SpecifierSet(local) & SpecifierSet(authority.requirement)
        if (constraint & SpecifierSet(requirement) & SpecifierSet(selector)).is_unsatisfiable():
            raise ValueError(f"tool.uv.dependency-groups.{group}.requires-python conflicts with shared Python; review compatibility before adoption")
        encoded_constraint = string_literal(str(constraint))
        if group in group_constraints:
            try:
                key_line(text, "tool.uv.dependency-groups", group)
            except ValueError:
                text = set_value(text, f"tool.uv.dependency-groups.{string_literal(group)}", "requires-python", encoded_constraint)
                continue
        text = set_value(text, "tool.uv.dependency-groups", group, f"{{ requires-python = {encoded_constraint} }}")
    if not inherit_python and selected == old_selector:
        return text, selected
    # Retire redundant target mirrors while preserving intentional lower targets
    # and all rule/fixture exceptions. Ruff and ty infer from project metadata.
    for table, key, old in (("tool.ruff", "target-version", "py" + old_selector.replace(".", "")), ("tool.ty.environment", "python-version", old_selector)):
        value = document
        for part in table.split("."):
            value = value.get(part, {})
        if value.get(key) == old:
            line = key_line(text, table, key)
            lines = StringIO(text, newline="\n").readlines()
            del lines[line - 1]
            text = "".join(lines)
    return text, selected


def _selector_requirement(selected: str) -> str:
    return f"=={selected}.*" if selected.count(".") == 1 else f"=={selected}"


def _development_selector(old: str, requirement: str, authority: python_baseline.PythonBaseline, *, inherit_python: bool) -> str:
    constraints = SpecifierSet(requirement) & SpecifierSet(authority.requirement)
    if not inherit_python and old and not (constraints & SpecifierSet(_selector_requirement(old))).is_unsatisfiable():
        return old
    if (constraints & SpecifierSet(_selector_requirement(authority.selected))).is_unsatisfiable():
        raise ValueError(
            "project.requires-python excludes shared development Python; retain a compatible local .python-version or review compatibility before adoption"
        )
    return authority.selected


def _inventory(root: Path) -> tuple[str, ...]:
    return select_files(root, exclude=(".venv/**", "target/**", "dist/**", "build/**", "node_modules/**"))


def plan_python_adoption(settings: config.Config) -> PythonAdoptionPlan:
    """Resolve and validate a private candidate; leave source files/environment intact.

    uv may download interpreters and populate caches. The exact executing package
    owns the target; there is no lookup of a newer shared release.
    """
    root = settings.root
    authority = python_baseline.baseline()
    manifest = (root / "pyproject.toml").read_bytes()
    selector = files._read_if_present(root / ".python-version")
    selector_bytes = selector or b""
    text, selected = _manifest(
        manifest.decode("utf-8"),
        authority,
        selector_bytes.decode("utf-8").strip(),
        inherit_python=settings.toolchain.inherit_python,
        inherit_tools=settings.toolchain.inherit_python_tools,
    )
    document = tomllib.loads(text)
    dev = setup_dev_group(document)
    declared_groups = document.get("dependency-groups", {})
    notebook_group = settings.notebooks.group if settings.notebooks.group in declared_groups else None
    groups = tuple(
        sorted(
            set(python_baseline.package_groups(document)) | ({dev} if dev is not None else set()) | ({notebook_group} if notebook_group is not None else set())
        )
    )
    # Reject malformed declarations before Git runs, then reuse the bytes
    # used to plan the migration as the guards for publication.
    tracked = _inventory(root)
    if "pyproject.toml" not in tracked:
        raise ValueError("adoption requires a tracked or nonignored pyproject.toml")
    originals = {"pyproject.toml": manifest, ".python-version": selector}
    msrv = None
    if settings.toolchain.inherit_rust_msrv:
        # Keep ignored Clippy settings and absent mirrors in the snapshot too.
        msrv = rust_msrv.select(settings, tracked=frozenset(tracked))
        originals.update(msrv.inputs)
    for name in sorted(set(tracked) | {"uv.lock"}):
        if name not in originals:
            originals[name] = files._read_if_present(root / name)
    newline = b"\r\n" if b"\r\n" in selector_bytes else b"\n"
    replacements = {"pyproject.toml": text.encode("utf-8")}
    if settings.toolchain.inherit_rust:
        replacements.update(
            toolchain_config.rust_adoption_changes(originals, toolchain_config.shared_rust_channel(), inherit_msrv=msrv is not None, selection=msrv)
        )
    replacements[".python-version"] = selected.encode("ascii") + newline
    uv = get_safe_executable("uv")
    with tempfile.TemporaryDirectory(prefix="research-python-adoption-") as directory:
        candidate = Path(directory).resolve() / root.name
        candidate.mkdir()
        for name, payload in originals.items():
            if payload is not None:
                path = candidate / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload)
                # Build hooks may execute checkout helpers directly. Keep their
                # executable bits while leaving the candidate writable for uv.
                path.chmod(path.stat().st_mode | ((root / name).stat().st_mode & 0o111))
        for name, payload in replacements.items():
            (candidate / name).write_bytes(payload)
        candidate_settings = replace(settings, root=candidate)
        tools = toolchain_config.load(candidate_settings)
        status = toolchain.Runtime(tools).uv_status()
        if not status.ok:
            raise ValueError(f"adoption requires uv {tools.uv}; found {status.actual}")
        run_safe_command(uv, ["lock", "--managed-python", "--python", tools.python_request], cwd=candidate, env=_environment(candidate), timeout=600)
        replacements["uv.lock"] = (candidate / "uv.lock").read_bytes()
        _sync(uv, candidate, tools.python_request, groups, environment=toolchain.Runtime(tools).environment())
        _check_tools(candidate, settings.toolchain.inherit_python_tools)
        if notebook_group is not None:
            python = environment_python(candidate / ".venv")
            run_safe_command(str(python), ["-c", "import ipykernel"], cwd=candidate, env=_environment(candidate), timeout=30)
    return PythonAdoptionPlan(
        root,
        authority,
        tuple(sorted(originals.items())),
        tracked,
        tuple(replacements.items()),
        replace(tools, root=root),
        groups,
        notebook_group,
        settings.toolchain.inherit_python_tools,
    )


def _check_tools(root: Path, inherited: bool) -> None:
    if inherited:
        python = environment_python(root / ".venv")
        env = _environment(root)
        env["PATH"] = str(python.parent) + os.pathsep + env.get("PATH", "")
        # Use the plan's opt-in even when settings came from a separate --config
        # file. Verify with the candidate's installed package and executable PATH.
        run_safe_command(
            str(python),
            ["-c", "from pathlib import Path; from research_repo_tools.python_tools import check; check(Path.cwd())"],
            cwd=root,
            env=env,
            timeout=60,
        )
    document = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    groups = python_baseline.package_groups(document)
    if any("semgrep" in item.extras for entries in groups.values() for item in entries):
        python = environment_python(root / ".venv")
        run_safe_command(
            str(python),
            ["-I", "-c", "from pathlib import Path; from research_repo_tools.semgrep_tool import verify; verify(Path.cwd())"],
            cwd=root,
            env=_environment(root),
            timeout=60,
        )


def _kernel_is_current(root: Path) -> bool:
    """Load the registered spec with the notebook environment's own Jupyter client."""
    environment = root / ".venv"
    python = environment_python(environment)
    kernels = environment / "share/jupyter/kernels"
    name = "research-repo-tools"
    if not (kernels / name / "kernel.json").is_file():
        return False
    probe = (
        "import json, sys\n"
        "from jupyter_client.kernelspec import KernelSpecManager\n"
        "manager = KernelSpecManager(kernel_dirs=[sys.argv[1]])\n"
        "print(json.dumps(manager.get_kernel_spec(sys.argv[2]).argv))"
    )
    try:
        result = run_safe_command(
            str(python), ["-I", "-B", "-X", "utf8", "-c", probe, str(kernels), name], cwd=root, env=_environment(root), timeout=30, check=False
        )
        if result.returncode:
            return False
        argv: object = json.loads(result.stdout)
    except ExecutableNotFoundError, OSError, ValueError, subprocess.TimeoutExpired:
        return False
    if not isinstance(argv, list) or not argv or not isinstance(argv[0], str) or os.path.normcase(argv[0]) != os.path.normcase(python):
        return False
    launcher = ["-m", "ipykernel_launcher", "-f", "{connection_file}"]
    return argv[1:] in (launcher, ["-Xfrozen_modules=off", *launcher])


def apply_python_adoption(plan: PythonAdoptionPlan) -> None:
    """Publish validated declarations and rebuild at the final environment path.

    The old environment is restored at its original path on caught failures.
    Windows callers must use the standalone uvx bootstrap, outside that venv.
    This does not promise a crash-atomic transaction or concurrent-writer lock.
    """
    root = plan.root

    def verify_inventory() -> None:
        if _inventory(root) != plan.inventory:
            raise ValueError("source inventory changed since the adoption plan; prepare a fresh plan")

    def verify_sources() -> None:
        for name, original in plan.originals:
            path = root / name
            if not files._regular_or_missing(path) or files._read_if_present(path) != original:
                raise ValueError(f"{name}: source changed since the adoption plan; prepare a fresh plan")

    verify_inventory()
    verify_sources()
    environment = root / ".venv"
    existing = files._entry_stat(environment) is not None
    if environment.is_symlink() or environment.is_junction() or existing and not (environment / "pyvenv.cfg").is_file():
        raise ValueError("adoption requires .venv to be absent or a regular project virtual environment")
    if Path(sys.prefix).resolve().is_relative_to(environment.resolve()):
        raise ValueError("run adoption through standalone uvx outside the consumer environment, especially on Windows")
    uv = get_safe_executable("uv")
    if not plan.changed_paths and existing and (plan.notebook_group is None or _kernel_is_current(root)):
        if _sync(uv, root, plan.tools.python_request, plan.groups, check=True).returncode == 0:
            _check_tools(root, plan.inherit_tools)
            return
    # Versioned tool installations occur before declaration publication. Old
    # versions remain available if candidate verification or migration fails.
    toolchain.Runtime(plan.tools).sync()
    # Check Git before our own temporary files appear, then check captured
    # bytes and absences after staging, immediately before the first write.
    verify_inventory()
    updates = {root / name: payload for name, payload in plan.replacements}
    published = False
    with files.preserve_files(updates, restore_if=lambda _: published), _rebuild_environment(environment):
        # replace_many owns rollback until it succeeds. Restoring earlier
        # backups on a stale plan would undo the very edit we just detected.
        files.replace_many(updates, verify=verify_sources)
        published = True
        _sync(uv, root, plan.tools.python_request, plan.groups, environment=toolchain.Runtime(plan.tools).environment())
        _check_tools(root, plan.inherit_tools)
        if plan.notebook_group is not None:
            python = environment_python(environment)
            run_safe_command(
                str(python),
                [
                    "-m",
                    "ipykernel",
                    "install",
                    "--prefix",
                    str(environment),
                    "--name",
                    "research-repo-tools",
                    "--display-name",
                    "Research project (locked Python)",
                ],
                cwd=root,
                env=_environment(root),
                timeout=60,
            )


@contextmanager
def _rebuild_environment(environment: Path) -> Generator[None]:
    """Build at the final path while retaining the exact previous environment."""
    backup = environment.with_name(f"{environment.name}.rrt-backup-{secrets.token_hex(8)}") if files._entry_stat(environment) is not None else None
    try:
        if backup is not None:
            environment.rename(backup)
        yield
    except BaseException as error:
        try:
            # A failed rename can leave the original at either path. Only
            # remove an existing environment once its backup is confirmed.
            if backup is None or files._entry_stat(backup) is not None:
                if files._entry_stat(environment) is not None:
                    shutil.rmtree(environment)
                if backup is not None:
                    backup.rename(environment)
        except BaseException as recovery:
            if not (backup is not None and files._confirmed_absent(backup) and environment.is_dir()):
                raise BaseExceptionGroup("Python environment recovery required", [error, files.RecoveryError(environment, backup, recovery)]) from None
        raise
    if backup is not None:
        try:
            shutil.rmtree(backup)
        except OSError:
            print(f"Old environment backup retained at {backup}", file=sys.stderr)
