"""Discovery and saved-copy contracts exercised from isolated distributions too."""

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path

import pytest

from research_repo_tools.cli import main
from research_repo_tools.complete_runs import CompletePolicy, UniformCount
from research_repo_tools.criterion_baselines import SavedSamplePlan, load_saved_sample, validate_saved_sample
from research_repo_tools.criterion_inventory import (
    CriterionInventory,
    DiscoveryCommand,
    DiscoveryPlan,
    discover_inventory,
    load_discovery,
    parse_benchmark_list,
    parse_inventory,
    serialize_inventory,
)
from research_repo_tools.evidence import deterministic_json
from research_repo_tools.toml_source import string_literal
from tests.doubles import Recorder, attribute, raises, substitute
from tests.fixtures import snapshot

IDS = ("flat café", "group / size 2")
RAW_FILES = ("benchmark.json", "estimates.json", "sample.json", "tukey.json")


def samples(root: Path) -> CompletePolicy:
    for index, identity in enumerate(IDS):
        fresh = root / f"sanitized_{index}" / "new"
        fresh.mkdir(parents=True)
        data = {
            "benchmark.json": {"full_id": identity},
            "estimates.json": {
                stat: {"point_estimate": 10, "confidence_interval": {"lower_bound": 8, "upper_bound": 12, "confidence_level": 0.95}}
                for stat in ("mean", "median")
            },
            "sample.json": {"iters": [1, 2, 3], "times": [10, 20, 30]},
            "tukey.json": [1, 2, 3, 4],
        }
        for filename, value in data.items():
            (fresh / filename).write_bytes(json.dumps(value, ensure_ascii=False).encode("utf-8") + b"\r\n")
        shutil.copytree(fresh, fresh.parent / "v1.2.3")
    return CompletePolicy(IDS, sampling=UniformCount(3))


