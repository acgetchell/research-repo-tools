"""Exercise the installed maintainer commands on packaged Python and Cargo releases."""

import contextlib
import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import urllib.error
from collections import Counter
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path

import pytest
import tomli_w

from research_repo_tools import cli
from research_repo_tools.evidence import deterministic_json
from research_repo_tools.release_assets import ReleaseTarget
from research_repo_tools.release_evidence import CargoArchivePolicy, PythonDistributionPolicy, PythonEvidencePolicy, create_evidence_manifest
from research_repo_tools.release_receipts import TagPushPolicy
from research_repo_tools.release_validation import ValidationPolicy
from tests.doubles import Recorder, attribute, expected_call, raises, returns, substitute, temporary_mapping
from tests.fixture_environment import cargo_environment, git_environment, uv_environment
from tests.fixtures.receipts import Provider as ReceiptProvider
from tests.fixtures.release_evidence import Provider as EvidenceProvider
from tests.fixtures.release_evidence import interface_policy
from tests.fixtures.wheels import WheelResponse, fixture_wheel
from tests.performance.public_release_target_consumer import REPOSITORY, TAG, BatchGitHubFixture

VERSION = TAG[1:]
WHEEL = f"sample-{VERSION}-py3-none-any.whl"
SDIST = f"sample-{VERSION}.tar.gz"
CRATE = f"sample-{VERSION}.crate"
TOOL = "workflow-tool"
TOOL_WHEEL = f"workflow_tool-{VERSION}-py3-none-any.whl"
TOOL_SDIST = f"workflow_tool-{VERSION}.tar.gz"

# The offline fixture has no registry build dependencies. Its in-tree PEP 517
# backend delegates actual wheel and sdist packaging to the runner's uv.
BACKEND = b"""import subprocess
def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    return subprocess.check_output(["uv", "build-backend", "build-wheel", wheel_directory], text=True).strip()
def build_sdist(sdist_directory, config_settings=None):
    return subprocess.check_output(["uv", "build-backend", "build-sdist", sdist_directory], text=True).strip()
"""


