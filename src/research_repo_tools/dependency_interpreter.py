"""Find an independently provisioned interpreter for a nested Python lock."""

import os
import platform
import sys
import tempfile
import tomllib
from pathlib import Path

import packaging
from packaging.specifiers import SpecifierSet
from packaging.tags import Tag, parse_tag
from packaging.version import Version

from research_repo_tools._git_checkout import _in_checkout
from research_repo_tools._venv_config import configuration_version, isolated_configuration
from research_repo_tools.dependency_graphs import DependencyGraph
from research_repo_tools.process import resolve_executable, run_command


def project_interpreter(graph: DependencyGraph) -> tuple[str, frozenset[Tag] | None]:
    """Use the trusted verifier or a compatible installed uv-managed base outside the checkout."""
    if graph.root == graph.checkout:
        return sys.executable, None
    # The effective Python range also covers workspaces with a virtual root.
    lock = dict(graph.snapshot.files)[graph.root / "uv.lock"]
    assert lock is not None
    support = SpecifierSet(tomllib.loads(lock.decode("utf-8")).get("requires-python", ""))
    env_root = graph.root / os.environ.get("UV_PROJECT_ENVIRONMENT", ".venv")
    configuration = env_root / "pyvenv.cfg"
    fields = isolated_configuration(configuration.read_text(encoding="utf-8")) if configuration.is_file() else {}
    current = Version(platform.python_version())
    for key in ("version_info", "version"):
        if key not in fields:
            continue
        target = configuration_version(fields[key])
        if len(target.release) < 2:
            raise ValueError(f"{graph.root}: expected the Python major and minor in pyvenv.cfg")
        support &= SpecifierSet(f"=={target}.*" if len(target.release) == 2 else f"=={target}")
    if current in support:
        return sys.executable, None

    # A venv's 'home' is checkout-controlled. It can confirm a selection, but
    # must never choose which interpreter executes in the release verifier.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("UV_") and k.upper() not in {"VIRTUAL_ENV", "CONDA_PREFIX"}}
    env["PATH"] = os.pathsep.join(p for p in os.get_exec_path() if Path(p).is_absolute() and not _in_checkout(Path(p), graph.checkout))
    if store := os.environ.get("UV_PYTHON_INSTALL_DIR"):
        if not Path(store).is_absolute() or _in_checkout(Path(store), graph.checkout):
            raise ValueError("managed Python installations must be outside the checkout")
        env["UV_PYTHON_INSTALL_DIR"] = store
    with tempfile.TemporaryDirectory(prefix="dependency-interpreter-") as temporary:
        cwd = Path(temporary)
        uv = resolve_executable("uv", cwd=cwd, env=env)
        if _in_checkout(uv, graph.checkout):
            raise ValueError("dependency verification requires uv outside the checkout")
        options = ["--offline", "--no-cache", "--no-config", "--no-python-downloads"]
        managed = Path(run_command(uv, ["python", "dir", *options], cwd=cwd, env=env).stdout.strip())
        if not managed.is_absolute() or _in_checkout(managed, graph.checkout):
            raise ValueError("managed Python installations must be outside the checkout")
        path = Path(
            run_command(uv, ["python", "find", "--no-project", "--system", "--managed-python", *options, str(support)], cwd=cwd, env=env).stdout.strip()
        )
        if not path.is_absolute() or not path.resolve(strict=True).is_relative_to(managed.resolve()) or _in_checkout(path, graph.checkout):
            raise ValueError("nested project requires a trusted external managed Python installation")
        if fields and (not Path(fields.get("home", "")).is_absolute() or not path.parent.samefile(fields["home"])):
            raise ValueError(f"{graph.root}: nested environment and managed base Python differ")
        # Load packaging from the verifier, with site initialization disabled.
        # Neither the consumer environment nor its startup hooks enter sys.path.
        probe = "import sys; sys.path.insert(0,sys.argv[1]); from packaging.tags import sys_tags; print(*sys_tags(),sep='\\n')"
        result = run_command(path, ["-I", "-S", "-B", "-c", probe, str(Path(packaging.__file__).resolve().parents[1])], cwd=cwd, env=env)
    return str(path), frozenset(tag for line in result.stdout.splitlines() for tag in parse_tag(line))
