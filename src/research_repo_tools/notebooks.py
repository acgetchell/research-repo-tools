"""Optional notebook structure, environment, and fresh-kernel execution contract."""

import asyncio
import atexit
import hashlib
import json
import os
import re
import sys
import tempfile
import tomllib
from collections.abc import Generator, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from importlib import import_module
from importlib.metadata import version
from pathlib import Path
from threading import Event
from typing import Any, Literal

from research_repo_tools import _strict_json, files, toolchain, toolchain_config
from research_repo_tools._diagnostics import workflow_diagnostic
from research_repo_tools._python_probe import isolated_args
from research_repo_tools._venv_config import environment_python
from research_repo_tools.config import Config, notebook_output_policy
from research_repo_tools.process import run_safe_command

KERNEL = "research-repo-tools"
CELL_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def dependency(name: str):
    """Import an optional notebook dependency or explain how to install it."""
    try:
        return import_module(name)
    except ImportError as error:
        if not isinstance(error, ModuleNotFoundError) or error.name != name.partition(".")[0]:
            raise RuntimeError(f"Failed to import {name!r} for research-repo-tools[notebooks]: {error}") from error
        raise RuntimeError(
            f"Notebook dependency {name!r} is unavailable; declare research-repo-tools[notebooks] in the notebook dependency group and run notebooks sync."
        ) from error


@dataclass(frozen=True)
class Notebook:
    """A parsed notebook paired with its path and original bytes for guarded updates."""

    path: Path
    original: bytes
    node: "NotebookNode"


# Dataclasses looks up even string field annotations while building Notebook.
# Bind the optional type afterwards so only explicit type resolution imports it.
lazy from nbformat import NotebookNode  # noqa: E402


@dataclass(frozen=True)
class NotebookExecution:
    """One execution's artifacts and schema-1 report, including cell failures."""

    source: Path
    notebook_path: Path
    report_path: Path
    report: dict[str, Any]

    @property
    def returncode(self) -> int:
        """Return zero for a passing notebook report and one for any other reported status."""
        return 0 if self.report["status"] == "passed" else 1