def command(root, *arguments):
    return subprocess.run(arguments, cwd=root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", timeout=120).stdout.strip()


def workflow_environment(work):
    """Isolate Git configuration, Cargo home and the uv cache for release workflow subprocesses."""
    return uv_environment(work / "uv-cache", git_environment(cargo_environment(work / "cargo-home")))


def registry_files(files):
    return [
        {
            "filename": name,
            "packagetype": "bdist_wheel" if name.endswith(".whl") else "sdist",
            "size": len(data),
            "digests": {"sha256": hashlib.sha256(data).hexdigest()},
            "yanked": False,
            "url": f"https://files.pythonhosted.org/packages/fixture/{name}",
        }
        for name, data in files.items()
    ]


def cargo_dependency_policy(root, pyproject, tool_files, crate_path):
    project_name, project_version = ("consumer-tooling", "0.0.0") if crate_path else ("sample", VERSION)
    pyproject["project"] = {"name": project_name, "version": project_version, "requires-python": ">=3.15"}
    pyproject["dependency-groups"] = {"tooling": [f"{TOOL}=={VERSION}"], "build": []}
    pyproject["tool"]["research-repo-tools"]["release"]["published-dependencies"] = [TOOL]
    uploads = {
        item["filename"]: {"url": item["url"], "size": item["size"], "hash": "sha256:" + item["digests"]["sha256"]} for item in registry_files(tool_files)
    }
    lock = {
        "version": 1,
        "revision": 5,
        "requires-python": ">=3.15",
        "package": [
            {
                "name": project_name,
                "version": project_version,
                "source": {"virtual": "."},
                "dev-dependencies": {"build": [], "tooling": [{"name": TOOL}]},
                "metadata": {"requires-dev": {"build": [], "tooling": [{"name": TOOL, "specifier": f"=={VERSION}"}]}},
            },
            {
                "name": TOOL,
                "version": VERSION,
                "source": {"registry": "https://pypi.org/simple"},
                "sdist": uploads[TOOL_SDIST],
                "wheels": [uploads[TOOL_WHEEL]],
            },
        ],
    }
    (root / "uv.lock").write_bytes(tomli_w.dumps(lock).encode())
    (root / "dependency-sources.toml").write_bytes(
        tomli_w.dumps(
            {
                "schema": 1,
                "projects": {"python": {"ecosystem": "python"}, "rust": {"ecosystem": "cargo", "directory": crate_path or "."}},
                "source-builds": {"packages": [TOOL], "group": "build"},
            }
        ).encode()
    )


def bootstrap_verifier(root, work, tool_files):
    wheelhouse = work / "wheels"
    wheelhouse.mkdir()
    wheel = wheelhouse / TOOL_WHEEL
    wheel.write_bytes(tool_files[TOOL_WHEEL])
    requirements = work / "tooling.txt"
    command(
        root,
        "uv",
        "export",
        "--locked",
        "--offline",
        "--only-group",
        "tooling",
        "--no-emit-project",
        "--no-emit-workspace",
        "--format",
        "requirements-txt",
        "--output-file",
        str(requirements),
    )
    environment = work / "release-tools"
    command(root, "uv", "venv", "--no-python-downloads", "--python", sys.executable, str(environment))
    windows = os.name == "nt"
    python = environment / ("Scripts/python.exe" if windows else "bin/python")
    command(
        root,
        "uv",
        "pip",
        "install",
        "--no-config",
        "--no-cache",
        "--offline",
        "--no-index",
        "--find-links",
        str(wheelhouse),
        "--require-hashes",
        "--only-binary",
        ":all:",
        "--python",
        str(python),
        "-r",
        str(requirements),
    )
    return Path(command(root, str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"))


def project(work, *, cargo, tool_files, crate_path="", oversized_dispatch=False, github_only=False):
    root = work / "release checkout"
    root.mkdir()
    from research_repo_tools.changelog import template

    (root / "justfile").write_bytes(template("justfile").encode("utf-8"))
    remote = work / "remote.git"
    command(work, "git", "init", "--bare", str(remote))
    command(root, "git", "init", "-b", "main")
    command(root, "git", "config", "user.email", "fixture@example.org")
    command(root, "git", "config", "user.name", "Fixture")
    command(root, "git", "config", "commit.gpgsign", "false")
    command(root, "git", "config", "tag.gpgsign", "false")
    command(root, "git", "config", "core.autocrlf", "false")
    command(root, "git", "remote", "add", "origin", str(remote))
    release = {
        "registry": "crates-io" if cargo else "pypi",
        "package": "sample" if cargo else "Sample",
        "repository": REPOSITORY,
        "required-checks": [{"name": "ci", "app-id": 7}],
        "required-assets": [CRATE] if cargo else [WHEEL, SDIST],
        "expected-title": "tag",
    }
    if github_only:
        del release["registry"]
    pyproject = {"tool": {"research-repo-tools": {"release": {"date-policy": "declared"}, "publishing": release}}}
    package_root = root / crate_path
    src = package_root / "src"
    src.mkdir(parents=True)
    if cargo:
        cargo_dependency_policy(root, pyproject, tool_files, crate_path)
        (package_root / "Cargo.toml").write_bytes(b'[package]\nname="sample"\nversion="1.2.3"\nedition="2021"\n')
        (src / "lib.rs").write_bytes(b"pub fn value() -> u32 { 7 }\n")
        (root / "rust-toolchain.toml").write_bytes((Path(__file__).resolve().parents[2] / "rust-toolchain.toml").read_bytes())
        command(package_root, "cargo", "generate-lockfile", "--offline")
    else:
        (root / ".gitignore").write_bytes(b"__pycache__/\n")
        pyproject.update(
            {
                "project": {"name": "sample", "version": VERSION, "requires-python": ">=3.15"},
                "build-system": {"requires": [], "build-backend": "backend", "backend-path": ["."]},
            }
        )
        pyproject["tool"]["uv"] = {"build-backend": {"source-include": ["backend.py"]}}
        (root / "backend.py").write_bytes(BACKEND)
        (src / "sample").mkdir()
        (src / "sample/__init__.py").write_bytes(b'"""Public consumer fixture."""\n')
    (root / "pyproject.toml").write_bytes(tomli_w.dumps(pyproject).encode())
    (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2026-11-29\n\n- Release the consumer.\n")
    directory = root / "tooling"
    directory.mkdir()
    if not github_only:
        workflows = root / ".github/workflows"
        workflows.mkdir(parents=True)
        definition = template("publish-crates.yml" if cargo else "publish-python.yml")
        workflow = "publish-crates.yml" if cargo else "publish.yml"
        if crate_path:
            workflow = "registered-cargo.yml"
            definition = definition.replace("name: Publish to crates.io\n", "name: Release the crate\n")
        (workflows / workflow).write_bytes(definition.encode("utf-8"))
    if crate_path:
        (directory / "release-workflow.toml").write_bytes(b'schema=1\nregistry-workflow=".github/workflows/registered-cargo.yml"\n')
    jobs = (("build", ("Verify the package",)),)
    if oversized_dispatch:
        steps = tuple(f"Verify the installed distribution and native dependencies in environment {i}" for i in range(10))
        jobs = tuple((f"target-{i}", steps) for i in range(90))
    validation = ValidationPolicy(REPOSITORY, ".github/workflows/ci.yml", "CI", jobs)
    if cargo:
        policy = CargoArchivePolicy(validation, "sample", "native", None if github_only else ("sign", ("Sign",)), package_kind="cargo", path_in_vcs=crate_path)
    else:
        distributions = PythonDistributionPolicy(
            tuple(name.replace(VERSION, "{version}") for name in (WHEEL, SDIST)), index_url=None if github_only else "https://pypi.org"
        )
        policy = PythonEvidencePolicy(validation, "sample", "native", distributions, ("sign", ("Sign",)), path_in_vcs=crate_path)
    interface_policy(directory, policy).rename(directory / "release-evidence.toml")
    draft = TagPushPolicy(REPOSITORY, ".github/workflows/prepare.yml", "Prepare", (("stage", ("Retain",)),))
    (directory / "draft-receipt.toml").write_bytes(
        tomli_w.dumps(
            {
                "schema": 1,
                "repository": REPOSITORY,
                "workflow": draft.workflow,
                "workflow-name": draft.workflow_name,
                "jobs": [{"name": "stage", "steps": ["Retain"]}],
            }
        ).encode()
    )
    command(root, "git", "add", ".")
    command(root, "git", "commit", "-m", "Prepare release")
    command(root, "git", "push", "origin", "main")
    return root, policy, draft


def package(root, work, native, target):
    dist = work / "dist"
    dist.mkdir()
    producer = EvidenceProvider(native, commit=target.commit, version=VERSION)
    if native.guarantee == "cargo-archive":
        command(root / native.path_in_vcs, "cargo", "package", "--offline", "--locked", "--target-dir", str(dist))
        archive = dist / "package" / CRATE
        tools = {"cargo": command(root, "cargo", "--version"), "rustc": command(root, "rustc", "--version", "--verbose")}
        manifest = create_evidence_manifest(native, VERSION, target.commit, 123, 2, producer.read, archive=archive, tools=tools)
        producer.retain(manifest, archive.read_bytes())
        return producer, {CRATE: archive.read_bytes()}
    command(root, "uv", "build", "--offline", "--no-config", "--cache-dir", str(work / "uv-cache"), "--out-dir", str(dist))
    files = {path.name: path.read_bytes() for path in dist.iterdir() if path.name in (SDIST, WHEEL)}
    assert set(files) == {SDIST, WHEEL}
    timestamp = datetime.now(UTC) - timedelta(minutes=10)
    producer.run["created_at"] = timestamp.isoformat()
    producer.artifact.update(created_at=(timestamp + timedelta(minutes=1)).isoformat(), expires_at=(timestamp + timedelta(days=1)).isoformat())
    uploaded = work / "distributions"
    uploaded.mkdir()
    for name, data in files.items():
        (uploaded / name).write_bytes(data)
    producer.retain(create_evidence_manifest(native, VERSION, target.commit, 123, 2, producer.read, distributions=uploaded))
    producer.files.update(files)
    producer.repack()
    return producer, files


def stage_in_controller(arguments):
    """Run the installed staging command with fixture registry bytes and a draft shared by the two processes."""
    from importlib.metadata import distribution

    from research_repo_tools.process import run_command_bytes

    work = Path.cwd().parent
    root = work / "release checkout"
    target = ReleaseTarget(REPOSITORY, TAG, 9, command(root, "git", "rev-parse", "HEAD"), TAG)
    files = {CRATE: b"crate payload", "acceptance.json": b"{}\n"}
    tool_files = {TOOL_WHEEL: (work / TOOL_WHEEL).read_bytes(), TOOL_SDIST: b"locked source"}
    registry = RegistryProvider(target, True, files, tool_files)
    remote = work / "remote.json"
    server = BatchGitHubFixture()
    server.commit = target.commit
    server.release["html_url"] = f"https://github.com/{REPOSITORY}/releases/tag/{TAG}"
    if remote.exists():
        server.release["assets"] = json.loads(remote.read_bytes())
        for asset in server.release["assets"]:
            payload = (work / str(asset["id"])).read_bytes()
            server.uploaded.append(payload)
            server.payloads[asset["id"]] = payload

    def github(program, args, **kwargs):
        if Path(program).stem != "gh":
            return run_command_bytes(program, args, **kwargs)
        if "POST" in args and (work / "interrupt").exists() and server.uploaded:
            raise OSError("fixture interrupted before second upload")
        result = server.run(program, args, **kwargs)
        if "POST" in args:
            identifier = server.release["assets"][-1]["id"]
            (work / str(identifier)).write_bytes(server.payloads[identifier])
            remote.write_bytes(deterministic_json(server.release["assets"]))
        return result

    site = Path(str(distribution(TOOL).locate_file("")))
    assert site.is_relative_to(sys.prefix) and not site.is_relative_to(root)
    (work / "controller.json").write_bytes(deterministic_json({"environment": os.environ["VIRTUAL_ENV"], "site": str(site)}))
    with (
        substitute("research_repo_tools.release_workflow._collect", returns((target, files))),
        substitute("research_repo_tools.release_assets.run_command_bytes", github),
        substitute("research_repo_tools.release_assets._download", server.download),
        substitute("research_repo_tools._registry_requests.read_registry", registry.registry),
        substitute("research_repo_tools._registry_requests._OPENER.open", registry.open_wheel),
    ):
        return cli.main(["--root", str(root), *arguments])


class RegistryProvider:
    def __init__(self, target, cargo, packages, tool_files, *, workflow=None):
        self.target = target
        self.cargo = cargo
        self.packages = packages
        self.tool_files = tool_files
        self.files = {}
        self.requests = []
        self.history = []
        self.dispatch_update = {}
        self.attempt_jobs = {}
        workflow = workflow or ("publish-crates.yml" if cargo else "publish.yml")
        title = "Release the crate" if workflow == "registered-cargo.yml" else "Publish to crates.io" if cargo else "Publish to PyPI"
        self.registry_workflow = workflow
        self.publisher = {"id": 8, "path": f".github/workflows/{workflow}", "name": title, "state": "active"}
        self.event = ReceiptProvider(
            TagPushPolicy(
                REPOSITORY,
                ".github/workflows/verify-release.yml",
                "Verify published GitHub release",
                (("published-release", ("Verify published release", "Retain published release receipt")),),
            ),
            target,
        )
        self.event.retain_published()
        self.recovery = ReceiptProvider(self.event.policy, target)
        self.recovery.artifact.update(id=302, name="registry-dispatch-301-1")
        self.recovery.artifact["workflow_run"]["id"] = 301

    def workflow(self, endpoint, *, repository):
        assert repository == REPOSITORY
        if endpoint in self.attempt_jobs:
            jobs = self.attempt_jobs[endpoint]
            return {"total_count": len(jobs), "jobs": jobs}
        if endpoint == f"actions/workflows/{self.registry_workflow}":
            return self.publisher
        if "/runs?event=" in endpoint:
            expected = self.registry_workflow if "event=workflow_dispatch" in endpoint else Path(self.event.policy.workflow).name
            assert endpoint.startswith(f"actions/workflows/{Path(expected).name}/runs?")
            runs = self.history if "event=workflow_dispatch" in endpoint else [dict(self.event.run, id=99, head_branch="v1.2.2"), self.event.run]
            return {"total_count": len(runs), "workflow_runs": runs}
        for run in self.history:
            if endpoint == f"actions/runs/{run['id']}":
                return {**run, **self.dispatch_update}
        if endpoint == "actions/runs/301/artifacts?per_page=100&page=1":
            return {"total_count": len(self.recovery.artifacts), "artifacts": self.recovery.artifacts}
        return self.event.read(endpoint)

    def dispatch(self, program, arguments, *, input, cwd):
        assert program == "gh" and arguments == [
            "api",
            "--method",
            "POST",
            "-H",
            "X-GitHub-Api-Version: 2026-03-10",
            f"repos/{REPOSITORY}/actions/workflows/{self.registry_workflow}/dispatches",
            "--input",
            "-",
        ]
        request = json.loads(input)
        assert request["ref"] == self.target.tag and request["inputs"]["tag"] == self.target.tag
        run_id = 301 + len(self.requests)
        self.requests.append(request)
        self.retain_dispatch_inputs(request["inputs"], run_id)
        self.history.append(
            dict(
                self.event.run,
                id=run_id,
                workflow_id=self.publisher["id"],
                status="waiting",
                conclusion=None,
                event="workflow_dispatch",
                display_title=f"Publish {TAG} to {'crates.io' if self.cargo else 'PyPI'}",
            )
        )
        return subprocess.CompletedProcess(arguments, 0, deterministic_json({"workflow_run_id": run_id}), b"")

    def retain_dispatch_inputs(self, inputs, run_id=301):
        self.recovery.artifact["name"] = f"registry-dispatch-{run_id}-1"
        self.recovery.artifact["workflow_run"]["id"] = run_id
        self.recovery.retain({"registry-dispatch.json": deterministic_json({"inputs": inputs, "run": str(run_id), "attempt": "1"})})

    def completed_jobs(self, run_id, attempt, **conclusions):
        jobs = [
            {"name": name, "run_id": run_id, "run_attempt": attempt, "status": "completed", "conclusion": conclusion}
            for name, conclusion in conclusions.items()
        ]
        self.attempt_jobs[f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100&page=1"] = jobs
        return jobs

    def open_wheel(self, request, **_kwargs):
        return WheelResponse(request.full_url, self.registry(request.full_url, limit=None))

    def registry(self, url, *, limit):
        if self.tool_files:
            if url == f"https://pypi.org/pypi/{TOOL}/{VERSION}/json":
                return deterministic_json({"info": {"name": TOOL, "version": VERSION}, "urls": registry_files(self.tool_files)})
            for item in registry_files(self.tool_files):
                if url == item["url"]:
                    return self.tool_files[item["filename"]]
        if not self.files:
            raise urllib.error.HTTPError(url, 404, "not uploaded", Message(), None)
        if self.cargo:
            assert url == f"https://crates.io/api/v1/crates/sample/{VERSION}"
            return deterministic_json(
                {"version": {"crate": "sample", "num": VERSION, "yanked": False, "checksum": hashlib.sha256(self.files[CRATE]).hexdigest()}}
            )
        if url == f"https://pypi.org/pypi/sample/{VERSION}/json":
            return deterministic_json(
                {
                    "info": {"name": "sample", "version": VERSION},
                    "urls": registry_files(self.files),
                }
            )
        prefix = "https://files.pythonhosted.org/packages/fixture/"
        assert url.startswith(prefix)
        return self.files[url.removeprefix(prefix)]


@pytest.mark.skipif(os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1", reason="Git mutations disabled by local policy")
class MaintainerWorkflowCase:
    """Shared setup and assertions for the installed maintainer release workflows."""

    def check_python_upload(self, subtests, deadline, run_id, attempt, release_id):
        import runpy

        import yaml

        from research_repo_tools.changelog import template

        jobs = yaml.safe_load(template("publish-python.yml", owner="example", repository="project"))["jobs"]
        verify = jobs["verify"]
        assert verify["outputs"]["upload-deadline-us"] == "${{ steps.verify.outputs.upload-deadline-us }}"
        assert verify["outputs"]["published-run-id"] == "${{ steps.verify.outputs.published_run_id }}"
        assert verify["outputs"]["published-run-attempt"] == "${{ steps.verify.outputs.published_run_attempt }}"
        assert verify["outputs"]["published-release-id"] == "${{ steps.verify.outputs.published_release_id }}"
        assert verify["outputs"]["pypi-project"] == "${{ steps.verify.outputs.pypi_project }}"
        verifier = next(step for step in verify["steps"] if step.get("id") == "verify")
        assert "--print-upload-deadline" in verifier["run"]
        assert '--github-output "$GITHUB_OUTPUT"' in verifier["run"]
        retained = next(step for step in verify["steps"] if step.get("id") == "distributions")
        assert retained["with"]["retention-days"] > 30
        publish = jobs["publish"]
        assert publish["environment"]["name"] == "pypi"
        assert publish["permissions"] == {"actions": "read", "contents": "read", "id-token": "write"}
        _, download, event, freshness, upload = publish["steps"]
        assert download["with"]["artifact-ids"] == "${{ needs.verify.outputs.artifact-id }}"
        assert download["with"]["path"] == "dist"
        assert upload["uses"].startswith("pypa/gh-action-pypi-publish@")
        assert event["env"]["PUBLISHED_RUN_ID"] == "${{ needs.verify.outputs.published-run-id }}"
        assert event["env"]["PUBLISHED_RUN_ATTEMPT"] == "${{ needs.verify.outputs.published-run-attempt }}"
        assert event["env"]["PUBLISHED_RELEASE_ID"] == "${{ needs.verify.outputs.published-release-id }}"
        assert event["env"]["PYPI_PROJECT"] == "${{ needs.verify.outputs.pypi-project }}"
        assert event["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert event["shell"] == "python3 -I -S {0}"
        current = {"id": int(run_id), "run_attempt": 1, "event": "release", "status": "completed", "conclusion": "success"}
        stable = {"id": int(release_id), "tag_name": TAG, "immutable": True, "draft": False, "prerelease": False}
        selection = {
            "PUBLISHED_RUN_ID": run_id,
            "PUBLISHED_RUN_ATTEMPT": attempt,
            "PUBLISHED_RELEASE_ID": release_id,
            "PYPI_PROJECT": "sample",
            "GH_TOKEN": "fixture",
        }
        run_url = f"https://api.github.com/repos/{REPOSITORY}/actions/runs/{run_id}?exclude_pull_requests=true"
        release_url = f"https://api.github.com/repos/{REPOSITORY}/releases/{release_id}"
        pypi_url = f"https://pypi.org/pypi/sample/{VERSION}/json"
        responses = {run_url: [(200, current)], release_url: [(200, stable)], pypi_url: [(404, {})]}

        def curl(command, *, input, stdout, timeout):
            url = command[-1]
            assert command[:2] == ["curl", "--disable"]
            assert "--location" not in command
            assert "-L" not in command
            assert "fixture" not in " ".join(command)
            assert command[command.index("--proto") + 1] == "=https"
            assert command[command.index("--max-time") + 1] == "10"
            assert timeout == 15
            assert input == (b"" if url == pypi_url else b"Authorization: Bearer fixture\n")
            sequence = responses[url]
            code, body = sequence.pop(0) if len(sequence) > 1 else sequence[0]
            if url != pypi_url:
                Path(command[command.index("--output") + 1]).write_bytes(deterministic_json(body))
            return subprocess.CompletedProcess(command, 0, str(code).encode("ascii"))

        with (
            tempfile.TemporaryDirectory() as work,
            temporary_mapping(os.environ, {**selection, "GITHUB_REF": f"refs/tags/{TAG}", "GITHUB_REPOSITORY": REPOSITORY}),
            substitute("subprocess.run", Recorder(curl)) as lookup,
            substitute("time.sleep", Recorder()) as delay,
        ):
            gate = Path(work) / "gate.py"
            gate.write_bytes(event["run"].encode("utf-8"))
            for selected, selected_attempt, update, diagnostic in (
                (run_id, attempt, {}, None),
                (run_id, attempt, {"run_attempt": 2}, "no longer"),
                (run_id, attempt, {"id": int(run_id) + 1}, "no longer"),
                (run_id, attempt, {"status": "in_progress"}, "no longer"),
                (run_id, "2", {}, "invalid original"),
                ("1/attempts/1", attempt, {}, "invalid original"),
            ):
                env = {"PUBLISHED_RUN_ID": selected, "PUBLISHED_RUN_ATTEMPT": selected_attempt}
                lookup.calls.clear()
                with (
                    subtests.test(selected=selected, attempt=selected_attempt, update=update),
                    temporary_mapping(os.environ, env),
                    temporary_mapping(responses, {run_url: [(200, {**current, **update})]}),
                ):
                    if diagnostic:
                        with pytest.raises(SystemExit, match=diagnostic):
                            runpy.run_path(str(gate))
                    else:
                        runpy.run_path(str(gate))
                    if diagnostic == "invalid original":
                        assert not lookup.calls
                    elif diagnostic:
                        assert [item.args[0][-1] for item in lookup.calls] == [run_url]
                    else:
                        assert [item.args[0][-1] for item in lookup.calls] == [run_url, release_url, pypi_url]
            for change in ({"prerelease": True}, {"immutable": False}, {"draft": True}, {"id": int(release_id) + 1}, {"tag_name": "v1.2.4"}):
                with (
                    subtests.test(release=change),
                    temporary_mapping(responses, {release_url: [(200, {**stable, **change})]}),
                    pytest.raises(SystemExit, match="stable, published immutable release"),
                ):
                    runpy.run_path(str(gate))
            lookup.calls.clear()
            with temporary_mapping(os.environ, {"PUBLISHED_RELEASE_ID": "../9"}):
                with pytest.raises(SystemExit, match="invalid original"):
                    runpy.run_path(str(gate))
                assert not lookup.calls
            for url, success in ((run_url, (200, current)), (release_url, (200, stable)), (pypi_url, (404, {}))):
                delay.calls.clear()
                with subtests.test(retry=url), temporary_mapping(responses, {url: [(503, {}), success]}):
                    runpy.run_path(str(gate))
                assert delay.calls == [expected_call(1)]
                delay.calls.clear()
                with subtests.test(exhausted=url), temporary_mapping(responses, {url: [(503, {})]}), pytest.raises(SystemExit, match="HTTP 503"):
                    runpy.run_path(str(gate))
                assert [call.args for call in delay.calls] == [(1,), (2,)]
            for url, code in ((release_url, 404), (pypi_url, 200), (pypi_url, 302), (pypi_url, 403)):
                delay.calls.clear()
                with subtests.test(url=url, status=code), temporary_mapping(responses, {url: [(code, {})]}), pytest.raises(SystemExit, match=f"HTTP {code}"):
                    runpy.run_path(str(gate))
                assert not delay.calls
            with (
                substitute("subprocess.run", Recorder(raises(subprocess.TimeoutExpired(["curl"], 15)))) as timed_out,
                pytest.raises(SystemExit, match="Timed out"),
            ):
                runpy.run_path(str(gate))
            assert len(timed_out.calls) == 3
        assert freshness["env"]["UPLOAD_DEADLINE_US"] == "${{ needs.verify.outputs.upload-deadline-us }}"
        assert freshness["shell"] == "python3 -I -S {0}"
        for value, now, expected in ((str(deadline), deadline, 0), (str(deadline), deadline + 1, 1), ("", deadline, 1), ("1e99", deadline, 1)):
            with subtests.test(value=value, now=now):
                result = subprocess.run(
                    [sys.executable, "-I", "-S", "-c", f"import time\ntime.time_ns = lambda: {now * 1000}\n{freshness['run']}"],
                    env={**os.environ, "UPLOAD_DEADLINE_US": value},
                    capture_output=True,
                    timeout=30,
                )
                assert result.returncode == expected, result.stderr
                if expected:
                    assert b"evidence is missing or expired" in result.stderr

    def exercise(self, resources, subtests, work, *, cargo, crate_path="", oversized_dispatch=False, publisher_only_retry=False, github_only=False):
        resources.enter_context(temporary_mapping(os.environ, workflow_environment(work), clear=True))
        tool_files = {TOOL_WHEEL: fixture_wheel(TOOL, VERSION, "py3-none-any"), TOOL_SDIST: b"locked source"} if cargo else {}
        root, native, draft_policy = project(
            work, cargo=cargo, tool_files=tool_files, crate_path=crate_path, oversized_dispatch=oversized_dispatch, github_only=github_only
        )
        commit = command(root, "git", "rev-parse", "HEAD")
        target = ReleaseTarget(REPOSITORY, TAG, 9, commit, TAG)
        producer, packages = package(root, work, native, target)
        draft = ReceiptProvider(draft_policy, target)
        server = BatchGitHubFixture()
        server.release["html_url"] = f"https://github.com/{REPOSITORY}/releases/tag/untagged-1234"
        server.commit = commit
        server.fail_after_upload = 1
        registry = RegistryProvider(target, cargo, packages, tool_files, workflow="registered-cargo.yml" if crate_path else None)
        interrupt_publication = False

        from research_repo_tools.process import run_command_bytes

        def github(program, arguments, **kwargs):
            if Path(program).stem != "gh":
                return run_command_bytes(program, arguments, **kwargs)
            if "PATCH" in arguments:
                server.release["immutable"] = True
            result = server.run(program, arguments, **kwargs)
            if interrupt_publication and "PATCH" in arguments:
                raise subprocess.TimeoutExpired(arguments, 30)
            return result

        immutability: object = None

        def checks(directory, repository, endpoint, *, paginate=False):
            assert directory == root and repository == REPOSITORY
            if endpoint == "immutable-releases":
                if immutability is None:
                    raise subprocess.CalledProcessError(1, ["gh", "api", endpoint], stderr="HTTP 404")
                return immutability
            if not endpoint:
                return {"full_name": repository, "default_branch": "main"}
            if endpoint == "branches/main":
                return {"name": "main", "protected": True}
            if endpoint == f"compare/{commit}...main":
                return {"status": "identical"}
            assert paginate and endpoint == f"commits/{commit}/check-runs?filter=latest&per_page=100"
            return [
                {
                    "total_count": 1,
                    "check_runs": [{"id": 10, "name": "ci", "head_sha": commit, "app": {"id": 7}, "status": "completed", "conclusion": "success"}],
                }
            ]

        def hosted(endpoint, *, repository):
            if any(part in endpoint for part in ("ci.yml", "/123", "artifacts/42")):
                assert repository == REPOSITORY
                return producer.read(endpoint)
            return registry.workflow(endpoint, repository=repository)

        # Route one actual gh API read through the shared transport, including a
        # transient TLS failure. All other provider data comes from the same draft.
        from research_repo_tools.release_validation import api as read_metadata

        timeouts = []

        def draft_read(endpoint, *, repository):
            if endpoint == "actions/runs/101":
                return read_metadata(endpoint, repository=repository)
            return draft.read(endpoint)

        def execute(original, args, **kwargs):
            if Path(args[0]).stem == "gh":
                normalized = ["gh", *args[1:]]
                if normalized == ["gh", "api", f"repos/{REPOSITORY}/actions/runs/101"]:
                    if not timeouts:
                        timeouts.append(True)
                        raise subprocess.CalledProcessError(1, args, stderr="net/http: TLS handshake timeout")
                    return subprocess.CompletedProcess(args, 0, json.dumps(draft.read("actions/runs/101")))

                if normalized[-1].endswith("/201/zip"):
                    return (registry.event if server.published else draft).execute(normalized, **kwargs)
                if normalized[-1] == f"repos/{REPOSITORY}/actions/artifacts/302/zip":
                    kwargs["stdout"].write(registry.recovery.zip)
                    return subprocess.CompletedProcess(args, 0)
                return producer.execute(normalized, **kwargs)
            return original(args, **kwargs)

        caller = work / "caller" / "working directory"
        caller.mkdir(parents=True)

        def cli_command(*arguments, status=0, read_report=False):
            with contextlib.chdir(caller), contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()) as out:
                result = cli.main(["--root", str(root), *arguments])
            assert result == status, f"{arguments}\n{err.getvalue()}\n{out.getvalue()}"
            if status:
                assert "research-repo-tools:" in err.getvalue()
                if "--print-upload-deadline" in arguments:
                    assert out.getvalue() == ""
                if not read_report:
                    return err.getvalue()
            return out.getvalue()

        def workflow(*arguments, status=0, read_report=False):
            if arguments[0] in {"stage", "inspect", "benchmarks", "preflight"}:
                # Capture exactly what Just hands the isolated controller, then run
                # that installed command against the fixture's GitHub transport.
                launcher = shlex.join([Path(sys.executable).as_posix(), "-I", "-c", "import json,sys; print(json.dumps(sys.argv[1:]))"])
                invocation = command(
                    root, "just", "--set", "release_controller", launcher, f"release-{arguments[0]}", *[arg for arg in arguments[1:] if arg != "--approve"]
                )
                actual = json.loads(invocation)
                if cargo and not crate_path:
                    assert actual[:6] == ["toolchain", "run", "--tool", "cargo", "--", "research-repo-tools"]
                    actual = actual[6:]
                assert actual == ["release", "workflow", *arguments]
                return cli_command(*actual, status=status, read_report=read_report)
            return cli_command("release", "workflow", *arguments, status=status, read_report=read_report)

        run = subprocess.run
        with contextlib.ExitStack() as stack:
            site = bootstrap_verifier(root, work, tool_files) if cargo else None
            if site is not None:
                assert not (root / ".venv").exists()
                stack.enter_context(attribute(sys, "path", [str(site), *sys.path]))
            bindings = {
                "research_repo_tools.release_validation.api": lambda endpoint, *, repository: producer.read(endpoint),
                "research_repo_tools.release_interfaces.api": draft_read,
                "research_repo_tools.release_assets.run_command_bytes": github,
                "research_repo_tools.release_assets._download": server.download,
                "research_repo_tools.release_staging._download": server.download,
                "research_repo_tools.release_publishing._api": checks,
                "research_repo_tools.registry_dispatch.api": hosted,
                "research_repo_tools.registry_dispatch.run_command_bytes": registry.dispatch,
                "research_repo_tools._registry_requests.read_registry": registry.registry,
                "research_repo_tools._registry_requests._OPENER.open": registry.open_wheel,
                "subprocess.run": lambda args, **kwargs: execute(run, args, **kwargs),
            }
            for name, method in bindings.items():
                stack.enter_context(substitute(name, method))
            if crate_path:
                assert not (root / "Cargo.toml").exists()
                preview = cli_command("release", "update", "v1.2.4", "--previous-release", TAG, "--date", "2026-12-01", "--dry-run")
                assert str(Path(crate_path) / "Cargo.toml") in preview
                assert str(Path(crate_path) / "Cargo.lock") in preview
                assert "pyproject.toml" not in preview
                assert commit in workflow("status")
            workflow("preflight")
            cli_command("release", "evidence", "accept")
            state = work / "release-handoffs" / "example" / "project" / TAG / commit
            selection = (state / "evidence" / "selection.json").read_bytes()
            assert not command(root, "git", "tag", "--list")
            cli_command("changelog", "tag", TAG)
            command(root, "git", "push", "origin", f"refs/tags/{TAG}")
            assert command(root, "git", "cat-file", "-t", TAG) == "tag"
            assert commit in command(root, "git", "ls-remote", "origin", f"refs/tags/{TAG}^{{}}")
            draft.receipt["selection_sha256"] = hashlib.sha256(selection).hexdigest()
            draft.retain()
            premature = workflow("benchmarks", TAG, status=1)
            assert f"{TAG}: missing draft/target.json" in premature
            assert "Rerun just release-stage" in premature
            assert registry.requests == []
            assert "connection lost" in workflow("stage", "--approve", status=1)
            journal = (state / "staging.json").read_bytes()
            assert json.loads(journal)["target"] == json.loads((state / "draft" / "target.json").read_bytes())
            with temporary_mapping(server.release, {"html_url": None}):
                assert "URL" in workflow("stage", "--approve", status=1)
            assert (state / "transfer.json").is_file()
            assert "missing staged-content.sha256" in workflow("benchmarks", TAG, status=1)
            assert server.release["html_url"] in workflow("stage", "--approve")
            inspected = workflow("inspect", TAG)
            for name in packages:
                assert f"matched {name}" in inspected
            assert "Release the consumer." in inspected
            assert not (state / "reviewed.sha256").exists()
            with temporary_mapping(server.release, {"body": "Edited after staging"}):
                assert "notes changed" in workflow("inspect", TAG, status=1)
            with temporary_mapping(server.release, {"name": "Changed draft title"}):
                assert "Title: Changed draft title" in workflow("inspect", TAG, status=1, read_report=True)
            with temporary_mapping(server.release, {"body": "Notes\r\nwith a literal\x1b control"}):
                report = workflow("inspect", TAG, status=1, read_report=True)
                assert r"literal\x1b control" in report
                assert "\x1b" not in report
            with temporary_mapping(server.release, {"html_url": f"https://github.com/{REPOSITORY}/releases/tag/v9.9.9"}):
                assert "release URL" in workflow("inspect", TAG, status=1)
            with temporary_mapping(server.release, {"html_url": None}):
                assert "URL" in workflow("inspect", TAG, status=1)
            with temporary_mapping(server.release["assets"][0], {"size": 1}):
                assert "draft inventory differs" in workflow("inspect", TAG, status=1)
            with temporary_mapping(server.release, {"assets": []}):
                assert "draft inventory differs" in workflow("inspect", TAG, status=1)
            assets = server.release["assets"]
            extra = {**assets[0], "id": max(asset["id"] for asset in assets) + 1, "name": "extra.txt"}
            with temporary_mapping(server.release, {"assets": [*assets, extra]}):
                assert "extra extra.txt" in workflow("inspect", TAG, status=1, read_report=True)
            assert not (state / "reviewed.sha256").exists()
            assert server.published == 0
            assert registry.requests == []
            assert timeouts == [True]
            assert Counter(server.uploaded) == Counter(list(packages.values()))
            assert "no benchmark" in workflow("benchmarks", TAG)
            workflow("review", TAG)
            transfer = (state / "transfer.json").read_bytes()
            assert (state / "reviewed.sha256").read_text().strip() == hashlib.sha256(transfer).hexdigest()
            if oversized_dispatch:
                immutability = {"enabled": True}
                assert len(transfer) < 65_535
                assert "65,535-character limit" in workflow("publish", TAG, "--approve", status=1)
                assert server.release["draft"]
                assert server.published == 0
                assert registry.requests == []
                return
            assert "release tag must use stable" in workflow("publish", "", "--approve", status=1)
            assert server.release["draft"]
            # GitHub responds with 404 when the setting is disabled or hidden.
            # A malformed response likewise cannot establish publication policy.
            if not cargo:
                for immutability in (None, {"enabled": "true"}):
                    with subtests.test(immutability=immutability):
                        assert "requires immutable releases enabled" in workflow("publish", TAG, "--approve", status=1)
                        assert server.release["draft"]
                        assert server.published == 0
            immutability = {"enabled": True, "enforced_by_owner": cargo}
            if not cargo:
                # Model a separate publication where GitHub reports a mutable
                # release despite the enabled setting observed before the PATCH.
                response = {**server.release, "draft": False, "immutable": False}
                with pytest.MonkeyPatch.context() as patches:
                    patches.setattr(server, "release", server.release.copy())
                    patches.setattr(server, "published", 0)
                    patches.setattr(server, "publication_response", response)
                    assert "publication outcome unknown" in workflow("publish", TAG, "--approve", status=1)
                    assert server.published == 1
            with temporary_mapping(server.release, {"body": "edited after approval"}):
                assert "notes differ" in workflow("publish", TAG, "--approve", status=1)
                assert server.published == 0
            if github_only:
                interrupt_publication = True
                assert "publication outcome unknown" in workflow("publish", TAG, "--approve", status=1)
                interrupt_publication = False
            else:
                workflow("publish", TAG, "--approve")
            assert server.release["immutable"]
            assert server.published == 1
            assert registry.requests == []

            if github_only:
                workflow("publish", TAG, "--approve")
                assert server.published == 1
                assert "Verified immutable GitHub release" in workflow("verify", TAG)
                assert "registry dispatch requires a configured registry" in workflow("check-dispatch", status=1)
                with temporary_mapping(server.release, {"body": "unexpected"}):
                    assert "notes differ" in workflow("publish", TAG, "--approve", status=1)
                assert server.published == 1
                assert registry.requests == []
                return

            if not cargo:
                # Ignored local settings must not redirect the released Python registry workflow or event policy.
                info = root / ".git/info"
                info.mkdir(exist_ok=True)
                with (info / "exclude").open("ab") as exclude:
                    exclude.write(b"\n/tooling/release-workflow.toml\n")
                (root / "tooling/release-workflow.toml").write_bytes(
                    b'schema=1\nevent-policy="tooling/local-event.toml"\nregistry-workflow=".github/workflows/local-publish.yml"\n'
                )
                command(root, "git", "check-ignore", "tooling/release-workflow.toml")
            event_file = work / "release.json"
            event_file.write_bytes(deterministic_json({"action": "published", "repository": {"full_name": REPOSITORY}, "release": server.release}))
            event_receipt = work / "published-release.json"
            env = {
                "GITHUB_EVENT_NAME": "release",
                "GITHUB_REPOSITORY": REPOSITORY,
                "GITHUB_SHA": commit,
                "GITHUB_REF": f"refs/tags/{TAG}",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_RUN_ID": "101",
                "GITHUB_EVENT_PATH": str(event_file),
            }
            with temporary_mapping(os.environ, env):
                with temporary_mapping(os.environ, {"GITHUB_RUN_ATTEMPT": "2"}):
                    assert "expected original published release event" in workflow("event-receipt", "--output", str(event_receipt), status=1)
                    assert not event_receipt.exists()
                for name in ("GITHUB_RUN_ID", "GITHUB_SHA", "GITHUB_REF", "GITHUB_EVENT_PATH", "GITHUB_EVENT_NAME"):
                    with subtests.test(missing=name), temporary_mapping(os.environ, {}):
                        del os.environ[name]
                        assert name in workflow("event-receipt", "--output", str(event_receipt), status=1)
                        assert not event_receipt.exists()
                workflow("event-receipt", "--output", os.path.relpath(event_receipt, root))
            registry.event.retain({"published-release.json": event_receipt.read_bytes()})
            if crate_path:
                with temporary_mapping(registry.publisher, {"name": "Different publisher"}):
                    assert "active workflow identity" in workflow("upload", TAG, "--approve", status=1)
                assert registry.requests == []
            if not cargo:
                incomplete = {key: value for key, value in registry.event.artifact.items() if key != "digest"}
                with attribute(registry.event, "artifacts", [incomplete]):
                    assert "invalid published event artifact SHA-256" in workflow("upload", TAG, "--approve", status=1)
                assert not (state / "dispatch.json").exists()
                assert registry.requests == []
            workflow("upload", TAG, "--approve")
            assert len(registry.requests) == 1
            assert "/actions/runs/301" in workflow("upload", TAG, "--approve")
            with temporary_mapping(registry.event.run, {"run_attempt": 2}):
                assert "published event" in workflow("upload", TAG, "--approve", status=1)
                assert len(registry.requests) == 1
            with temporary_mapping(registry.history[0], {"id": 302}):
                assert "differs from the retained dispatch" in workflow("upload", TAG, "--approve", status=1)
            receipt = state / "dispatch.run.json"
            original_receipt = receipt.read_bytes()
            receipt.unlink()
            with attribute(registry.recovery, "artifacts", []):
                assert "ambiguous registry dispatch" in workflow("upload", TAG, "--approve", status=1)
                with temporary_mapping(registry.history[0], {"status": "completed", "conclusion": "failure"}):
                    assert "restore the original run response" in workflow("upload", TAG, "301", "--approve", status=1)
            registry.retain_dispatch_inputs({**registry.requests[0]["inputs"], "proof": "{}"})
            assert "dispatch inputs differ" in workflow("upload", TAG, "--approve", status=1)
            assert not receipt.exists()
            registry.retain_dispatch_inputs(registry.requests[0]["inputs"])
            with temporary_mapping(registry.history[0], {"status": "in_progress"}):
                with temporary_mapping(registry.dispatch_update, {"run_attempt": 2}):
                    assert "identity changed during receipt recovery" in workflow("upload", TAG, "--approve", status=1)
                    assert not receipt.exists()
                with temporary_mapping(registry.dispatch_update, {"status": "completed", "conclusion": "success"}):
                    assert "inspect the completed registry run" in workflow("upload", TAG, "--approve", status=1)
                    assert receipt.read_bytes() == original_receipt
                receipt.unlink()
                with temporary_mapping(registry.dispatch_update, {"status": "waiting"}):
                    assert f"Continue the existing registry deployment at https://github.com/{REPOSITORY}/actions/runs/301" in workflow(
                        "upload", TAG, "--approve"
                    )
            assert receipt.read_bytes() == original_receipt
            assert len(registry.requests) == 1
            assert registry.files == {}
            if not cargo:
                registry.history[0].update(run_attempt=2, status="completed", conclusion="failure")
                for attempt in (1, 2):
                    registry.completed_jobs(301, attempt, verify="failure", publish="skipped")
                for attempt, index in ((1, 0), (2, 1)):
                    job = registry.attempt_jobs[f"actions/runs/301/attempts/{attempt}/jobs?per_page=100&page=1"][index]
                    required = job.pop("conclusion")
                    with subtests.test(attempt=attempt, job=job["name"]):
                        assert f"{job['name']} job with conclusion {required} in run 301 attempt {attempt}" in workflow(
                            "upload", TAG, "301", "--approve", status=1
                        )
                        assert len(registry.requests) == 1
                        assert not (state / "dispatch-after-301.json").exists()
                    job["conclusion"] = required
                first_job = registry.attempt_jobs["actions/runs/301/attempts/1/jobs?per_page=100&page=1"][0]
                with temporary_mapping(first_job, {"run_attempt": True}):
                    assert "job attempt must be a positive integer" in workflow("upload", TAG, "301", "--approve", status=1)
                    assert not (state / "dispatch-after-301.json").exists()
                assert "/actions/runs/302" in workflow("upload", TAG, "301", "--approve")
                assert registry.requests[1] == registry.requests[0]
                assert json.loads((state / "dispatch-after-301.run.json").read_bytes())["run"] == 302
            request = registry.requests[-1]
            assert request["inputs"]["transfer"].encode() == transfer
            dispatch_file = work / "dispatch.json"
            dispatch_file.write_bytes(deterministic_json({"inputs": request["inputs"]}))
            dispatch_env = {
                **env,
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "GITHUB_EVENT_PATH": str(dispatch_file),
                "GITHUB_RUN_ID": str(registry.history[-1]["id"]),
            }
            with temporary_mapping(os.environ, dispatch_env):
                actions_output = work / "actions-output"
                actions_output.write_bytes(b"")
                options = (
                    ["--target-dir", os.path.relpath(work / "dist", root)]
                    if cargo
                    else [
                        "--output",
                        os.path.relpath(work / "approved", root),
                        "--github-output",
                        os.path.relpath(actions_output, root),
                        "--print-upload-deadline",
                    ]
                )
                for field, malformed, diagnostic in (
                    ("proof", "[]", "registry dispatch proof must be a JSON object"),
                    ("proof", "{}", "registry dispatch proof fields"),
                    ("transfer", "[]", "registry dispatch transfer must be a JSON object"),
                ):
                    with subtests.test(field=field, malformed=malformed), temporary_mapping(request["inputs"], {field: malformed}):
                        dispatch_file.write_bytes(deterministic_json({"inputs": request["inputs"]}))
                        assert diagnostic in workflow("check-dispatch", *options, status=1)
                        assert not (work / "approved").exists()
                dispatch_file.write_bytes(deterministic_json({"inputs": request["inputs"]}))
                if site is not None:
                    module = site / "workflow_tool" / "__init__.py"
                    original = module.read_bytes()
                    module.write_bytes(b"changed after installation\n")
                    assert "bytes differ from the published wheel" in workflow("check-dispatch", *options, status=1)
                    module.write_bytes(original)
                native_execute = producer.execute

                def rerun_during_native_signature(args, **kwargs):
                    result = native_execute(args, **kwargs)
                    if args[:3] == ["gh", "attestation", "verify"]:
                        registry.event.run["run_attempt"] = 2
                    return result

                with attribute(producer, "execute", rerun_during_native_signature):
                    assert "published event run differs" in workflow("check-dispatch", *options, status=1)
                assert registry.event.run["run_attempt"] == 2
                assert not (work / "approved").exists()
                registry.event.run["run_attempt"] = 1
                from research_repo_tools.registry import lookup_version

                def mark_prerelease(*args):
                    observed = lookup_version(*args)
                    server.release["prerelease"] = True
                    return observed

                with substitute("research_repo_tools.registry_dispatch.lookup_version", mark_prerelease):
                    assert "stable" in workflow("check-dispatch", *options, status=1)
                assert server.release["prerelease"]
                assert not (work / "approved").exists()
                server.release["prerelease"] = False
                assert actions_output.read_bytes() == b""
                if not cargo:
                    output = work / "approved"
                    output.mkdir()
                    unrelated = output / "keep.txt"
                    unrelated.write_bytes(b"existing local work")
                    assert "unrelated file" in workflow("check-dispatch", *options, status=1)
                    assert unrelated.read_bytes() == b"existing local work"
                    assert actions_output.read_bytes() == b""
                    unrelated.unlink()
                    first_name, first_payload = next(iter(packages.items()))
                    candidate = output / first_name
                    conflicting = bytes([first_payload[0] ^ 1]) + first_payload[1:]
                    candidate.write_bytes(conflicting)
                    assert "conflicting staged asset output" in workflow("check-dispatch", *options, status=1)
                    assert {p.name: p.read_bytes() for p in output.iterdir()} == {first_name: conflicting}
                    assert actions_output.read_bytes() == b""
                    candidate.write_bytes(first_payload)
                result = workflow("check-dispatch", *options)
                if not cargo:
                    assert {p.name: p.read_bytes() for p in (work / "approved").iterdir()} == packages
                    expires = datetime.fromisoformat(producer.artifact["expires_at"])
                    deadline = (expires - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1) - 1
                    assert result.strip() == str(deadline)
                    selection = json.loads(request["inputs"]["proof"])
                    outputs = dict(line.split("=") for line in actions_output.read_bytes().decode("ascii").splitlines())
                    assert outputs == {
                        "published_run_id": str(selection["run"]),
                        "published_run_attempt": str(selection["attempt"]),
                        "published_release_id": str(target.release_id),
                        "pypi_project": "sample",
                    }
                    self.check_python_upload(subtests, deadline, outputs["published_run_id"], outputs["published_run_attempt"], outputs["published_release_id"])

            # The verified dispatch reached its publisher, which stopped without a visible version.
            dispatched = registry.history[-1]
            run_id = dispatched["id"]
            sent = len(registry.requests)
            dispatched.update(status="completed", conclusion="failure")
            _, publisher = registry.completed_jobs(run_id, 1, verify="success", publish="failure")
            cli_command("release", "registry", TAG, "--expect", "absent")
            assert "verify job with conclusion failure" in workflow("upload", TAG, str(run_id), "--approve", status=1)
            assert len(registry.requests) == sent

            retry_attempt = 2
            if publisher_only_retry:
                # A publisher-only rerun failed its attempt guard before upload. GitHub lists no verify job for that attempt.
                registry.completed_jobs(run_id, 2, publish="failure")
                retry_attempt = 3
            # GitHub's all-jobs rerun keeps the run ID, tag, commit and original dispatch inputs.
            dispatched.update(run_attempt=retry_attempt, status="in_progress", conclusion=None)
            retry_output = work / f"approved-attempt-{retry_attempt}"
            if cargo:
                retry_target = work / f"cargo-attempt-{retry_attempt}"
                command(root / native.path_in_vcs, "cargo", "package", "--offline", "--locked", "--target-dir", str(retry_target))
                retry_options = ["--target-dir", str(retry_target)]
            else:
                retry_options = ["--output", str(retry_output), "--print-upload-deadline"]
            with temporary_mapping(publisher, {"conclusion": "success"}):
                assert "stopped publisher" in workflow("upload", TAG, "--approve", status=1)
            with temporary_mapping(os.environ, {**dispatch_env, "GITHUB_RUN_ATTEMPT": str(retry_attempt)}):
                if publisher_only_retry:
                    with temporary_mapping(registry.attempt_jobs, {}):
                        registry.completed_jobs(run_id, 1, publish="failure")
                        assert "stopped publisher" in workflow("check-dispatch", *retry_options, status=1)
                with temporary_mapping(os.environ, {"GITHUB_RUN_ID": str(run_id + 1)}):
                    assert "latest active registry dispatch" in workflow("check-dispatch", *retry_options, status=1)
                with temporary_mapping(publisher, {"conclusion": "success"}):
                    assert "stopped publisher" in workflow("check-dispatch", *retry_options, status=1)
                if not cargo:
                    # Run 302 was authorized only because run 301 never reached its publisher.
                    prior_verify, prior_publish = registry.attempt_jobs["actions/runs/301/attempts/1/jobs?per_page=100&page=1"]
                    with temporary_mapping(prior_verify, {"conclusion": "success"}), temporary_mapping(prior_publish, {"conclusion": "failure"}):
                        assert "verify job with conclusion failure" in workflow("check-dispatch", *retry_options, status=1)
                with temporary_mapping(registry.event.run, {"run_attempt": 2}):
                    assert "published event run differs" in workflow("check-dispatch", *retry_options, status=1)
                name = next(iter(packages))
                with temporary_mapping(registry.files, {name: packages[name]}):
                    diagnostic = "registry version already exists" if cargo else "PyPI version requires both wheel and sdist"
                    assert diagnostic in workflow("check-dispatch", *retry_options, status=1)
                assert not retry_output.exists()
                verified = workflow("check-dispatch", *retry_options)
                if not cargo:
                    assert verified == result
                    assert {p.name: p.read_bytes() for p in retry_output.iterdir()} == packages
            dispatched["status"] = "waiting"
            assert f"Continue the existing registry deployment at https://github.com/{REPOSITORY}/actions/runs/{run_id}" in workflow("upload", TAG, "--approve")
            assert len(registry.requests) == sent
            # The protected registry backend now models one approved upload.
            dispatched.update(status="completed", conclusion="success")
            registry.files.update(packages)
            workflow("verify", TAG, "--attempts", "1", "--interval", "0")
            assert "Verified the published" in workflow("upload", TAG, "--approve")
            assert len(registry.requests) == (1 if cargo else 2)
            name = next(iter(packages))
            registry.files[name] += b"changed bytes"
            assert ("differ" if not cargo else "SHA-256") in workflow("verify", TAG, "--attempts", "1", "--interval", "0", status=1)
            assert command(root, "git", "status", "--porcelain") == ""


class TestMaintainerWorkflow(MaintainerWorkflowCase):
    def test_github_only_publication_reconciles_the_original_python_and_cargo_release(self, resources, subtests):
        for cargo in (False, True):
            with subtests.test(cargo=cargo), tempfile.TemporaryDirectory() as work:
                self.exercise(resources, subtests, Path(work).resolve(), cargo=cargo, github_only=True)

    def test_exact_uv_launcher_forwards_arguments_and_exit_status_without_upgrading_the_shell(self):
        from research_repo_tools.changelog import template

        with tempfile.TemporaryDirectory(prefix="release launcher ") as temporary:
            root = Path(temporary).resolve()
            probe = (
                "import json, sys\nfrom pathlib import Path\ndef main():\n"
                "    Path('received.json').write_bytes(json.dumps(sys.argv[1:]).encode())\n    return 37\n"
            )
            (root / "uv-0.0.1-py3-none-any.whl").write_bytes(
                fixture_wheel("uv", "0.0.1", "py3-none-any", module=probe.encode(), entry_points="[console_scripts]\nuv = uv:main\n")
            )
            selected = root / "selected release.just"
            # Observe the recipe's native argv without introducing another shell's argument parser.
            receiver = (
                f'\n[script({json.dumps(sys.executable, ensure_ascii=False)}, "-I")]\nprobe +args:\n'
                '    import subprocess, sys\n    sys.exit(subprocess.run(["uv", *sys.argv[1:]]).returncode)\n'
            )
            selected.write_bytes((template("justfile") + receiver).encode())
            manifest = root / "pyproject.toml"
            arguments = ["two words", 'literal"quote', "single'quote", ""]
            # Supply the existing interpreter on PATH with an empty managed installation directory and no downloads.
            system_bin = Path(getattr(sys, "_base_executable", sys.executable)).resolve().parent
            managed = root / "managed installations"
            managed.mkdir()
            env = {
                **uv_environment(root / "cache"),
                "PATH": os.pathsep.join((str(system_bin), os.environ["PATH"])),
                "UV_PYTHON_DOWNLOADS": "never",
                "UV_PYTHON_INSTALL_DIR": str(managed),
                "UV_NO_INDEX": "1",
                "UV_FIND_LINKS": root.as_uri(),
            }
            for document, expected in (
                ('[tool.uv]\nrequired-version="==0.0.1"', 37),
                ('[tool.uv]\nrequired-version=">=0.0.1"', 1),
                ("[tool.uv]", 1),
                ("[tool]\nuv=false", 1),
                ("tool=false", 1),
            ):
                manifest.write_bytes((document + "\n").encode())
                result = subprocess.run(
                    ["just", "--justfile", str(selected), "release-run", "probe", *arguments], cwd=root, env=env, capture_output=True, timeout=60
                )
                assert result.returncode == expected, result.stderr
                if expected == 37:
                    assert json.loads((root / "received.json").read_bytes()) == arguments
                    (root / "received.json").unlink()
                    check = subprocess.run(["just", "--justfile", str(selected), "release-check", TAG], cwd=root, env=env, capture_output=True, timeout=60)
                    assert check.returncode == 37, check.stderr
                    assert json.loads((root / "received.json").read_bytes())[-3:] == ["release", "check", TAG]
                    (root / "received.json").unlink()
                else:
                    assert b"release-run requires" in result.stderr
                    assert not (root / "received.json").exists()

    def test_staging_controller_resumes_the_original_journal_across_processes(self, subtests):
        from research_repo_tools.changelog import template

        for legacy in (False, True):
            with (
                subtests.test(legacy=legacy),
                tempfile.TemporaryDirectory(prefix="staging controller ") as directory,
                temporary_mapping(os.environ, workflow_environment(Path(directory).resolve()), clear=True),
            ):
                work = Path(directory).resolve()
                wheel = fixture_wheel(TOOL, VERSION, "py3-none-any")
                (work / TOOL_WHEEL).write_bytes(wheel)
                root, _, _ = project(work, cargo=True, tool_files={TOOL_WHEEL: wheel, TOOL_SDIST: b"locked source"})
                launcher = work / "launcher"
                launcher.mkdir()
                (launcher / "pyproject.toml").write_bytes(
                    f'[project]\nname="launcher"\nversion="1"\nrequires-python=">=3.15"\n[dependency-groups]\ntooling=["{TOOL}=={VERSION}"]\n'
                    f'[tool.uv]\nrequired-version="=={command(launcher, "uv", "--version").split()[1]}"\nno-index=true\nfind-links=[".."]\n'.encode()
                )
                command(launcher, "uv", "lock", "--offline", "--python", sys.executable)
                # Keep the template's uv and Python invocation. Supply the provider fixtures at its module entry point.
                paths = [str(Path(__file__).resolve().parents[2]), str(Path(cli.__file__).parents[1]), str(Path(tomli_w.__file__).parents[1])]
                (launcher / "stage.py").write_bytes(
                    (
                        f"import sys\nsys.path.extend({paths!r})\n"
                        "from tests.releases.public_workflow_consumer import stage_in_controller\n"
                        "sys.exit(stage_in_controller(sys.argv[1:]))\n"
                    ).encode()
                )
                justfile = template("justfile").replace("python -I -m research_repo_tools", "python -I -X utf8 stage.py")
                selected = launcher / "stage release.just"
                selected.write_bytes(justfile.encode())
                legacy_command = "uv run --locked --isolated --only-group tooling --no-build --no-python-downloads --cache-dir ../release-handoffs/.uv-cache"
                original = ["--set", "release_controller", f"{legacy_command} python -I -X utf8 stage.py"] if legacy else []

                def stage(options, status):
                    result = subprocess.run(
                        ["just", "--justfile", str(selected), *options, "release-stage"],
                        cwd=launcher,
                        capture_output=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=120,
                    )
                    assert result.returncode == status, result.stdout + result.stderr
                    return result.stderr

                interrupt = work / "interrupt"
                interrupt.touch()
                assert "fixture interrupted before second upload" in stage(original, 1)
                interrupt.unlink()
                state = work / "release-handoffs/example/project" / TAG / command(root, "git", "rev-parse", "HEAD")
                journal = state / "staging.json"
                partial = journal.read_bytes()
                recorded = json.loads(partial)["assets"]
                assert set(recorded) == {CRATE}
                controller = json.loads((work / "controller.json").read_bytes())
                assert Path(controller["site"]).resolve().is_relative_to(work / "release-handoffs")
                assert not (launcher / ".venv").exists()
                retry = ["--set", "release_environment", controller["environment"]] if legacy else []
                if legacy:
                    assert "local inputs or installed runtime changed" in stage([], 1)
                else:
                    module = Path(controller["site"]) / "workflow_tool/__init__.py"
                    saved = work / "original-module"
                    module.rename(saved)
                    try:
                        module.write_bytes(b"changed runtime bytes\n")
                        assert "differ from the published wheel" in stage(retry, 1)
                    finally:
                        saved.replace(module)
                assert journal.read_bytes() == partial
                assert len(json.loads((work / "remote.json").read_bytes())) == 1
                stage(retry, 0)
                transfer = json.loads((state / "transfer.json").read_bytes())
                assert journal.read_bytes() == (state / "transfer.json").read_bytes()
                assert transfer["state"] == "complete"
                assert transfer["dependencies_sha256"] == json.loads(partial)["dependencies_sha256"]
                assert transfer["assets"][CRATE] == recorded[CRATE]
                assert [a["name"] for a in json.loads((work / "remote.json").read_bytes())] == [CRATE, "acceptance.json"]
