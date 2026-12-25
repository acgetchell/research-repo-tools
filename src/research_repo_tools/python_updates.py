"""Update the main Python project and explicitly declared independent uv projects."""

import shutil
import stat
import sys
import tomllib
from collections import ChainMap
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from dataclasses import replace
from importlib.metadata import Distribution
from pathlib import Path

from packaging.utils import canonicalize_name

from research_repo_tools import (
    config,
    dependencies,
    dependency_inventory,
    files,
    python_baseline,
    python_locks,
    python_resolution,
    python_tools,
    rust_msrv,
    supplier_workflows,
    toolchain,
    toolchain_config,
)
from research_repo_tools._console import console_text
from research_repo_tools._venv_config import environment_site_packages
from research_repo_tools.dependency_policy import POLICY_FILE, InputSnapshot, load_policy, project_manifests
from research_repo_tools.process import run_command_live, run_safe_command
from research_repo_tools.release_policy import relative_path
from research_repo_tools.toml_source import uv_settings


def _projects(settings: config.Config) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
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
            manifest = dependencies._conventional_manifest(main if project == main.parent else project / "pyproject.toml")
            text = manifest.read_text(encoding="utf-8")
            data = tomllib.loads(text)
            dependencies._python_constraints(dependencies._required_table(data, "project"))
            tool = config._table(data.get("tool", {}), "tool")
            uv = config._table(tool.get("uv", {}), "tool.uv")
            if project == main.parent and "workspace" in uv:
                dependency_inventory.check_uv_configuration(project, root, data, independent=False)
                workspace = project_manifests(project, "python")
                if any(member.parent in projects[1:] for member in workspace):
                    raise ValueError("workspace members must not be declared as independent projects")
                for member in workspace:
                    member_data = data if member == manifest else tomllib.loads(member.read_text(encoding="utf-8"))
                    try:
                        python_resolution.validate_git_sources(member_data)
                        dependency_inventory.requirement_fields(member_data)
                    except ValueError as error:
                        raise ValueError(f"{member.relative_to(root).as_posix()}: {error}") from error
            else:
                python_resolution.policy(text, project, repository=root)
            lock = project / "uv.lock"
            lock_bytes = files._read_if_present(lock)
            python_locks.versions(lock_bytes)
            if lock_bytes is None and files._entry_stat(project / ".venv") is not None:
                raise ValueError("an existing .venv requires uv.lock for recoverable updates")
            if project == main.parent:
                dependencies.parse_project(text, toolchain=settings.toolchain)
        except (TypeError, ValueError) as error:
            if project == main.parent:
                raise
            raise ValueError(f"{project.relative_to(root).as_posix()}: {error}") from error
    return tuple(projects), workspace


def _supplier_sync_scopes(project: Path, workspace: tuple[Path, ...]) -> Iterator[tuple[list[str], bool]]:
    """Yield root and supplier scopes, marking alternatives that uv must check for conflicts."""
    root = project / "pyproject.toml"
    document = tomllib.loads(root.read_text(encoding="utf-8"))
    conflicts = bool(uv_settings(document).get("conflicts"))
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


def _installed_supplier(project: Path, workspace: tuple[Path, ...]) -> Path | None:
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


def _matches_snapshot(path: Path, expected: bytes | None) -> bool:
    """Compare regular-file bytes or absence without reading a replacement link or device."""
    try:
        return stat.S_ISREG(path.lstat().st_mode) and path.read_bytes() == expected
    except FileNotFoundError:
        return expected is None


def _verify_workspace(expected: Mapping[Path, bytes | None]) -> None:
    for manifest, content in expected.items():
        if content is None or not _matches_snapshot(manifest, content):
            raise ValueError(f"workspace manifest changed during supplier update: {manifest}")


