"""Installed public workflow checks using small representative retained inputs."""

import csv
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from contextlib import chdir, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_repo_tools.ci import export_environment
from research_repo_tools.cli import main
from research_repo_tools.criterion import ConfidenceInterval, Estimate, Sample, parse_comparison
from research_repo_tools.evidence import Provenance, deterministic_json, publish_evidence, sha256
from research_repo_tools.legacy_evidence import convert_csv
from research_repo_tools.measurement import MeasurementConfig, measure_checkout, measure_pair
from research_repo_tools.performance_reports import load_report_plan
from research_repo_tools.process import ExecutableNotFoundError, format_exception_diagnostics
from research_repo_tools.publication import preview_publication, publish_publication
from research_repo_tools.release_assets import GitHubRelease, download_release_asset, package_baseline, read_baseline
from research_repo_tools.release_pairs import ReleasePair
from research_repo_tools.selection import argument_batches
from research_repo_tools.toml_source import string_literal
from research_repo_tools.validation import run_checks
from research_repo_tools.worktrees import apply_snapshot, capture_snapshot, temporary_worktree
from tests.doubles import Recorder, attribute, raises, returns, substitute, temporary_mapping
from tests.fixture_environment import git_environment
from tests.fixtures import snapshot as file_snapshot
from tests.fixtures.performance_reports import retained

LEGACY_CONFIG = b"""schema = 1
schema-field = "schema"
schemas = ["old/v1"]
hash-field = "sha256"
header = ["schema", "name", "coverage", "bp", "bl", "bu", "cp", "cl", "cu"]
benchmark = "name"
statistic = "median"
unit = "ns"
equal = [["baseline.release", "baseline.label"]]
[constants]
schema = "old-csv/v1"
[coverage]
column = "coverage"
common = "paired"
added = "added"
missing = "missing"
[baseline]
point = "bp"
lower = "bl"
upper = "bu"
[current]
point = "cp"
lower = "cl"
upper = "cu"
[sources.baseline]
revision = "baseline.revision"
release = "baseline.release"
record = "baseline"
[sources.current]
revision = "current.revision"
release = "current.release"
record = "current"
"""


def legacy() -> tuple[bytes, bytes]:
    payload = b"schema,name,coverage,bp,bl,bu,cp,cl,cu\r\nold-csv/v1,shared,paired,10,8,12,5,4,6\r\nold-csv/v1,new,added,,,,3,,\r\n"
    manifest = deterministic_json(
        {
            "schema": "old/v1",
            "sha256": sha256(payload),
            "baseline": {"revision": "a" * 40, "release": "v1.0.0", "label": "v1.0.0", "source_digest": "b" * 64},
            "current": {"revision": "c" * 40, "release": "v1.1.0", "source_digest": "d" * 64},
        }
    )
    return payload, manifest