def _check_unicode(raw: object) -> None:
    pending = [raw]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            if re.search(r"[\ud800-\udfff]", value):
                raise ValueError("unpaired Unicode surrogate in notebook JSON")
        elif isinstance(value, dict):
            pending.extend(value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


def read_raw(path: Path) -> tuple[bytes, dict[str, Any]]:
    """Read unambiguous JSON without conversion, normalization, or ID generation."""
    original = path.read_bytes()
    try:
        raw = _strict_json.loads(original.decode("utf-8"))
        _check_unicode(raw)
        if not isinstance(raw, dict) or type(raw.get("nbformat")) is not int or raw["nbformat"] != 4:
            raise ValueError("expected nbformat 4")
        if not isinstance(raw.get("cells"), list):
            raise ValueError("cells must be an array")
        return original, raw
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{path}: {error}") from error


def load(path: Path) -> Notebook:
    """Validate without nbformat's implicit ID repair or version conversion."""
    nbformat = dependency("nbformat")
    original, raw = read_raw(path)
    try:
        if type(raw.get("nbformat_minor")) is not int or raw["nbformat_minor"] != 5:
            raise ValueError("expected nbformat 4.5 with stable cell IDs")
        cells = raw.get("cells")
        if not isinstance(cells, list):
            raise ValueError("cells must be an array")
        seen: set[str] = set()
        for index, cell in enumerate(cells, 1):
            if not isinstance(cell, dict) or not isinstance(cell_id := cell.get("id"), str) or CELL_ID.fullmatch(cell_id) is None:
                raise ValueError(f"cell {index}: expected an existing 1-64 character ASCII cell ID")
            if cell_id in seen:
                raise ValueError(f"cell {index}: duplicate cell ID {cell_id!r}")
            seen.add(cell_id)
        # The schema validator, unlike reads()/validate(), never normalizes IDs.
        validator = nbformat.validator.get_validator(version=4, version_minor=5)
        if validator is None:
            raise RuntimeError("nbformat 4.5 validator is unavailable")
        try:
            validator.validate(raw)
        except nbformat.ValidationError as error:
            raise ValueError(f"invalid notebook structure: {error.message}") from error
        # Stored notebooks may encode multiline sources/output text as lists.
        # Decode those representations only after strict validation has ruled
        # out ID repair, schema conversion, and malformed source state.
        return Notebook(path.resolve(), original, nbformat.reads(original.decode("utf-8"), as_version=4))
    except (ValueError, UnicodeError) as error:
        raise ValueError(f"{path}: {error}") from error


def selected_paths(paths: Iterable[Path]) -> list[Path]:
    """Require explicitly selected existing notebooks and reject aliases to the same file."""
    resolved = list(files._validate_distinct_paths(tuple(paths)))
    if not resolved:
        raise ValueError("select at least one notebook explicitly")
    for path in resolved:
        if path.suffix != ".ipynb" or not path.is_file():
            raise ValueError(f"selected notebooks must be existing .ipynb files: {path}")
    return resolved


def selected(paths: Iterable[Path]) -> list[Notebook]:
    """Load and validate explicitly selected notebook files."""
    return [load(path) for path in selected_paths(paths)]


def generated_state(node: "NotebookNode") -> bool:
    """Detect widget state, code outputs, execution counts, or timing metadata in a notebook."""
    return "widgets" in node.metadata or any(
        cell.cell_type == "code" and (cell.outputs or cell.execution_count is not None or "execution" in cell.metadata) for cell in node.cells
    )


def clear_node(node: "NotebookNode") -> None:
    """Remove generated execution and widget state from the supplied notebook in place."""
    node.metadata.pop("widgets", None)
    for cell in node.cells:
        if cell.cell_type == "code":
            cell.outputs = []
            cell.execution_count = None
            cell.metadata.pop("execution", None)


def serialize(node: "NotebookNode") -> bytes:
    """Encode a notebook as UTF-8 JSON with a trailing LF."""
    return (json.dumps(node, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def check(paths: Iterable[Path], *, outputs: Literal["clear", "preserve"] = "clear") -> None:
    """Validate the selected notebooks and enforce the requested generated-output policy."""
    outputs = notebook_output_policy(outputs)
    notebooks = selected(paths)
    for notebook in notebooks:
        if outputs == "clear" and generated_state(notebook.node):
            raise ValueError(f"{notebook.path}: generated outputs, counts, timing, or widget state must be cleared")
        print(f"OK checked {notebook.path}")


def clear(paths: Iterable[Path]) -> None:
    """Clear generated state and publish the changed notebooks only if their original bytes still match."""
    notebooks = selected(paths)
    updates = {}
    for notebook in notebooks:
        if generated_state(notebook.node):
            clear_node(notebook.node)
            updates[notebook.path] = serialize(notebook.node)
    files.replace_many(updates, expected={notebook.path: notebook.original for notebook in notebooks})
    for notebook in notebooks:
        print(f"OK {'cleared' if notebook.path in updates else 'already clean'} {notebook.path}")


def _jupyter_directories(scratch: Path) -> dict[str, str]:
    """Create private Jupyter and plotting directories for one launch."""
    paths = {}
    for key in ("IPYTHONDIR", "MPLCONFIGDIR", "JUPYTER_CONFIG_DIR", "JUPYTER_DATA_DIR", "JUPYTER_RUNTIME_DIR"):
        directory = scratch / key.lower()
        directory.mkdir()
        paths[key] = str(directory)
    return paths


def project_environment(root: Path) -> Path:
    """Resolve the configured uv environment path relative to the consumer root."""
    path = Path(os.environ.get("UV_PROJECT_ENVIRONMENT") or ".venv")
    return (root / path).resolve()


def runtime(settings: Config) -> toolchain.Runtime:
    """Require the selected uv version, declared notebook group, and consumer lockfile."""
    result = toolchain.Runtime(toolchain_config.load(settings))
    uv = result.uv_status()
    if not uv.ok:
        raise ValueError(f"uv {result.plan.uv} must be installed for notebooks; found {uv.actual}")
    document = tomllib.loads((settings.root / "pyproject.toml").read_text(encoding="utf-8"))
    groups = document.get("dependency-groups", {})
    if not isinstance(groups, dict) or settings.notebooks.group not in groups:
        raise ValueError(f"declare the notebook dependency group {settings.notebooks.group!r} in pyproject.toml")
    if not (settings.root / "uv.lock").is_file():
        raise ValueError("notebook commands require the consumer's uv.lock")
    return result


def _notebook_environment(managed: toolchain.Runtime) -> dict[str, str]:
    """Keep the consumer's project selection independent of the tooling launcher."""
    env = managed.project_environment()
    for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "UV_ACTIVE", "UV_FROZEN", "UV_NO_SYNC", "UV_NO_PROJECT", "UV_NO_MANAGED_PYTHON", "UV_PYTHON"):
        env.pop(key, None)
    return env


def _kernel_install_args(environment: Path) -> list[str]:
    """Run the installed ipykernel even when the project contains ipykernel.py."""
    return isolated_args("-m", "ipykernel", "install", "--prefix", str(environment), "--name", KERNEL, "--display-name", "Research project (locked Python)")


def sync(settings: Config) -> None:
    """Synchronize the locked notebook group and install its environment-local kernel."""
    managed = runtime(settings)
    environment = project_environment(settings.root)
    if managed.plan.rust is not None and not all(status.ok for status in managed.rust_statuses()):
        raise ValueError("managed Rust is incomplete; run setup before synchronizing notebook dependencies")
    env = _notebook_environment(managed)
    uv = managed.uv_status().path
    run_safe_command(
        uv,
        ["sync", "--locked", "--managed-python", "--group", "dev", "--group", settings.notebooks.group],
        cwd=settings.root,
        env=env,
        timeout=3600,
        capture_output=False,
    )
    python = environment_python(environment)
    run_safe_command(
        str(python),
        _kernel_install_args(environment),
        cwd=settings.root,
        env=env,
        timeout=60,
        capture_output=False,
    )


@contextmanager
def _kernel_socket_directory() -> Generator[str]:
    """Choose a private directory whose five Jupyter channel names fit a Unix socket address."""
    limit = dependency("zmq").IPC_PATH_MAX_LEN
    parents = dict.fromkeys((tempfile.gettempdir(), "/tmp"))
    for parent in parents:
        try:
            sockets = tempfile.TemporaryDirectory(prefix="rrt-", dir=parent)
        except OSError:
            continue
        with sockets as directory:
            # Jupyter numbers the five channels from 1 in a fresh directory.
            # PyZMQ encodes the endpoint as UTF-8 before handing it to libzmq.
            try:
                endpoint = (Path(directory) / "kernel-5").as_posix().encode("utf-8")
            except UnicodeEncodeError:
                continue
            if len(endpoint) <= limit:
                yield directory
                return
    raise OSError(f"Cannot create a kernel socket under {', '.join(map(repr, parents))}. Set TMPDIR to a short writable path (socket limit {limit} bytes).")


def _execute(node: NotebookNode, *, cwd: Path, timeout: int, env: dict[str, str], progress: list[int]) -> None:
    """Run the notebook on a worker-owned event loop and wait for worker cleanup if the caller is interrupted."""
    # Own a loop without reading/replacing the process-wide asyncio policy or
    # caller's current loop. PyZMQ needs socket readers on Windows. The local
    # Jupyter provisioner starts the kernel via Popen, not asyncio subprocesses.
    # A worker also supports synchronous callers already running an event loop
    # and keeps nbclient's signal registration away from the main thread.
    cancelled = Event()
    active: list[tuple[asyncio.AbstractEventLoop, asyncio.Task[None]]] = []
    failures: list[BaseException] = []

    def run():
        try:
            # Acquire the loop only after submission succeeds, on its owner thread.
            # Jupyter releases its probed TCP ports before the child binds them.
            # Private Unix sockets avoid collisions between concurrent kernels.
            sockets = _kernel_socket_directory() if os.name == "posix" else nullcontext(None)
            with sockets as socket_dir, asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                loop = runner.get_loop()
                task = loop.create_task(_execute_async(node, cwd=cwd, timeout=timeout, env=env, progress=progress, socket_dir=socket_dir))
                active.append((loop, task))
                # Publishing the handles before checking closes the startup race:
                # the caller either schedules cancellation or this check sees it.
                if cancelled.is_set():
                    task.cancel()
                runner.run(task)
        except BaseException as error:
            failures.append(error)
            raise

    try:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="notebook-execution") as worker:
            try:
                result = worker.submit(run)
                result.result()
            except BaseException:
                cancelled.set()
                if active:
                    loop, task = active[0]
                    if not task.done():
                        try:
                            loop.call_soon_threadsafe(task.cancel)
                        except RuntimeError:
                            if not loop.is_closed():
                                raise
                # Executor exit waits for cleanup, even if submit was interrupted.
                raise
    except BaseException as error:
        if failures and failures[0] is not error and not isinstance(failures[0], asyncio.CancelledError):
            raise BaseExceptionGroup("notebook caller and worker cleanup failed", [error, failures[0]]) from None
        raise


async def _execute_async(node: NotebookNode, *, cwd: Path, timeout: int, env: dict[str, str], progress: list[int], socket_dir: str | None) -> None:
    """Execute cells in the project kernel, track the current cell index, and shut down the kernel on exit."""
    nbclient = dependency("nbclient")
    kernelspec = dependency("jupyter_client.kernelspec")
    manager = dependency("jupyter_client.manager")
    dependency("ipykernel")

    class ProjectKernel(kernelspec.KernelSpecManager):
        def get_kernel_spec(self, kernel_name):
            return kernelspec.KernelSpec(
                argv=[sys.executable, "-m", "ipykernel_launcher", "-f", "{connection_file}"],
                display_name="Research project (locked Python)",
                language="python",
            )

    def starting(cell, cell_index, **kwargs):
        progress[:] = [cell_index]

    # Supply a kernel manager with an explicit interpreter, bypassing ambient
    # kernelspec lookup and notebook metadata. Never register a global kernel.
    km = manager.AsyncKernelManager(
        kernel_name=KERNEL,
        kernel_spec_manager=ProjectKernel(),
        connection_file=str(Path(env["JUPYTER_RUNTIME_DIR"]) / "kernel.json"),
        **({"transport": "ipc", "ip": str(Path(socket_dir) / "kernel")} if socket_dir is not None else {}),
    )
    skip_tag = "research-repo-tools-never-skip"
    while any(skip_tag in cell.metadata.get("tags", []) for cell in node.cells):
        skip_tag += "-"
    client = nbclient.NotebookClient(
        node,
        km=km,
        # nbclient supplies this default only for standard Python kernel names.
        # Our project kernel must also avoid a disk history database on Windows.
        extra_arguments=["--HistoryManager.hist_file=:memory:"],
        timeout=timeout,
        startup_timeout=60,
        allow_errors=False,
        force_raise_errors=True,
        skip_cells_with_tag=skip_tag,
        record_timing=False,
        store_widget_state=False,
        on_cell_start=starting,
    )
    # A caller-supplied manager requires explicit cleanup ownership.
    execution_error = None
    try:
        # Keep shutdown outside nbclient's context so it cannot replace a cell
        # failure before we can retain both the execution and cleanup errors.
        await client.async_execute(cwd=str(cwd), env=env, cleanup_kc=False)
        progress.clear()  # Any subsequent shutdown failure belongs to the kernel.
    except BaseException as error:
        execution_error = error
        raise
    finally:
        # nbclient registers an atexit fallback before startup. Own shutdown in
        # this loop, including partial startup, without leaving a callback that
        # targets the loop after its owner closes it.
        atexit.unregister(client._cleanup_kernel)
        if client.km is not None:
            try:
                await client._async_cleanup_kernel()
            except BaseException as error:
                if execution_error is not None:
                    raise BaseExceptionGroup("notebook execution and kernel cleanup failed", [execution_error, error]) from None
                raise


def execute(settings: Config, paths: Iterable[Path], *, cwd: str | None = None, output_dir: str | None = None, timeout: int | None = None) -> int:
    """Run the selected notebooks and return one if any execution fails."""
    return int(any(result.returncode for result in _execute_reports(settings, paths, cwd=cwd, output_dir=output_dir, timeout=timeout)))


def _execution_diagnostic(error: BaseException, timeout: int) -> str:
    """Keep nbclient's cell source, output and traceback in the executed notebook."""
    from nbclient.exceptions import CellExecutionError, CellTimeoutError

    if isinstance(error, BaseExceptionGroup):
        return "; ".join(_execution_diagnostic(child, timeout) for child in error.exceptions)
    if isinstance(error, CellTimeoutError):
        return f"Cell timed out after {timeout} seconds"
    message = f"{error.ename}: {error.evalue}" if isinstance(error, CellExecutionError) else str(error)
    return workflow_diagnostic(message, single_line=True)


def _execute_reports(
    settings: Config,
    paths: Iterable[Path],
    *,
    cwd: str | None = None,
    output_dir: str | None = None,
    timeout: int | None = None,
    environment: Path | None = None,
    kernel_env: Mapping[str, str | None] | None = None,
    runtime_dir: Path | None = None,
) -> tuple[NotebookExecution, ...]:
    """Write each executed notebook and its report together, stopping after the first execution failure."""
    options = settings.notebooks
    limit = options.timeout if timeout is None else timeout
    if type(limit) is not int or limit <= 0:
        raise ValueError("notebook timeout must be a positive integer")
    working = settings.path(options.cwd if cwd is None else cwd).resolve()
    if not working.is_dir():
        raise ValueError(f"notebook working directory does not exist: {working}")
    destination = settings.path(options.output_dir if output_dir is None else output_dir).resolve()
    notebooks = selected(paths)
    root = settings.root.resolve()
    for notebook in notebooks:
        if not notebook.path.is_relative_to(root):
            raise ValueError(f"notebook must be inside the consumer root: {notebook.path}")
        if destination == notebook.path.parent or destination.is_relative_to(notebook.path.parent):
            raise ValueError(f"notebook output directory must be outside source directory {notebook.path.parent}")
    targets = [destination / notebook.path.relative_to(root) for notebook in notebooks]
    reports = [target.with_suffix(".report.json") for target in targets]
    # Resolve existing symlink parents before execution; artifacts cannot alias
    # any source, even through another selected notebook's output path.
    for target in [*targets, *reports]:
        if not target.resolve().is_relative_to(destination) or target.is_symlink():
            raise ValueError(f"unsafe notebook artifact path: {target}")
        if target.exists() and not target.is_file():
            raise ValueError(f"notebook artifact is not a regular file: {target}")
        for parent in target.parents:
            if parent.exists() and not parent.is_dir():
                raise ValueError(f"notebook artifact parent is not a directory: {parent}")
    files._validate_distinct_paths([*(notebook.path for notebook in notebooks), *targets, *reports])
    managed = runtime(settings)
    selected_environment = project_environment(root) if environment is None else environment.resolve()
    if Path(sys.prefix).resolve() != selected_environment:
        raise ValueError("execute notebooks through the consumer's locked project environment; run notebook-sync first")
    python = managed._python_probe(sys.executable)
    if not python.ok:
        raise ValueError("the running notebook interpreter does not satisfy the declared Python version")
    for name in ("nbclient", "ipykernel"):
        dependency(name)
    packages = {name: version(name) for name in ("research-repo-tools", "nbclient", "nbformat", "ipykernel")}
    lock_digest = hashlib.sha256((root / "uv.lock").read_bytes()).hexdigest()
    results = []
    for notebook, target, report in zip(notebooks, targets, reports, strict=True):
        clear_node(notebook.node)
        progress: list[int] = []
        failure = None
        with tempfile.TemporaryDirectory(prefix="research-notebook-", dir=runtime_dir) as temporary:
            env = managed.environment() if environment is None else managed._environment(python)
            for key, value in (kernel_env or {}).items():
                # os.environ normalizes Windows names; match that behavior for
                # caller overlays, especially None-valued removals.
                key = key.upper() if os.name == "nt" else key
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
            if environment is not None:
                # Borrow the selected interpreter without changing the caller's
                # process environment or permitting Python startup overrides.
                env.pop("PYTHONHOME", None)
                env.pop("PYTHONPATH", None)
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                env["UV_PROJECT_ENVIRONMENT"] = str(selected_environment)
                env["VIRTUAL_ENV"] = str(selected_environment)
            env.update(_jupyter_directories(Path(temporary)))
            env["MPLBACKEND"] = "Agg"
            try:
                _execute(notebook.node, cwd=working, timeout=limit, env=env, progress=progress)
            except Exception as error:
                # Third-party execution/startup failures all produce a failed
                # report and nonzero status. Interrupts are deliberately excluded.
                failure = {"type": type(error).__name__, "message": _execution_diagnostic(error, limit)}
        cell_index = progress[0] if progress else None
        result = {
            "schema": 1,
            "source": notebook.path.relative_to(root).as_posix(),
            "source_sha256": hashlib.sha256(notebook.original).hexdigest(),
            "lock_sha256": lock_digest,
            "python": {"executable": sys.executable, "version": sys.version.split()[0]},
            "packages": packages,
            "cwd": str(working),
            "timeout": limit,
            "status": "failed" if failure is not None else "passed",
            "failed_cell": None if failure is None or cell_index is None else {"index": cell_index + 1, "id": notebook.node.cells[cell_index].id},
            "error": failure,
        }
        files.replace_many({target: serialize(notebook.node), report: (json.dumps(result, indent=2) + "\n").encode("utf-8")})
        results.append(NotebookExecution(notebook.path, target, report, result))
        if failure is not None:
            print(
                f"{notebook.path}: cell {result['failed_cell']}: {failure['type']}: {failure['message']}\nExecution report: {report}",
                file=sys.stderr,
            )
            break
        print(f"OK executed {notebook.path} -> {target}; report {report}")
    return tuple(results)