def update(
    settings: config.Config,
    *,
    adopt_supplier: str | None = None,
    dry_run: bool = False,
    apply_plan: str | None = None,
    promote: str | None = None,
    versions: str = "",
    prereleases: bool = False,
    config_path: Path | None = None,
) -> int:
    """Preview a supplier plan, apply its reviewed changes or run ordinary maintenance.

    A preview writes nothing. Workflow-only reconciliation leaves the lock
    and environment untouched. Reviewed promotions rebuild only the selected
    project. Ordinary maintenance upgrades all declared projects and applies
    inherited Rust settings. Restore owned declarations on caught failures.
    """
    from research_repo_tools.python_promotion import (
        NoAttestedRelease,
        NoSupplyingRelease,
        check_promoted_installation,
        check_promoted_lock,
        plan_promotion,
        plan_supplier,
    )

    if adopt_supplier is not None and promote is not None:
        raise ValueError("choose automatic supplier adoption or explicit Git promotion")
    if (dry_run or apply_plan is not None) and (adopt_supplier is None or dry_run and apply_plan is not None):
        raise ValueError("choose one supplier adoption mode with --adopt-supplier")
    # Promotion runs from an external controller that can have a different
    # version than either project pin. Keep the project's declared toolchain
    # and defer package identity to the verified promotion and final sync.
    runtime_settings = (
        settings if promote is None else replace(settings, toolchain=replace(settings.toolchain, inherit_python=False, inherit_python_tools=False))
    )
    projects, workspace = _projects(runtime_settings)
    root = settings.root
    workflows = tuple(root / name for name in supplier_workflows.paths(settings)) if adopt_supplier is not None else ()
    captured = None
    if adopt_supplier is not None and (workflows or dry_run or apply_plan is not None):
        captured = InputSnapshot.capture((root / POLICY_FILE, projects[0] / "pyproject.toml", projects[0] / "uv.lock", *workflows))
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
            if isinstance(reason, NoAttestedRelease) or not workflows:
                if apply_plan is not None:
                    raise ValueError("no eligible supplier release for the reviewed plan") from reason
                if dry_run:
                    return 0
                # Retained Git sources have no published pins to reconcile.
                # Ordinary dependency maintenance still runs below.
                captured = None
    planned = dict(promotion.writes) if promotion is not None else {}
    workflow_updates: dict[Path, bytes] = {}

    verified = False

    def verify_adoption() -> None:
        nonlocal verified
        if promotion is not None:
            promotion.verify_inputs()
        if captured is not None:
            supplier_workflows.paths(settings)
            captured.verify()
        verified = True

    def owns_replacement(path: Path) -> bool:
        return verified and path in planned and _matches_snapshot(path, planned[path])

    if adopt_supplier is not None and captured is not None:
        if dry_run and promotion is not None:
            print(console_text(promotion.diff(), sys.stdout), end="")
        workflow_updates = supplier_workflows.managed_changes(
            settings, captured, projects[0] / "pyproject.toml", promotion, source=adopt_supplier, dry_run=dry_run, apply_plan=apply_plan
        )
        planned.update(workflow_updates)
        if dry_run:
            return 0
        if apply_plan is not None and promotion is None:
            # Reconcile secondary pins even when there is no newer release.
            with files.preserve_files(workflow_updates, restore_if=owns_replacement):
                files.replace_many(workflow_updates, verify=verify_adoption)
            return 0
    if promotion is not None:
        promotion_root = settings.root / promotion.selection.project.directory
        if promotion_root not in projects:
            raise ValueError("promotion must select the main or a declared Python update project")
        environment = promotion_root / ".venv"
        if Path(sys.prefix).resolve().is_relative_to(environment.resolve()):
            raise ValueError("run supplier adoption from an external installed runtime, such as uv run --isolated, so .venv can be restored")
        if files._entry_stat(environment) is not None and not (environment / "pyvenv.cfg").is_file():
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
    # A reviewed plan applies only its verified supplier transition. Leave
    # unrelated group, lock and compiler upgrades to the ordinary updater.
    maintenance = promote is None and apply_plan is None
    active_projects = projects if maintenance or promotion_root is None else (promotion_root,)
    targets = tuple(project / name for project in active_projects for name in ("pyproject.toml", "uv.lock"))
    targets = tuple(dict.fromkeys((*targets, *workspace, *planned)))
    rust_pin = settings.root / "rust-toolchain.toml"
    msrv = None
    rust_inputs: dict[str, bytes | None] = {}
    published_cargo: dict[Path, tuple[bytes, bytes]] = {}
    inherit_rust = settings.toolchain.inherit_rust and maintenance
    if inherit_rust:
        if rust_pin.is_symlink() or rust_pin.is_junction() or not rust_pin.is_file():
            raise ValueError("inherit-rust requires a regular rust-toolchain.toml")
        targets += (rust_pin,)
        if settings.toolchain.inherit_rust_msrv:
            msrv = rust_msrv.select(settings)
            # A supplier promotion can repin the source in dependency-sources.toml.
            rust_inputs.update({name: planned.get(settings.root / name, data) for name, data in msrv.inputs.items()})
        else:
            rust_inputs["Cargo.toml"] = toolchain_config.root_cargo_manifest(settings.root)
    had_environment = {project: files._entry_stat(project / ".venv") is not None for project in active_projects}
    attempted_sync: list[Path] = []
    originals: Mapping[Path, bytes | None] = dict[Path, bytes | None]()
    verified_workspace: dict[Path, bytes | None] = {}
    published = False

    def restore_target(path: Path) -> bool:
        # An interrupt in replace_many's final backup cleanup can arrive
        # after the renames but before the maintenance phase starts.
        if not published or path in workflow_updates:
            return owns_replacement(path)
        if path not in verified_workspace:
            return True
        expected = verified_workspace[path]
        return expected != originals[path] and _matches_snapshot(path, expected)

    def sync(project: Path, *, restoring: bool = False) -> Path | None:
        project_env = ChainMap({"UV_PROJECT_ENVIRONMENT": str(project / ".venv")}, env)
        target = ["--directory", str(project), "--project", str(project)]
        rust_project = inherit_rust and project == projects[0]
        needs_supplier = rust_project or (adopt_supplier is not None and project == promotion_root)
        default_scope = ["--group", "dev"] if project == projects[0] else []
        scopes = _supplier_sync_scopes(project, workspace) if needs_supplier else ((default_scope, False),)
        diagnostics = []
        for scope, check_conflicts in scopes:
            args = ["sync", "--locked", "--no-active", "--managed-python", *scope, *target]
            if check_conflicts:
                preview = run_safe_command(uv, [*args, "--dry-run"], cwd=project, env=project_env, timeout=600, check=False)
                if preview.returncode:
                    diagnostics.append(preview.stderr.strip())
                    continue
            run_command_live(uv, args, cwd=project, env=project_env, timeout=600)
            if not needs_supplier:
                return None
            supplier = _installed_supplier(project, workspace)
            if supplier is not None:
                return supplier if rust_project else None
        if not restoring:
            purpose = "inherit-rust" if rust_project else "supplier adoption"
            message = f"{purpose} requires an installed research-repo-tools supplier compatible with the main project's dev group"
            raise ValueError("\n".join((message, *diagnostics)))
        return None

    if promotion is not None:
        promotion.verify_inventory()
    try:
        with files.preserve_files(targets, restore_if=restore_target) as originals, ExitStack() as environments:
            if planned:
                files.replace_many(planned, verify=verify_adoption)
            elif captured is not None:
                verify_adoption()
            published = True
            changes = {}
            policy = load_policy(settings.root)
            inventory = list(dependency_inventory.mapped_tools(settings))
            for project in active_projects:
                manifest = project / "pyproject.toml"
                directory = project.relative_to(settings.root).as_posix()
                project_owners = dependency_inventory.verified_owners(policy, directory)
                members = workspace if project == projects[0] else ()
                manifests = tuple(dict.fromkeys((manifest, *members)))
                owners: dict[Path, Mapping[str, str]] = {manifest: project_owners}
                for path in manifests[1:]:
                    member_owners = dependency_inventory.verified_owners(policy, path.parent.relative_to(settings.root).as_posix())
                    owners[path] = ChainMap(member_owners, project_owners)
                project_toolchain = settings.toolchain if project == projects[0] else config.load(root=project).toolchain
                # A verified workspace supplier promotion owns only its selected declarations.
                if maintenance and not (members and adopt_supplier is not None):
                    pin_toolchain = project_toolchain
                    preserve: set[str] = set()
                    if adopt_supplier is not None:
                        preserve.add(python_baseline.PACKAGE)
                    if promotion is not None and project == promotion_root:
                        if pin_toolchain.inherit_python_tools:
                            preserve.update(python_tools.TOOLS)
                        pin_toolchain = replace(pin_toolchain, inherit_python=False, inherit_python_tools=False)
                    updated_pins = dependencies.update_project_groups(
                        manifest, uv=uv, env=env, toolchain=pin_toolchain, preserve=frozenset(preserve), members=members, owners=owners
                    )
                    changes.update({(key if project == projects[0] else f"{directory} {key}"): value for key, value in updated_pins.items()})
                    if members and updated_pins:
                        planned.update({path: path.read_bytes() for path in members})
                if maintenance:
                    print(f"Updating Python project: {project}", flush=True)
                    project_env = ChainMap({"UV_PROJECT_ENVIRONMENT": str(project / ".venv")}, env)
                    target = ["--directory", str(project), "--project", str(project)]
                    run_command_live(uv, ["lock", "--upgrade", *target], cwd=project, env=project_env, timeout=300)
                python_locks.require_no_downgrades(originals[project / "uv.lock"], project / "uv.lock")
                lock = (project / "uv.lock").read_bytes()
                if directory == "." and policy is not None:
                    dependency_inventory.verify_build_members(policy, lock, originals[project / "uv.lock"])
                locked = python_locks.versions(lock, include_local=True)
                for path in manifests:
                    inventory.extend(
                        f"{path.relative_to(settings.root).as_posix()} {line}" for line in dependency_inventory.declarations(path, locked, owners[path])
                    )
                    tool_settings = project_toolchain if path == manifest else config.load(root=path.parent).toolchain
                    source = (config_path or settings.root / "pyproject.toml").resolve() if path == projects[0] / "pyproject.toml" else path
                    inventory.extend(dependency_inventory.toolchain_declarations(tool_settings, source, settings.root, locked))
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
            expected_workspace = {path: planned.get(path, originals[path]) for path in workspace}
            if rust_package is not None:
                # uv can change manifests during lock or sync. Once verified, only
                # our own still-current edits need rollback during Rust adoption.
                _verify_workspace(expected_workspace)
                # The compiler pin belongs to this update only after we publish it.
                verified_workspace = {**expected_workspace, rust_pin: originals[rust_pin]}
                channel = toolchain_config.shared_rust_channel(rust_package)
                if runtime.plan.rust is None:
                    raise ValueError("inherit-rust requires a checked-in rust-toolchain.toml")
                rust_inputs[rust_pin.name] = originals[rust_pin]
                updates = toolchain_config.rust_adoption_changes(rust_inputs, channel, inherit_msrv=msrv is not None, selection=msrv)
                if rust_pin.name in updates:
                    # Cargo tools are keyed by compiler version. Install the new selection
                    # while the original declarations and environment can still be restored.
                    next_plan = replace(runtime.plan, rust=replace(runtime.plan.rust, channel=channel))
                    toolchain.Runtime(next_plan).sync()

                def verify_rust_inputs() -> None:
                    for name, data in rust_inputs.items():
                        path = settings.root / name
                        # replace_many checks existing bytes only when it has writes.
                        check_snapshot = not updates or data is None
                        if not files._regular_or_missing(path) or (check_snapshot and not _matches_snapshot(path, data)):
                            raise ValueError(f"file changed before publication: {path}")

                if not updates:
                    verify_rust_inputs()
                else:
                    for name in updates:
                        print(console_text(f"Updating {name} to Rust {channel}", sys.stdout), flush=True)
                    expected = {settings.root / name: data for name, data in rust_inputs.items() if data is not None}
                    replacements = {settings.root / name: data for name, data in updates.items()}

                    def prepare_rust_publication() -> None:
                        verify_rust_inputs()
                        # Arm recovery after checking snapshots, before any rename.
                        # Backup cleanup can be interrupted after all writes succeed.
                        for path, data in replacements.items():
                            if path == rust_pin:
                                verified_workspace[path] = data
                            else:
                                published_cargo[path] = (expected[path], data)

                    files.replace_many(replacements, expected=expected, verify=prepare_rust_publication)
            _verify_workspace(expected_workspace)
            if captured is not None:
                for path, original in captured.files:
                    if path in workflows and not _matches_snapshot(path, workflow_updates.get(path, original)):
                        raise ValueError(f"supplier workflow changed during adoption: {path}")
    except BaseException as error:
        # Re-sync existing environments only against their original declarations.
        # A new environment can be removed even when a later user edit is retained.
        recovery_errors: list[BaseException] = []
        for cargo, (original, replacement) in published_cargo.items():
            try:
                if not files._regular_or_missing(cargo):
                    raise ValueError(f"file changed before rollback: {cargo}")
                # The inner transaction may have restored this file already.
                if not _matches_snapshot(cargo, original):
                    files.replace_many({cargo: original}, expected={cargo: replacement})
            except BaseException as recovery:
                recovery_errors.append(recovery)
        for project in reversed(attempted_sync):
            try:
                if had_environment[project]:
                    if any(not _matches_snapshot(path, originals[path]) for path in targets):
                        raise RuntimeError("declarations differ from their original state; inspect the preserved files before synchronizing environments")
                    sync(project, restoring=True)
                elif files._entry_stat(project / ".venv") is not None:
                    shutil.rmtree(project / ".venv")
            except BaseException as recovery:
                recovery.add_note(f"failed to restore Python environment {project / '.venv'}")
                recovery_errors.append(recovery)
        if recovery_errors:
            raise BaseExceptionGroup("Python update failed; environment recovery also failed", [error, *recovery_errors]) from None
        raise
    for line in inventory:
        print(console_text(line, sys.stdout))
    for name, (old, new) in changes.items():
        print(console_text(f"Updated {name}: {old} -> {new}", sys.stdout))
    print("Python dependency resolution and environment synchronization completed.")
    if promotion is not None:
        print(f"{'Adopted' if adopt_supplier is not None else 'Promoted'} {selection} to verified PyPI release {promotion.verified.version}")
    return 0