class TestWorkflowConsumer:
    def test_measurement_cleanup_retains_original_failure_and_workspace(self, resources, subtests) -> None:
        for original in (ValueError("source capture failed"), KeyboardInterrupt("measurement interrupted")):
            with subtests.test(original=original), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                cleanup = OSError("workspace removal failed")
                retained = []
                rmdir = Path.rmdir

                def remove(path):
                    if path.name.startswith("research-measurement-"):
                        retained.append(path)
                        resources.callback(rmdir, path)
                        raise cleanup
                    return rmdir(path)

                with (
                    substitute("research_repo_tools.measurement.capture_source", raises(original)),
                    attribute(Path, "rmdir", remove),
                    pytest.raises(BaseExceptionGroup) as caught,
                ):
                    measure_pair(
                        root, MeasurementConfig((sys.executable, "bench.py"), ("src",), ("bench.py",)), ReleasePair("v1.1.0", "v1.0.0"), backend="export"
                    )
                assert caught.value.exceptions == (original, cleanup)
                assert len(retained) == 1
                assert retained[0].is_dir()
                assert str(retained[0]) in format_exception_diagnostics(caught.value)
                assert list(root.iterdir()) == []

    def test_snapshot_capture_disables_index_refresh_and_fsmonitor(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve() / "source"
            root.mkdir()
            (root / "new.bin").write_bytes(b"new\r\n\xff")
            index = Path(temporary) / "index-model"
            index.write_bytes(b"original index")
            hooks = []

            def git(args, **kwargs):
                if "--show-prefix" in args:
                    payload = b""
                elif "rev-parse" in args:
                    payload = b"a" * 40
                elif "diff" in args:
                    # Model Git's optional stat-cache refresh and fsmonitor hook.
                    if "--no-optional-locks" not in args or "diff.autoRefreshIndex=false" not in args:
                        index.write_bytes(b"refreshed index")
                    if "core.fsmonitor=false" not in args:
                        hooks.append("fsmonitor")
                    payload = b"binary patch\r\n"
                elif "ls-files" in args:
                    payload = b"new.bin\0"
                else:
                    pytest.fail(f"unexpected Git command: {args}")
                return subprocess.CompletedProcess(args, 0, payload, b"")

            with (
                substitute("research_repo_tools.worktrees.run_git_bytes", git),
                substitute("research_repo_tools.worktrees.select_files", returns(("new.bin",))),
            ):
                snapshot = capture_snapshot(root)
            assert snapshot.patch == b"binary patch\r\n"
            assert snapshot.untracked[0][:2] == ("new.bin", b"new\r\n\xff")
            assert index.read_bytes() == b"original index"
            assert hooks == []

    def test_measurement_vectors_reject_strings_and_freeze_lists(self, subtests):
        for field in ("command", "sources", "harness", "compatible", "probes"):
            for invalid in ("echo", b"echo"):
                with subtests.test(field=field, invalid=invalid):
                    values = {"command": ("echo",), "sources": ("source",), "harness": ("source",)}
                    values[field] = (("tool", invalid),) if field == "probes" else invalid
                    with pytest.raises(ValueError, match="must be an array"):
                        MeasurementConfig(**values)  # ty: ignore[invalid-argument-type] -- malformed public boundary input
        arguments = ["echo", "literal argument"]
        probe = ["echo", "version"]
        configuration = MeasurementConfig(arguments, ["source"], ["source"], probes=[("tool", probe)])  # ty: ignore[invalid-argument-type] -- defensive freezing
        arguments.append("changed")
        probe.append("changed")
        assert configuration.command == ("echo", "literal argument")
        assert configuration.probes == (("tool", ("echo", "version")),)

    def test_setup_sync_uses_explicit_consumer_root_despite_uv_selectors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            root, invocation = parent / "consumer", parent / "invocation"
            root.mkdir()
            invocation.mkdir()
            (root / "pyproject.toml").write_bytes(b'[tool.uv]\nrequired-version="==0.12.18"\n')
            (root / ".python-version").write_bytes(b"3.15\n")
            (root / "uv.lock").write_bytes(b"version=1\n")
            originals = {path: path.read_bytes() for path in root.iterdir()}
            selectors = {name: str(invocation) for name in ("UV_PROJECT", "UV_WORKING_DIR", "UV_WORKING_DIRECTORY", "UV_ENV_FILE")}
            environment = {**selectors, "PATH": "managed/bin", "UV_PROJECT_ENVIRONMENT": str(parent / "chosen venv")}
            calls = []

            def run(command, args, **kwargs):
                calls.append((args, kwargs))
                output = str(parent / "user bin") if args[:2] == ["tool", "dir"] else ""
                return subprocess.CompletedProcess([command, *args], 0, output, "")

            status = SimpleNamespace(name="uv", required="0.12.18", actual="0.12.18", path="uv", ok=True)
            with (
                chdir(invocation),
                temporary_mapping(os.environ, selectors),
                substitute("research_repo_tools.toolchain.Runtime.sync", returns(None)),
                substitute("research_repo_tools.toolchain.Runtime.uv_status", returns(status)),
                substitute("research_repo_tools.toolchain.Runtime.inspect", returns([])),
                substitute("research_repo_tools.toolchain.Runtime.environment", returns(environment)),
                substitute("research_repo_tools.toolchain_setup._probe", returns(status)),
                substitute("research_repo_tools.toolchain_setup.run_safe_command", run),
                redirect_stdout(io.StringIO()),
            ):
                assert main(["--root", str(root), "setup"]) == 0
            args, options = next(call for call in calls if call[0][0] == "sync")
            assert args == ["sync", "--locked", "--managed-python"]
            assert options["cwd"] == root
            assert not selectors.keys() & options["env"].keys()
            assert options["env"]["UV_PROJECT_ENVIRONMENT"] == str(parent / "chosen venv")
            assert options["env"]["PATH"] == "managed/bin"
            assert {path: path.read_bytes() for path in root.iterdir()} == originals

    def test_grouped_cli_failures_preserve_expected_diagnostics(self, subtests) -> None:
        for failure in (ExecutableNotFoundError("benchmark executable missing"), TypeError("invalid measurement input")):
            with subtests.test(failure=type(failure).__name__), tempfile.TemporaryDirectory() as directory:
                error = ExceptionGroup("measurement and cleanup failed", [failure, RuntimeError("retained recovery checkout")])
                out, err = io.StringIO(), io.StringIO()
                with substitute("research_repo_tools.cli.run", raises(error)), redirect_stdout(out), redirect_stderr(err):
                    assert (
                        main(["--root", directory, "performance", "measure", "benchmark.toml", "--payload", "result.json", "--manifest", "evidence.json"]) == 1
                    )
                assert out.getvalue() == ""
                assert str(failure) in err.getvalue()
                assert "retained recovery checkout" in err.getvalue()
                assert "Traceback" not in err.getvalue()

    def test_grouped_cli_failures_still_raise_unexpected_members(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bug = KeyError("unexpected implementation failure")
            error = ExceptionGroup("combined failure", [RuntimeError("retained recovery checkout"), bug])
            err = io.StringIO()
            with substitute("research_repo_tools.cli.run", raises(error)), redirect_stderr(err), pytest.raises(ExceptionGroup) as caught:
                main(["--root", directory, "performance", "measure", "benchmark.toml", "--payload", "result.json", "--manifest", "evidence.json"])
            assert caught.value.exceptions == (bug,)
            assert "retained recovery checkout" in err.getvalue()

    def test_explicit_asset_digest_is_validated_before_download(self, subtests) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            destination = root / "baseline.tar.gz"
            destination.write_bytes(b"original")
            payload = b"downloaded asset"
            release = GitHubRelease("owner/repo", "v1.0.0", 1, False, False, False, ((destination.name, 2, len(payload), None),))
            with (
                substitute("research_repo_tools.release_assets.lookup_release", Recorder(returns(release))) as lookup,
                substitute("research_repo_tools.release_assets._download", Recorder(returns(payload))) as download,
            ):
                for digest in ("", "bad", "A" * 64, "0" * 63):
                    with subtests.test(digest=digest), pytest.raises(ValueError, match="SHA-256"):
                        download_release_asset(root, "owner/repo", "v1.0.0", destination.name, destination, expected_sha256=digest)
                    assert not lookup.calls
                    assert not download.calls
                    assert destination.read_bytes() == b"original"
                with pytest.raises(ValueError, match="SHA-256"):
                    download_release_asset(root, "owner/repo", "v1.0.0", destination.name, destination, expected_sha256=sha256(b"other"))
                assert destination.read_bytes() == b"original"
                for digest in (sha256(payload), None):
                    download_release_asset(root, "owner/repo", "v1.0.0", destination.name, destination, expected_sha256=digest)
                    assert destination.read_bytes() == payload

    @pytest.mark.parametrize(
        ("group", "names", "expected"),
        [
            ("ci", ["EXPORTED_VALUE"], "EXPORTED_VALUE=café\n".encode()),
            ("tectonic", [], b"TECTONIC_DEP_BACKEND=pkg-config\n"),
            ("toolchain", [], b"PATH=managed/bin\n"),
        ],
    )
    def test_cli_export_explicit_paths_use_consumer_root(self, tmp_path, monkeypatch, capsys, group, names, expected) -> None:
        root, invocation = tmp_path / "consumer", tmp_path / "invocation"
        root.mkdir()
        invocation.mkdir()
        (root / "pyproject.toml").write_bytes(b'[tool.uv]\nrequired-version="==0.12.18"\n')
        (root / ".python-version").write_bytes(b"3.15\n")
        monkeypatch.chdir(invocation)
        monkeypatch.setenv("EXPORTED_VALUE", "café")
        monkeypatch.setenv("GITHUB_ENV", "runner-env")
        with (
            substitute("research_repo_tools.tectonic.discover_environment", returns({"TECTONIC_DEP_BACKEND": "pkg-config"})),
            substitute("research_repo_tools.toolchain.Runtime.inspect", returns([])),
            substitute("research_repo_tools.toolchain.Runtime.environment", returns({"PATH": "managed/bin", "UV_PYTHON_INSTALL_DIR": "managed/python"})),
        ):
            target = root / f"{group}-env"
            target.write_bytes(b"EXISTING=yes\r\n")
            command = ["--root", str(root), group, "export", *names]
            assert main([*command, "--file", target.name]) == 0
            payload = target.read_bytes()
            assert payload.startswith(b"EXISTING=yes\r\n")
            assert expected in payload
            if group == "toolchain":
                assert b"UV_PYTHON_INSTALL_DIR=managed/python\n" in payload
            assert not (invocation / target.name).exists()
            absolute = invocation / f"absolute-{group}"
            assert main([*command, "--file", str(absolute)]) == 0
            assert expected in absolute.read_bytes()
            assert main(command) == 0
            assert expected in (invocation / "runner-env").read_bytes()
            assert not (root / "runner-env").exists()
            for missing in (None, ""):
                if missing is None:
                    monkeypatch.delenv("GITHUB_ENV")
                else:
                    monkeypatch.setenv("GITHUB_ENV", missing)
                assert main(command) == 1
                assert f"{group} export requires --file or GITHUB_ENV" in capsys.readouterr().err

    def test_toolchain_run_resolves_paths_before_launch_from_consumer_root(self, subtests) -> None:
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            root, invocation = parent / "consumer", parent / "invocation"
            root.mkdir()
            invocation.mkdir()
            name = "check.exe" if os.name == "nt" else "check"
            for base in (root, invocation):
                (base / "bin").mkdir()
                program = base / "bin" / name
                program.write_bytes(b"synthetic executable; native launch is intercepted")
                program.chmod(0o700)
            (root / "pyproject.toml").write_bytes(b'[tool.uv]\nrequired-version="==0.12.18"\n')
            (root / ".python-version").write_bytes(b"3.15\n")
            with (
                chdir(invocation),
                substitute("research_repo_tools.toolchain.Runtime.inspect", returns([])),
                substitute("research_repo_tools.toolchain.Runtime.environment", returns({**os.environ, "PATH": "bin"})),
                substitute("subprocess.run", Recorder(returns(subprocess.CompletedProcess([], 23)))) as launch,
            ):
                for command in (f"./bin/{name}", name):
                    with subtests.test(command=command):
                        assert main(["--root", str(root), "toolchain", "run", "--", command, "literal argument"]) == 23
                        assert Path(launch.calls[-1].args[0][0]) == root / "bin" / name
                        assert launch.calls[-1].args[0][1:] == ["literal argument"]
                        assert launch.calls[-1].kwargs["cwd"] == root

    def test_environment_export_rejects_malformed_and_duplicate_names_before_append(self, subtests) -> None:
        for raw in ('["GOOD", []]', '["GOOD", {}]', '["GOOD", null]', '["GOOD", "GOOD"]', "[]", '"GOOD"'):
            with subtests.test(names=raw), tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / "environment"
                original = b"EXISTING=yes\r\n"
                destination.write_bytes(original)
                with pytest.raises(ValueError, match="invalid environment name|nonempty unique sequence"):
                    export_environment(destination, json.loads(raw), environment={"GOOD": "valid"})
                assert destination.read_bytes() == original

    def test_cli_measure_and_baseline_with_modeled_git_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "Cargo.toml").write_bytes(b'[package]\nname="fixture"\nversion="1.1.0"\n')
            (root / "point.txt").write_bytes(b"5")
            (root / "benchmark.py").write_bytes(
                b"import json\nfrom pathlib import Path\n"
                b"p=Path('target/criterion/work/new/estimates.json')\np.parent.mkdir(parents=True)\n"
                b"p.write_bytes(json.dumps({'median':{'point_estimate':int(Path('point.txt').read_bytes())}}).encode())\n"
            )
            (root / "benchmark.toml").write_text(
                "schema=1\ncommand=[" + string_literal(sys.executable) + ',"benchmark.py"]\nsources=["benchmark.py","point.txt"]\nharness=["benchmark.py"]\n',
                encoding="utf-8",
                newline="\n",
            )
            created = []

            @contextmanager
            def worktree(source, destination, revision, *, allow_git_mutations):
                assert allow_git_mutations
                destination.mkdir()
                created.append(destination)
                shutil.copyfile(source / "benchmark.py", destination / "benchmark.py")
                (destination / "point.txt").write_bytes(b"10" if destination.name == "baseline" else b"5")
                try:
                    yield destination
                finally:
                    shutil.rmtree(destination)

            def revision(path, reference):
                return ("a" if reference == "v1.0.0" or path.name == "baseline" else "b") * 40

            base = ["--root", str(root), "performance"]
            with (
                substitute("research_repo_tools.measurement.temporary_worktree", worktree),
                substitute("research_repo_tools.measurement.resolve_revision", revision),
            ):
                assert (
                    main(
                        [
                            *base,
                            "measure",
                            "benchmark.toml",
                            "v1.1.0",
                            "v1.0.0",
                            "--allow-git-mutations",
                            "--payload",
                            "pair.json",
                            "--manifest",
                            "pair.evidence.json",
                        ]
                    )
                    == 0
                )
            assert len(created) == 2
            assert all(not path.exists() for path in created)
            assert parse_comparison((root / "pair.json").read_bytes()).comparisons[0].speedup == 2
            assert not (root / "target").exists()

            def verify(root, tag, files, *, revision):
                assert (tag, revision, files["point.txt"]) == ("v1.1.0", "b" * 40, b"5")

            with (
                substitute("research_repo_tools.measurement.resolve_revision", revision),
                substitute("research_repo_tools.performance_workflows.resolve_revision", revision),
                substitute("research_repo_tools.process.run_git_bytes", returns(subprocess.CompletedProcess([], 0, b"", b""))),
                substitute("research_repo_tools.publication.verify_tagged_files", verify),
            ):
                assert main([*base, "baseline", "benchmark.toml", "v1.1.0", "baseline.tar.gz"]) == 0
            sample, source = read_baseline(root / "baseline.tar.gz", expected_tag="v1.1.0")
            assert sample.estimates[0][1].point == 5
            assert dict(source.context)["mode"] == "tag"

    def test_legacy_baseline_hashes_identity_and_no_partial_shared_fallback(self) -> None:
        configuration = b"""schema=1
schema-field="schema"
schemas=[1,2]
metadata="criterion/metadata.json"
criterion="criterion"
sample="{tag}"
statistic="median"
unit="ns"
[source]
revision="commit"
release="tag"
record="$"
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            archive = root / "old.tar.gz"
            members = {
                "criterion/metadata.json": deterministic_json({"schema": 1, "tag": "v1.0.0", "commit": "a" * 40}),
                "criterion/work/v1.0.0/estimates.json": b'{"median":{"point_estimate":10,"confidence_interval":{"lower_bound":8,"upper_bound":12,"confidence_level":0.95}}}',
            }

            def write_archive():
                with tarfile.open(archive, "w:gz") as output:
                    for name, data in members.items():
                        member = tarfile.TarInfo(name)
                        member.size = len(data)
                        output.addfile(member, io.BytesIO(data))
                with tarfile.open(archive) as stored:
                    assert stored.getnames() == list(members)

            write_archive()
            original = archive.read_bytes()
            sample, source = read_baseline(archive, legacy_configuration=configuration, expected_tag="v1.0.0")
            assert sample.estimates[0][1] == Estimate(10, ConfidenceInterval(8, 12, 0.95))
            assert source.source_sha256 is None
            assert source.harness_sha256 is None
            assert dict(source.context)["legacy.archive-sha256"] == sha256(original)
            assert archive.read_bytes() == original
            from research_repo_tools import archives

            extract_members = archives._extract

            def replace_after_extraction(*args):
                extract_members(*args)
                archive.write_bytes(b"a later archive revision")

            with attribute(archives, "_extract", Recorder(replace_after_extraction)) as extraction:
                retained, origin = read_baseline(archive, legacy_configuration=configuration, expected_tag="v1.0.0")
            assert len(extraction.calls) == 1
            assert retained == sample
            assert dict(origin.context)["legacy.archive-sha256"] == sha256(original)
            assert archive.read_bytes() == b"a later archive revision"
            archive.write_bytes(original)
            with pytest.raises(ValueError, match="release|tag"):
                read_baseline(archive, legacy_configuration=configuration, expected_tag="v1.1.0")
            members["sample.json"] = b"broken shared data"
            write_archive()
            with pytest.raises(ValueError, match="exactly"):
                read_baseline(archive, legacy_configuration=configuration, expected_tag="v1.0.0")

    def test_measurement_with_real_child_and_modeled_git_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "benchmark.py").write_bytes(
                b"from pathlib import Path\n"
                b"p=Path('target/criterion/workload/new/estimates.json')\np.parent.mkdir(parents=True)\n"
                b'p.write_bytes(b\'{"median":{"point_estimate":2}}\')\n'
            )
            config = MeasurementConfig((sys.executable, "benchmark.py"), ("benchmark.py",), ("benchmark.py",))
            with substitute("research_repo_tools.measurement.resolve_revision", returns("a" * 40)):
                sample, provenance = measure_checkout(root, config, "v1.0.0", mode="tag")
                assert sample == Sample((("workload", Estimate(2)),))
                assert dict(provenance.context)["fingerprint-schema"] == "research-repo-tools/files/v1"
                with pytest.raises(ValueError, match="already exists"):
                    measure_checkout(root, config, "v1.0.0", mode="tag")

    def test_linked_worktree_destination_fails_before_git(self, subtests) -> None:
        for native in (False, True):
            with subtests.test(native=native), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                target = root / "target"
                target.mkdir()
                linked = root / "linked"
                if native:
                    if os.name == "nt":
                        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(linked), str(target)], check=True, capture_output=True, timeout=30)
                        assert linked.is_junction()
                        assert not linked.is_symlink()
                    else:
                        linked.symlink_to(target, target_is_directory=True)
                        assert linked.is_symlink()
                else:
                    linked.mkdir()
                original = Path.is_junction
                with (
                    attribute(Path, "is_junction", lambda path: (not native and path == linked) or original(path)),
                    substitute("research_repo_tools.worktrees.run_git_bytes", Recorder(raises(AssertionError("Git must not run")))) as git,
                ):
                    with pytest.raises(ValueError, match="symlink|junction"):
                        with temporary_worktree(root, linked / "checkout", "a" * 40, allow_git_mutations=True):
                            pytest.fail("linked destination accepted")
                    assert not git.calls
                assert tuple(target.iterdir()) == ()

    @pytest.mark.skipif(os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1", reason="Git mutations disabled by local policy")
    def test_native_binary_snapshot_and_worktree_cleanup(self, resources) -> None:
        resources.enter_context(temporary_mapping(os.environ, git_environment(), clear=True))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "source"
            root.mkdir()

            def git(*args: str) -> bytes:
                return subprocess.run(["git", "--no-pager", "-c", "commit.gpgsign=false", *args], cwd=root, check=True, capture_output=True, timeout=60).stdout

            git("init")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.invalid")
            git("config", "core.autocrlf", "false")
            (root / "tracked.bin").write_bytes(b"before\0\r\n")
            (root / ".gitattributes").write_bytes(b"* -text\n")
            git("add", ".")
            git("commit", "-m", "fixture")
            (root / "tracked.bin").write_bytes(b"after\xff\0\r\n")
            (root / "new file.txt").write_bytes(b"new\r\n")
            before = git("status", "--porcelain=v1", "-z")
            snapshot = capture_snapshot(root)
            destination = root.parent / "checkout"
            with temporary_worktree(root, destination, snapshot.revision, allow_git_mutations=True) as checkout:
                apply_snapshot(checkout, snapshot)
                assert (checkout / "tracked.bin").read_bytes() == b"after\xff\0\r\n"
                assert (checkout / "new file.txt").read_bytes() == b"new\r\n"
            assert not destination.exists()
            assert git("status", "--porcelain=v1", "-z") == before

    def test_published_assets_cli_uses_retained_baselines_without_measurement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for tag, point in (("v1.0.0", 10), ("v1.1.0", 5)):
                package_baseline(Sample((("workload", Estimate(point)),)), Provenance("a" * 40, context=(("release", tag),)), root / f"{tag}.tar.gz")

            def download(root, repository, tag, name, destination):
                assert repository == "owner/repo"
                assert name == f"baseline-{tag}.tar.gz"
                shutil.copyfile(root / f"{tag}.tar.gz", destination)

            with substitute("research_repo_tools.release_assets.download_release_asset", download):
                assert (
                    main(
                        [
                            "--root",
                            str(root),
                            "performance",
                            "assets",
                            "v1.1.0",
                            "v1.0.0",
                            "--repository",
                            "owner/repo",
                            "--asset-template",
                            "baseline-{tag}.tar.gz",
                            "--payload",
                            "comparison.json",
                            "--manifest",
                            "manifest.json",
                            "--report",
                            "report.md",
                        ]
                    )
                    == 0
                )
            comparison = parse_comparison((root / "comparison.json").read_bytes())
            assert comparison.comparisons[0].speedup == 2
            assert b"v1.1.0" in (root / "report.md").read_bytes()

    def test_legacy_conversion_preserves_originals_and_digest_meaning(self) -> None:
        payload, manifest = legacy()
        converted = convert_csv(payload, manifest, LEGACY_CONFIG)
        comparison = parse_comparison(converted.payload)
        assert comparison.comparisons[0].speedup == 2
        assert comparison.missing_baseline == ("new",)
        for _, source in converted.sources:
            assert source.source_sha256 is None
            assert source.harness_sha256 is None
            assert dict(source.context)["legacy.payload-sha256"] == sha256(payload)
        with pytest.raises(ValueError, match="SHA-256"):
            convert_csv(payload.replace(b"\r\n", b"\n"), manifest, LEGACY_CONFIG)
        malformed = payload.replace(b"new,added", b"new,paired")
        data = json.loads(manifest)
        data["sha256"] = sha256(malformed)
        with pytest.raises(ValueError, match="coverage"):
            convert_csv(malformed, deterministic_json(data), LEGACY_CONFIG)

    def test_legacy_identity_comparisons_preserve_nested_json_types(self) -> None:
        payload, manifest = legacy()
        data = json.loads(manifest)
        data.update(first={"flags": [True]}, second={"flags": [1]})
        config = LEGACY_CONFIG.replace(b'"baseline.release", "baseline.label"', b'"first", "second"')
        with pytest.raises(ValueError, match="identity selectors differ"):
            convert_csv(payload, deterministic_json(data), config)
        with pytest.raises(ValueError, match="legacy assertion failed"):
            convert_csv(payload, deterministic_json(data), LEGACY_CONFIG + b"\n[assertions.first]\nflags=[1]\n")
        config = LEGACY_CONFIG.replace(b'missing = "missing"', b'missing = "added"')
        with pytest.raises(ValueError, match="distinct CSV strings"):
            convert_csv(payload, manifest, config)

    def test_legacy_csv_provenance_uses_original_quoted_multiline_records(self) -> None:
        payload, manifest = legacy()
        payload = payload.replace(b"schema,name,", b"notes,schema,name,").replace(b"old-csv/v1,", b'"memo,\r\nline two",old-csv/v1,')
        data = json.loads(manifest)
        data["sha256"] = sha256(payload)
        config = LEGACY_CONFIG.replace(b'header = ["schema"', b'header = ["notes", "schema"')
        converted = convert_csv(payload, deterministic_json(data), config)
        comparison = parse_comparison(converted.payload)
        assert comparison.comparisons[0].speedup == 2
        assert comparison.missing_baseline == ("new",)
        assert dict(converted.sources[0][1].context)["legacy.payload-sha256"] == data["sha256"]

    @pytest.mark.parametrize("conflict", ["payload.json", "manifest.json", "report.md"])
    def test_conversion_preserves_conflicting_companions_as_a_group(self, tmp_path, capsys, conflict):
        payload, manifest = legacy()
        inputs = {"conversion.toml": LEGACY_CONFIG, "legacy.csv": payload, "legacy.json": manifest, conflict: b"previous result\r\n"}
        for name, data in inputs.items():
            (tmp_path / name).write_bytes(data)
        args = ["--root", str(tmp_path), "performance", "convert", "conversion.toml", "legacy.csv", "legacy.json"]
        assert main([*args, "--payload", "payload.json", "--manifest", "manifest.json", "--report", "report.md"]) == 1
        streams = capsys.readouterr()
        assert streams.out == "" and "immutable" in streams.err and conflict in streams.err
        assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == inputs

    def test_cli_conversion_promotion_rerender_and_export(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            payload, manifest = legacy()
            (root / "legacy.csv").write_bytes(payload)
            (root / "legacy.json").write_bytes(manifest)
            (root / "conversion.toml").write_bytes(LEGACY_CONFIG)
            (root / "report.toml").write_bytes(b'schema=1\ncurrent="docs/PERFORMANCE.md"\narchive="docs/evidence"\ntitle="Timing report"\n')
            base = ["--root", str(root), "performance"]
            convert = [*base, "convert", "conversion.toml", "legacy.csv", "legacy.json", "--payload", "new.json", "--manifest", "new.evidence.json"]
            assert main(convert) == 0
            companions = {root / name: (root / name).read_bytes() for name in ("new.json", "new.evidence.json")}
            assert main(convert) == 0
            assert {path: path.read_bytes() for path in companions} == companions
            assert (root / "legacy.csv").read_bytes() == payload
            assert (root / "legacy.json").read_bytes() == manifest
            assert main([*base, "promote", "report.toml", "--payload", "new.json", "--manifest", "new.evidence.json"]) == 0
            report = (root / "docs/PERFORMANCE.md").read_bytes()
            assert b"Baseline/current" in report
            assert main([*base, "promote", "report.toml", "--check"]) == 0
            assert (root / "docs/PERFORMANCE.md").read_bytes() == report
            assert main([*base, "export", "new.json", "new.evidence.json", "analysis.csv"]) == 0
            rows = list(csv.DictReader(io.StringIO((root / "analysis.csv").read_text(encoding="utf-8"), newline="")))
            assert {row["coverage"] for row in rows} == {"common", "added"}
            assert {row["unit"] for row in rows} == {"ns"}

    def test_promotion_preview_preserves_utf8_bytes(self, subtests) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            publish_evidence(retained(), root / "pair.json", root / "pair.evidence.json")
            (root / "report.toml").write_bytes('schema=1\ncurrent="docs/PERFORMANCE.md"\narchive="docs/evidence"\ntitle="café β → γ"\n'.encode())
            before = file_snapshot(root)
            expected = preview_publication(load_report_plan(root, "report.toml", payload="pair.json", manifest="pair.evidence.json")).encode()
            assert "café β → γ".encode() in expected
            command = ["--root", str(root), "performance", "promote", "report.toml", "--payload", "pair.json", "--manifest", "pair.evidence.json", "--preview"]
            for encoding in ("utf-8", "cp1252"):
                for newline in ("\n", "\r\n"):
                    with subtests.test(encoding=encoding, newline=newline):
                        with io.BytesIO() as buffer, io.TextIOWrapper(buffer, encoding=encoding, newline=newline) as stdout:
                            with substitute("sys.stdout", stdout):
                                assert main(command) == 0
                            stdout.flush()
                            assert buffer.getvalue() == expected
            assert file_snapshot(root) == before

    def test_promotion_archives_previous_pair_and_rejects_stale_or_conflicting_plans(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = root / "report.toml"
            config.write_bytes(b'schema=1\ncurrent="docs/PERFORMANCE.md"\narchive="docs/evidence"\ntitle="Timings"\n')
            publish_evidence(retained(), root / "new.json", root / "new.evidence.json")
            publish_publication(load_report_plan(root, "report.toml", payload="new.json", manifest="new.evidence.json"))
            first = (root / "docs/PERFORMANCE.md").read_bytes()
            publish_evidence(retained("v1.2.0", "v1.1.0"), root / "new.json", root / "new.evidence.json")
            plan = load_report_plan(root, "report.toml", payload="new.json", manifest="new.evidence.json")
            (root / "new.json").write_bytes(b"changed")
            with pytest.raises(ValueError, match="changed"):
                publish_publication(plan)
            assert (root / "docs/PERFORMANCE.md").read_bytes() == first
            publish_evidence(retained("v1.2.0", "v1.1.0"), root / "new.json", root / "new.evidence.json")
            publish_publication(load_report_plan(root, "report.toml", payload="new.json", manifest="new.evidence.json"))
            archived = root / "docs/evidence/v1.1.0-vs-v1.0.0.md"
            assert b"](v1.1.0-vs-v1.0.0.comparison.json)" in archived.read_bytes()
            assert b"v1.1.0-vs-v1.0.0.md" in (root / "docs/evidence/README.md").read_bytes()
            publish_evidence(retained(point=6), root / "new.json", root / "new.evidence.json")
            with pytest.raises(ValueError, match="immutable"):
                load_report_plan(root, "report.toml", payload="new.json", manifest="new.evidence.json")

    def test_current_report_can_share_its_archive_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "report.toml").write_bytes(b'schema=1\ncurrent="docs/evidence/current.md"\narchive="docs/evidence"\ntitle="Timings"\n')
            publish_evidence(retained(), root / "new.json", root / "new.evidence.json")
            publish_publication(load_report_plan(root, "report.toml", payload="new.json", manifest="new.evidence.json"))
            current = root / "docs/evidence/current.md"
            first = current.read_bytes()
            assert publish_publication(load_report_plan(root, "report.toml")) == ()
            assert b"current.md" not in (root / "docs/evidence/README.md").read_bytes()
            publish_evidence(retained("v1.2.0", "v1.1.0"), root / "new.json", root / "new.evidence.json")
            publish_publication(load_report_plan(root, "report.toml", payload="new.json", manifest="new.evidence.json"))
            assert current.read_bytes() != first
            assert (root / "docs/evidence/v1.1.0-vs-v1.0.0.md").read_bytes() == first
            assert (root / "docs/evidence/README.md").read_bytes() == b"# Archived performance reports\n\n- [v1.1.0-vs-v1.0.0](v1.1.0-vs-v1.0.0.md)\n"
            assert publish_publication(load_report_plan(root, "report.toml")) == ()

    def test_baseline_asset_environment_and_configured_example(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            sample = Sample((("example", Estimate(2, ConfidenceInterval(1, 4, 0.95))),), "mean", "us")
            provenance = Provenance("a" * 40, context=(("release", "v1.0.0"),))
            package_baseline(sample, provenance, root / "baseline.tar.gz")
            assert read_baseline(root / "baseline.tar.gz") == (sample, provenance)
            export_environment(root / "environment", ["PATH"], environment={"PATH": "C:\\Program Files\\bin;D:\\bin"})
            assert (root / "environment").read_bytes() == b"PATH=C:\\Program Files\\bin;D:\\bin\n"
            config = f'schema=1\n[[checks]]\nname="example"\ncommand=[{string_literal(sys.executable)}, "-c", "print(12345)"]\nexpect=["12345"]\n'
            (root / "checks.toml").write_text(config, encoding="utf-8", newline="\n")
            run_checks(root, "checks.toml")
            (root / "checks.toml").write_text(config.replace('expect=["12345"]', 'expect=["missing"]'), encoding="utf-8", newline="\n")
            with pytest.raises(ValueError, match="missing expected"):
                run_checks(root, "checks.toml")
            assert argument_batches(["lint"], ["space name", "-option"], batch_size=1) == (("lint", "./space name"), ("lint", "./-option"))
