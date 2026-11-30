"""Update the main Python project and explicitly declared independent uv projects."""

import shutil
import sys
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from dataclasses import replace
from importlib.metadata import Distribution
from pathlib import Path

from packaging.utils import canonicalize_name

from research_repo_tools import config, dependencies, files, python_baseline, python_locks, python_resolution, python_tools, toolchain, toolchain_config
from research_repo_tools._venv_config import environment_site_packages
from research_repo_tools.dependency_policy import project_manifests
from research_repo_tools.process import run_command_live, run_safe_command
from research_repo_tools.release_policy import relative_path


def _projects(settings: config.Config, *, adopt_supplier: bool) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Identify independent lock roots and manifests sharing the supplier workspace lock."""
    root = settings.root.resolve()
    main = settings.path(settings.deps.pyproject)
    if not main.is_relative_to(root):
        raise ValueError(f"Python update manifest must be inside the repository: {main}")
    relative_path(main.relative_to(root).as_posix())
    projects = [main.parent]
    for name in settings.deps.python_projects:
        try:
            relative_path(name)
        except ValueError as error:
            raise ValueError(f"deps.python-projects: {error}") from error
        projects.append(root / name)
    workspace: tuple[Path, ...] = ()
    seen: set[str] = set()
    for project in projects:
        if not project.is_relative_to(root):
            raise ValueError(f"Python update project must be inside the repository: {project}")
        identity = project.as_posix().casefold()
        if identity in seen:
            raise ValueError(f"duplicate Python update project: {project}")
        seen.add(identity)
        path = root
        for part in project.relative_to(root).parts:
            path /= part
            if path.is_symlink() or path.is_junction():
                raise ValueError(f"Python update project must not traverse links: {path}")
        for name in ("pyproject.toml", "uv.lock", ".python-version", ".venv"):
            path = project / name
            if path.is_symlink() or path.is_junction():
                raise ValueError(f"Python update target must not be a link: {path}")
        try:
            manifest = dependencies._conventional_manifest(project / "pyproject.toml")
            text = manifest.read_text(encoding="utf-8")
            data = tomllib.loads(text)
            dependencies._python_constraints(dependencies._required_table(data, "project"))
            tool = config._table(data.get("tool", {}), "tool")
            uv = config._table(tool.get("uv", {}), "tool.uv")
            if (adopt_supplier or settings.toolchain.inherit_rust) and project == main.parent and "workspace" in uv:
                workspace = project_manifests(project, "python")
                for member in workspace:
                    python_resolution.validate_git_sources(data if member == manifest else tomllib.loads(member.read_text(encoding="utf-8")))
            else:
                python_resolution.policy(text, project)
            lock = project / "uv.lock"
            python_locks.versions(lock.read_bytes() if lock.exists() else None)
            if (project / ".venv").exists() and not lock.exists():
                raise ValueError("an existing .venv requires uv.lock for recoverable updates")
        except (TypeError, ValueError) as error:
            if project == main.parent:
                raise
            raise ValueError(f"{project.relative_to(root).as_posix()}: {error}") from error
    # Preserve the existing main-manifest and development-group contracts.
    dependencies._conventional_manifest(main)
    dependencies.parse_project(main.read_text(encoding="utf-8"), toolchain=settings.toolchain)
    return tuple(projects), workspace


def _workspace_dev_pins(settings: config.Config, manifest: Path, uv: str, env: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    """Resolve ordinary root dev pins in the actual shared workspace, inside the update transaction."""
    original = manifest.read_bytes()
    text = original.decode("utf-8")
    sources = tomllib.loads(text).get("tool", {}).get("uv", {}).get("sources", {})
    preserve = frozenset(
        name
        for name, entries in sources.items()
        if any(
            isinstance(entry, dict) and entry.keys() & {"git", "path", "url", "workspace"} for entry in (entries if isinstance(entries, list) else [entries])
        )
    )
    _, pins = dependencies.parse_project(text, toolchain=settings.toolchain, preserve=preserve)
    if not pins:
        return {}
    root = manifest.parent
    target = ["--directory", str(root), "--project", str(root)]
    # uv resolves the lower bounds with every member, source mapping, and marker branch still in scope.
    run_safe_command(uv, ["add", "--dev", "--no-sync", "--upgrade", *(f"{pin.name}>={pin.version}" for pin in pins), *target], cwd=root, env=env, timeout=300)
    candidate = manifest.read_bytes()
    resolved = run_safe_command(
        uv,
        ["export", "--frozen", "--only-group", "dev", "--format", "requirements-txt", "--no-hashes", "--no-annotate", "--no-header", *target],
        cwd=root,
        env=env,
        timeout=300,
    )
    latest = dependencies.parse_resolution(resolved.stdout, pins)
    files.replace_many({manifest: original}, expected={manifest: candidate})
    return dependencies._apply_dev_pins(manifest, pins, latest, uv=uv, env=env, toolchain=settings.toolchain, preserve=preserve)


def _rust_sync_scopes(project: Path, workspace: tuple[Path, ...]) -> Iterator[tuple[list[str], bool]]:
    """Yield root and supplier scopes, marking alternatives that uv must check for conflicts."""
    root = project / "pyproject.toml"
    document = tomllib.loads(root.read_text(encoding="utf-8"))
    conflicts = bool(document.get("tool", {}).get("uv", {}).get("conflicts"))
    groups = {"dev"}
    if not conflicts:
        groups.update(python_baseline.declaring_groups(document))
        declared = python_resolution.group_names(document.get("dependency-groups", {}))
        if "tooling" in declared:
            groups.add(declared["tooling"])
    root_args = [arg for name in sorted(groups) for arg in ("--group", name)]
    yield root_args, False

    for manifest in (root, *(member for member in workspace if member != root)):
        member = document if manifest == root else tomllib.loads(manifest.read_text(encoding="utf-8"))
        metadata = member["project"]
        member_groups = python_baseline.declaring_groups(member).keys()
        args = root_args
        if manifest != root:
            root_name = config._string(document["project"].get("name"), "root project.name")
            member_name = config._string(metadata.get("name"), "workspace member project.name")
            args = [*root_args, "--package", root_name, "--package", member_name]
            if member_groups & groups or python_baseline.package_requirements(metadata.get("dependencies", [])):
                yield args, conflicts
        for group in sorted(member_groups - groups):
            yield [*args, "--group", group], conflicts
        for name, requirements in metadata.get("optional-dependencies", {}).items():
            if python_baseline.package_requirements(requirements):
                yield [*args, "--extra", name], conflicts


def _installed_rust_supplier(project: Path, workspace: tuple[Path, ...]) -> Path | None:
    """Locate the installed package or its declared editable workspace source without importing it."""
    site = environment_site_packages(project / ".venv")
    package = site / "research_repo_tools"
    if (package / "rust-toolchain.toml").is_file():
        return package
    for distribution in Distribution.discover(name=python_baseline.PACKAGE, path=[str(site)]):
        origin = distribution.origin
        if origin is not None and getattr(getattr(origin, "dir_info", None), "editable", False) is True:
            directory = Path.from_uri(origin.url)
            manifest = directory / "pyproject.toml"
            if manifest in workspace:
                metadata = tomllib.loads(manifest.read_text(encoding="utf-8"))
                if canonicalize_name(metadata["project"]["name"]) == python_baseline.PACKAGE:
                    return directory
    # Preserve the missing-resource diagnostic for an installed wheel without a compiler pin.
    return package if package.is_dir() else None


def update(settings: config.Config, *, adopt_supplier: str | None = None, promote: str | None = None, versions: str = "", prereleases: bool = False) -> int:
    """Validate all new locks, then sync; restore original declarations on failure."""
    from research_repo_tools.python_promotion import NoSupplyingRelease, check_promoted_installation, check_promoted_lock, plan_promotion, plan_supplier

    if adopt_supplier is not None and promote is not None:
        raise ValueError("choose automatic supplier adoption or explicit Git promotion")
    # Promotion runs from an external controller that can have a different
    # version than either project pin. Keep the project's declared toolchain
    # and defer package identity to the verified promotion and final sync.
    runtime_settings = (
        settings if promote is None else replace(settings, toolchain=replace(settings.toolchain, inherit_python=False, inherit_python_tools=False))
    )
    projects, workspace = _projects(runtime_settings, adopt_supplier=adopt_supplier is not None)
    promotion = None
    promotion_root = None
    selection = adopt_supplier if adopt_supplier is not None else promote
    if selection is not None:
        try:
            promotion = (
                plan_supplier(settings.root, selection, project=projects[0])
                if adopt_supplier is not None
                else plan_promotion(settings.root, selection, versions=versions, prereleases=prereleases)
            )
        except NoSupplyingRelease as reason:
            print(f"Retained {selection}: {reason}.")
            if promote is not None:
                return 0
    if promotion is not None:
        promotion_root = settings.root / promotion.selection.project.directory
        if promotion_root not in projects:
            raise ValueError("promotion must select the main or a declared Python update project")
        environment = promotion_root / ".venv"
        if Path(sys.prefix).resolve().is_relative_to(environment.resolve()):
            raise ValueError("run supplier adoption from an external installed runtime, such as uv run --isolated, so .venv can be restored")
        if environment.exists() and not (environment / "pyvenv.cfg").is_file():
            raise ValueError("promotion requires .venv to be absent or a regular project virtual environment")
    if runtime_settings.toolchain.inherit_python_tools:
        python_tools.check(settings.root, executables=False)
    runtime = toolchain.Runtime(toolchain_config.load(runtime_settings))
    if not toolchain.report(runtime.inspect(), stream=sys.stderr):
        raise ValueError("toolchain is incomplete; run toolchain sync before updating Python projects")
    env = runtime.project_environment()
    # An activated root environment or caller-selected interpreter must not
    # redirect a subproject's lock or replace the root's Python environment.
    for name in ("UV_CONFIG_FILE", "UV_PROJECT_ENVIRONMENT", "UV_PYTHON", "VIRTUAL_ENV"):
        env.pop(name, None)
    uv = settings.executable(settings.deps.uv)
    active_projects = (promotion_root,) if promote is not None and promotion_root is not None else projects
    targets = tuple(project / name for project in active_projects for name in ("pyproject.toml", "uv.lock"))
    planned = dict(promotion.writes) if promotion is not None else {}
    targets = tuple(dict.fromkeys((*targets, *workspace, *planned)))
    rust_pin = settings.root / "rust-toolchain.toml"
    inherit_rust = settings.toolchain.inherit_rust and promote is None
    if inherit_rust:
        if rust_pin.is_symlink() or rust_pin.is_junction() or not rust_pin.is_file():
            raise ValueError("inherit-rust requires a regular rust-toolchain.toml")
        targets += (rust_pin,)
    had_environment = {project: (project / ".venv").exists() for project in active_projects}
    attempted_sync: list[Path] = []
    originals: Mapping[Path, bytes | None] = dict[Path, bytes | None]()

    def sync(project: Path, *, restoring: bool = False) -> Path | None:
        project_env = env | {"UV_PROJECT_ENVIRONMENT": str(project / ".venv")}
        target = ["--directory", str(project), "--project", str(project)]
        rust_project = inherit_rust and project == projects[0]
        default_scope = ["--group", "dev"] if project == projects[0] else []
        scopes = _rust_sync_scopes(project, workspace) if rust_project else ((default_scope, False),)
        diagnostics = []
        for scope, check_conflicts in scopes:
            args = ["sync", "--locked", "--no-active", "--managed-python", *scope, *target]
            if check_conflicts:
                preview = run_safe_command(uv, [*args, "--dry-run"], cwd=project, env=project_env, timeout=600, check=False)
                if preview.returncode:
                    diagnostics.append(preview.stderr.strip())
                    continue
            run_command_live(uv, args, cwd=project, env=project_env, timeout=600)
            if not rust_project:
                return None
            supplier = _installed_rust_supplier(project, workspace)
            if supplier is not None:
                return supplier
        if not restoring:
            message = "inherit-rust requires an installed research-repo-tools supplier compatible with the main project's dev group"
            raise ValueError("\n".join((message, *diagnostics)))
        return None

    try:
        with files.preserve_files(targets) as originals, ExitStack() as environments:
            if promotion is not None:
                files.replace_many(dict(promotion.writes), verify=promotion.snapshot.verify)
            changes = {}
            # Workspace supplier adoption owns only supplier declarations. An ordinary update also owns the root dev pins.
            if workspace and adopt_supplier is None and promote is None:
                manifest = projects[0] / "pyproject.toml"
                changes = _workspace_dev_pins(settings, manifest, uv, env)
                if changes:
                    planned[manifest] = manifest.read_bytes()
            if promote is None and not workspace:
                options = {}
                pin_toolchain = settings.toolchain
                if adopt_supplier is not None:
                    preserve = {python_baseline.PACKAGE}
                    if settings.toolchain.inherit_python_tools:
                        preserve.update(python_tools.TOOLS)
                    options = {"preserve": frozenset(preserve)}
                    if promotion is not None:
                        # The candidate lock enforces the new supplier extras;
                        # the running updater still reports the old profile.
                        pin_toolchain = replace(pin_toolchain, inherit_python=False, inherit_python_tools=False)
                changes = dependencies.update_dev_pins(settings.path(settings.deps.pyproject), uv=uv, toolchain=pin_toolchain, env=env, **options)
            for project in active_projects:
                if promote is None:
                    print(f"Updating Python project: {project}", flush=True)
                    project_env = env | {"UV_PROJECT_ENVIRONMENT": str(project / ".venv")}
                    target = ["--directory", str(project), "--project", str(project)]
                    run_command_live(uv, ["lock", "--upgrade", *target], cwd=project, env=project_env, timeout=300)
                python_locks.require_no_downgrades(originals[project / "uv.lock"], project / "uv.lock")
            if promotion is not None and promotion_root is not None:
                check_promoted_lock(promotion, promotion_root)
            rust_package = None
            for project in active_projects:
                if project == promotion_root:
                    from research_repo_tools.python_adoption import _rebuild_environment

                    environments.enter_context(_rebuild_environment(project / ".venv"))
                else:
                    attempted_sync.append(project)
                supplier = sync(project)
                if supplier is not None:
                    rust_package = supplier
            if promotion is not None and promotion_root is not None:
                check_promoted_installation(promotion, promotion_root)
                if adopt_supplier is not None:
                    from research_repo_tools.python_adoption import _check_tools

                    _check_tools(promotion_root, settings.toolchain.inherit_python_tools)
            if rust_package is not None:
                channel = toolchain_config.shared_rust_channel(rust_package)
                original = originals[rust_pin]
                if original is None or runtime.plan.rust is None:
                    raise ValueError("inherit-rust requires a checked-in rust-toolchain.toml")
                updated = toolchain_config.adopted_rust_pin(original, channel)
                if updated != original:
                    # Cargo tools are keyed by compiler version. Install the new selection
                    # while the original declarations and environment can still be restored.
                    next_plan = replace(runtime.plan, rust=replace(runtime.plan.rust, channel=channel))
                    toolchain.Runtime(next_plan).sync()
                    files.replace_many({rust_pin: updated}, expected={rust_pin: original})
            for manifest in workspace:
                if manifest.read_bytes() != planned.get(manifest, originals[manifest]):
                    raise ValueError(f"workspace manifest changed during supplier update: {manifest}")
    except BaseException as error:
        # Restore environments only after preserve_files has restored the exact
        # original manifests/locks. A failed file rollback retains its backups.
        recovery_errors: list[BaseException] = []
        for project in reversed(attempted_sync):
            try:
                if any((path.read_bytes() if path.exists() else None) != originals[path] for path in targets):
                    raise RuntimeError("original declarations could not be restored; recover retained backups before synchronizing environments")
                if had_environment[project]:
                    sync(project, restoring=True)
                elif (project / ".venv").exists():
                    shutil.rmtree(project / ".venv")
            except BaseException as recovery:
                recovery_errors.append(RuntimeError(f"failed to restore Python environment {project / '.venv'}: {recovery}"))
        if recovery_errors:
            raise BaseExceptionGroup("Python update failed; environment recovery also failed", [error, *recovery_errors]) from None
        raise
    for name, (old, new) in changes.items():
        print(f"Updated {name}: {old} -> {new}")
    if promotion is not None:
        print(f"{'Adopted' if adopt_supplier is not None else 'Promoted'} {selection} to verified PyPI release {promotion.verified.version}")
    return 0