class TestCriterionConsumer:
    def test_saved_runtime_names_required_inventory_and_declared_storage(self, subtests):
        with tempfile.TemporaryDirectory(prefix="saved café ") as directory:
            root = Path(directory)
            policy = samples(root / "release output")
            inventory = CriterionInventory((("native", IDS),))
            (root / "inventory.json").write_bytes(serialize_inventory(inventory))
            configuration = """schema=2
inventory="inventory.json"
required=["flat café", "group / size 2"]
raw-files=["benchmark.json", "estimates.json", "sample.json", "tukey.json"]
sample-count=3
[storage-paths]
"flat café"="sanitized_0"
"group / size 2"="sanitized_1"
"""
            (root / "saved.toml").write_text(configuration, encoding="utf-8", newline="\n")
            argv = ["--root", str(root), "performance", "verify-saved", "saved.toml", "--saved-sample", "v1.2.3", "--criterion-dir", "release output"]
            with redirect_stdout(io.StringIO()):
                assert main(argv) == 0
            plan = load_saved_sample(root, "saved.toml", saved_sample="v1.2.3", criterion_dir="release output")
            assert plan.policy == policy
            for value in ("NEW", "../v1", "bad name", "v1;echo"):
                with subtests.test(value=value), pytest.raises(ValueError):
                    load_saved_sample(root, "saved.toml", saved_sample=value)
            for paths in (
                ((IDS[0], "wrong"),),
                ((IDS[0], "sanitized_1"), (IDS[1], "sanitized_0")),
                ((IDS[0], "same"), (IDS[1], "SAME")),
            ):
                with subtests.test(paths=paths), pytest.raises(ValueError):
                    validate_saved_sample(root / "release output", "v1.2.3", policy, storage_paths=paths)
            # Fresh and saved agree with each other after the whole directory moves.
            (root / "release output/sanitized_0").rename(root / "release output/misplaced")
            with redirect_stderr(io.StringIO()) as errors:
                assert main(argv) == 1
            assert "required storage path" in errors.getvalue()
            (root / "inventory.json").write_bytes(serialize_inventory(CriterionInventory((("native", (IDS[0],)),))))
            with pytest.raises(ValueError, match="omits required"):
                load_saved_sample(root, "saved.toml", saved_sample="v1.2.3")

    def test_storage_paths_reject_name_aliases_and_component_overlaps_without_resolving(self, subtests):
        policy = CompletePolicy(IDS, sampling=UniformCount(3))
        for left, right in (
            ("same", "same"),
            ("same", "SAME"),
            ("caf\u00e9/case", "cafe\u0301/CASE"),
            ("group", "group/case"),
            ("CAF\u00c9/case", "cafe\u0301"),
        ):
            with subtests.test(left=left, right=right), pytest.raises(ValueError, match="duplicate|overlapping"):
                SavedSamplePlan("criterion", "v1.2.3", policy, storage_paths=((IDS[0], left), (IDS[1], right)))
        for left, right in (("group", "group-extra"), ("CAF\u00c9/first", "cafe\u0301/second")):
            paths = ((IDS[1], right), (IDS[0], left))
            with subtests.test(left=left, right=right), attribute(Path, "resolve", raises(AssertionError("storage names must not resolve"))):
                plan = SavedSamplePlan("criterion", "v1.2.3", policy, storage_paths=paths)
                assert plan.storage_paths == tuple(sorted(paths))

    def test_native_record_boundaries_preserve_unicode_and_reject_controls(self, subtests):
        identities = ("group\u0085case", "group\u2028case", "group\u2029case")
        for newline in ("\n", "\r\n"):
            assert parse_benchmark_list(newline.join(f"{identity}: benchmark" for identity in identities)) == identities
        for separator in ("\v", "\f", "\x1c", "\x1d", "\x1e", "\r"):
            with subtests.test(separator=separator), pytest.raises(ValueError):
                parse_benchmark_list(f"prefix{separator}case: benchmark\n")
        with tempfile.TemporaryDirectory() as directory:
            code = "import json, sys; sys.stdout.buffer.write(json.loads(sys.argv[1]).encode('utf-8'))"
            listing = "\r\n".join(f"{identity}: benchmark" for identity in identities) + "\r\n"
            plan = DiscoveryPlan((DiscoveryCommand("unicode", (sys.executable, "-I", "-c", code, json.dumps(listing))),))
            assert discover_inventory(Path(directory), plan).expected == identities

    def test_mixed_case_path_overlays_reach_native_children(self, subtests):
        python = Path(sys.executable)
        selected = str(python.parent)
        code = (
            "import os, subprocess, sys; assert os.environ['PATH'] == sys.argv[1]; "
            "subprocess.run([sys.argv[2], '-I', '-c', 'pass'], check=True, timeout=30); print('case: benchmark')"
        )
        with tempfile.TemporaryDirectory(prefix="path café ") as directory:
            root = Path(directory)
            inherited = {key: value for key, value in os.environ.items() if key.casefold() != "path"}
            for spelling in ("Path", "path", "inherited"):
                with subtests.test(spelling=spelling):
                    environment = () if spelling == "inherited" else ((spelling, selected),)
                    base = inherited | ({"Path": selected} if spelling == "inherited" else {"PATH": str(root / "absent")})
                    command = DiscoveryCommand("path", (python.name, "-I", "-c", code, selected, python.name), environment=environment)
                    assert discover_inventory(root, DiscoveryPlan((command,)), env=base).expected == ("case",)
            ambiguous = inherited | {"PATH": selected, "Path": str(root / "absent")}
            with pytest.raises(ValueError, match="unambiguous"):
                discover_inventory(root, DiscoveryPlan((replace(command, environment=()),)), env=ambiguous)
            assert discover_inventory(root, DiscoveryPlan((replace(command, environment=(("path", selected),)),)), env=ambiguous).expected == ("case",)

    def test_raw_filenames_reject_case_and_unicode_aliases(self, subtests):
        policy = CompletePolicy(("case",), sampling=UniformCount(3))
        for names in (("tukey.json", "TUKEY.json"), ("caf\u00e9.json", "cafe\u0301.json")):
            with subtests.test(names=names), pytest.raises(ValueError, match="unique"):
                SavedSamplePlan("criterion", "v1.2.3", policy, raw_files=(*RAW_FILES[:3], *names))
        assert SavedSamplePlan("criterion", "v1.2.3", policy, raw_files=(*RAW_FILES[:3], "café.json")).raw_files == (
            "benchmark.json",
            "café.json",
            "estimates.json",
            "sample.json",
        )

    def test_nonregular_core_files_are_rejected_before_reading(self, subtests):
        original = Path.is_file
        for sample in ("new", "v1.2.3"):
            for filename in RAW_FILES[:3]:
                with subtests.test(sample=sample, filename=filename), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory).resolve()
                    policy = samples(root)
                    target = root / "sanitized_0" / sample / filename

                    def regular(path):
                        return False if path == target else original(path)

                    with attribute(Path, "is_file", regular), pytest.raises(ValueError, match="regular"):
                        validate_saved_sample(root, "v1.2.3", policy)

    def test_native_fifo_core_file_rejection_is_bounded(self):
        mkfifo = getattr(os, "mkfifo", None)
        if mkfifo is None:
            pytest.skip("native FIFO creation is unavailable")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            samples(root)
            target = root / "sanitized_0/v1.2.3/sample.json"
            target.unlink()
            mkfifo(target)
            assert stat.S_ISFIFO(target.stat().st_mode)
            assert not target.is_file()
            code = (
                "import sys\nfrom pathlib import Path\n"
                "from research_repo_tools.complete_runs import CompletePolicy, UniformCount\n"
                "from research_repo_tools.criterion_baselines import validate_saved_sample\n"
                "try:\n    validate_saved_sample(Path(sys.argv[1]), 'v1.2.3', CompletePolicy(('flat café','group / size 2'), sampling=UniformCount(3)))\n"
                "except ValueError as error:\n    assert 'regular' in str(error); sys.stdout.buffer.write(b'rejected nonregular core\\n')\n"
                "else:\n    raise AssertionError('FIFO accepted')\n"
            )
            result = subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(root)], capture_output=True, timeout=5, check=True)
            assert result.stdout == b"rejected nonregular core\n"
            assert stat.S_ISFIFO(target.stat().st_mode)

    def test_list_semantic_ids_noise_newlines_and_rejections(self, subtests):
        for newline in ("\n", "\r\n"):
            output = newline.join(["Compiling fixture", "Gnuplot unavailable", *(f"{identity}: benchmark" for identity in reversed(IDS)), "", "test: test"])
            assert parse_benchmark_list(output) == IDS
        for output in (
            "noise only",
            ": benchmark",
            " x: benchmark",
            "x:benchmark",
            "x: benchmark extra",
            "x: benchmark ",
            "x\0: benchmark",
            "x: benchmark\nx: benchmark",
        ):
            with subtests.test(output=output), pytest.raises(ValueError):
                parse_benchmark_list(output)
        with pytest.raises(TypeError):
            parse_benchmark_list(b"x: benchmark")

    def test_native_discovery_cwd_environment_and_private_output(self):
        with tempfile.TemporaryDirectory(prefix="inventory café ") as directory:
            root = Path(directory)
            work = root / "working café"
            work.mkdir()
            retained = root / "retained"
            retained.mkdir()
            evidence = retained / "old.json"
            evidence.write_bytes(b"old evidence\r\n")
            script = work / "list.py"
            script.write_text(
                "import os, sys\nfrom pathlib import Path\n"
                "assert Path.cwd().name == 'working café'\nassert os.environ['SELECTED'] == 'suite'\n"
                "home=Path(os.environ['CRITERION_HOME'])\n(home/'discovery.json').write_bytes(b'private')\n"
                "sys.stdout.buffer.write('noise\\r\\ngroup / size 2: benchmark\\r\\nflat café: benchmark\\r\\n'.encode('utf-8'))\n"
                "sys.stderr.buffer.write('warning café\\r\\n'.encode('utf-8'))\n",
                encoding="utf-8",
                newline="\n",
            )
            config = f"""schema=1
required=["flat café"]
[[suites]]
name="suite"
command=[{string_literal(sys.executable)}, "-I", "-X", "utf8", "list.py"]
cwd="working café"
timeout=20
environment={{SELECTED="suite", criterion_home={string_literal(str(retained))}}}
"""
            (root / "discovery.toml").write_text(config, encoding="utf-8", newline="\n")
            plan = load_discovery(root, "discovery.toml")
            inventory = discover_inventory(
                root,
                plan,
                env=os.environ | {"SELECTED": "parent", "CRITERION_HOME": str(retained), "PYTHONUTF8": "0", "PYTHONIOENCODING": "ascii"},
            )
            assert inventory.expected == IDS
            assert parse_inventory(serialize_inventory(inventory)) == inventory
            assert evidence.read_bytes() == b"old evidence\r\n"
            assert list(retained.iterdir()) == [evidence]
            for candidate, message in ((replace(plan, required=("missing",)), "omits required"), (replace(plan, excluded=("missing",)), "excluded IDs")):
                with pytest.raises(ValueError, match=message):
                    discover_inventory(root, candidate)
            duplicate = DiscoveryPlan((plan.suites[0], replace(plan.suites[0], name="another")))
            with pytest.raises(ValueError, match="across suites"):
                discover_inventory(root, duplicate)
            excluded = discover_inventory(root, replace(plan, required=(), excluded=(IDS[0],)))
            assert excluded.expected == (IDS[1],)
            with redirect_stdout(io.StringIO()):
                assert main(["--root", str(root), "performance", "discover", "discovery.toml", "--output", "inventory.json"]) == 0
            original = (root / "inventory.json").read_bytes()
            with redirect_stderr(io.StringIO()) as errors:
                assert main(["--root", str(root), "performance", "discover", "discovery.toml", "--output", "inventory.json"]) == 1
            assert "already exists" in errors.getvalue()
            assert (root / "inventory.json").read_bytes() == original

    def test_discovery_failures_and_configuration_rejected_before_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            command = DiscoveryCommand("suite", (sys.executable, "-c", "import sys; print('x: benchmark'); sys.exit(2)"), timeout=10)
            with pytest.raises(subprocess.CalledProcessError):
                discover_inventory(root, DiscoveryPlan((command,)))
            slow = replace(command, command=(sys.executable, "-c", "import time; time.sleep(10)"), timeout=1)
            with pytest.raises(subprocess.TimeoutExpired):
                discover_inventory(root, DiscoveryPlan((slow,)))
            invalid = (
                lambda: replace(command, command="native --list"),
                lambda: replace(command, cwd="../outside"),
                lambda: replace(command, timeout=True),
                lambda: replace(command, environment=(("Flags", "1"), ("FLAGS", "2"))),
                lambda: replace(command, environment=(("INVALID=KEY", "1"),)),
                lambda: replace(command, environment=(("KEY", "\0"),)),
                lambda: DiscoveryPlan((command, command)),
                lambda: CriterionInventory((("suite", ("x", "x")),)),
                lambda: CriterionInventory((("suite", ("x",)),), ("x",)),
            )
            with substitute("research_repo_tools.criterion_inventory.run_command", Recorder()) as run:
                for build in invalid:
                    with pytest.raises(ValueError):
                        build()
                (root / "bad.toml").write_bytes(b"schema=1\nsuites=[]\nunknown=1\n")
                with pytest.raises(ValueError):
                    load_discovery(root, "bad.toml")
                assert not run.calls
            raw = json.loads(serialize_inventory(CriterionInventory((("suite", ("x",)),))))
            for key, value in (("schema", "unsupported"), ("suites", {"suite": "x"}), ("excluded", ["missing"]), ("extra", True)):
                with pytest.raises(ValueError):
                    parse_inventory(deterministic_json(raw | {key: value}))

    def test_saved_complete_bytes_and_cli_inventory_configuration(self):
        with tempfile.TemporaryDirectory(prefix="saved café ") as directory:
            root = Path(directory)
            policy = samples(root / "criterion")
            result = validate_saved_sample(root / "criterion", "v1.2.3", policy, raw_files=RAW_FILES)
            assert tuple(case.full_id for case in result.cases) == IDS
            assert result.cases[0].storage_path == "sanitized_0"
            assert result.cases[0].benchmark.endswith(b"\r\n")
            (root / "inventory.json").write_bytes(serialize_inventory(CriterionInventory((("suite", IDS),))))
            (root / "saved.toml").write_bytes(
                b'schema=1\ncriterion-dir="criterion"\nsaved-sample="v1.2.3"\ninventory="inventory.json"\nsample-count=3\n'
                b'raw-files=["benchmark.json","estimates.json","sample.json","tukey.json"]\n'
            )
            assert load_saved_sample(root, "saved.toml").policy == policy
            with redirect_stdout(io.StringIO()) as output:
                assert main(["--root", str(root), "performance", "verify-saved", "saved.toml"]) == 0
            assert "Verified 2" in output.getvalue()

    @pytest.mark.parametrize("filename", RAW_FILES)
    @pytest.mark.parametrize("failure", ["missing", "malformed", "newline"])
    def test_failed_saved_copy_after_success_and_each_raw_file(self, tmp_path, filename, failure):
        policy = samples(tmp_path)
        destination = tmp_path / "sanitized_0/v1.2.3" / filename
        if failure == "missing":
            # A successful producer writes the fresh measurement but omits the saved copy.
            fresh = tmp_path / "sanitized_0/new" / filename
            payload = fresh.read_bytes()
            destination.unlink()
            fresh.unlink()
            producer = "import sys; from pathlib import Path; Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())"
            subprocess.run([sys.executable, "-I", "-B", "-c", producer, fresh], input=payload, check=True, timeout=30)
            assert fresh.read_bytes() == payload
            assert not destination.exists()
            diagnostic = "missing required Criterion raw file" if filename == "tukey.json" else "incomplete Criterion sample"
        elif failure == "malformed":
            destination.write_bytes(b"{broken")
            diagnostic = "invalid .*tukey.json" if filename == "tukey.json" else "invalid Criterion"
        else:
            original = destination.read_bytes()
            assert original.endswith(b"\r\n")
            destination.write_bytes(original.replace(b"\r\n", b"\n"))
            diagnostic = "saved baseline differs from fresh measurement"
        before = snapshot(tmp_path)
        with pytest.raises(ValueError, match=diagnostic):
            validate_saved_sample(tmp_path, "v1.2.3", policy, raw_files=RAW_FILES)
        assert snapshot(tmp_path) == before

    def test_stale_extra_samples_and_statistical_policy_on_both_samples(self, subtests):
        for sample in ("new", "v1.2.3"):
            for failure in ("extra", "identity", "count", "interval", "tukey"):
                with subtests.test(sample=sample, failure=failure), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    policy = samples(root)
                    selected = root / "sanitized_0" / sample
                    if failure == "extra":
                        extra = root / "stale" / sample
                        shutil.copytree(selected, extra)
                        (extra / "benchmark.json").write_bytes(b'{"full_id":"stale"}')
                    elif failure == "identity":
                        (selected / "benchmark.json").write_bytes(b'{"full_id":"stale"}')
                    elif failure == "count":
                        (selected / "sample.json").write_bytes(b'{"iters":[1,2],"times":[10,20]}')
                    elif failure == "interval":
                        data = json.loads((selected / "estimates.json").read_bytes())
                        data["mean"]["confidence_interval"]["confidence_level"] = 0.9
                        (selected / "estimates.json").write_bytes(deterministic_json(data))
                    else:
                        for name in ("new", "v1.2.3"):
                            (root / "sanitized_0" / name / "tukey.json").write_bytes(b"invalid identical JSON")
                    with pytest.raises(ValueError):
                        validate_saved_sample(root, "v1.2.3", policy, raw_files=RAW_FILES)

    def test_unsafe_names_raw_files_and_missing_inventory_never_modify_evidence(self, subtests):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            policy = samples(root)
            for name in ("new", "NEW", "base", "change", "report", "../escape", "a/b", "a\\b", "a:b", "CON", "trailing.", "with space"):
                with subtests.test(name=name), pytest.raises(ValueError):
                    validate_saved_sample(root, name, policy)
            for files in (("sample.json",), (*RAW_FILES, "tukey.json"), (*RAW_FILES, "../other.json"), (*RAW_FILES, "binary.bin")):
                with pytest.raises(ValueError):
                    SavedSamplePlan("criterion", "v1.2.3", policy, raw_files=files)
            with pytest.raises(ValueError, match="distinct"):
                validate_saved_sample(root, "v1.2.3", policy, fresh_sample="V1.2.3")
            shutil.rmtree(root / "sanitized_0/v1.2.3")
            with pytest.raises(ValueError, match="inventory differs"):
                validate_saved_sample(root, "v1.2.3", policy)
