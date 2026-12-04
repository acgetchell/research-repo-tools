"""Installed independent preparation and README retry boundaries."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from unittest.mock import patch

from research_repo_tools.cli import main
from research_repo_tools.criterion import COMPARISON_SCHEMA, Estimate, Sample, compare_samples, serialize_comparison
from research_repo_tools.evidence import Evidence, Provenance, fingerprint_files, serialize_evidence
from research_repo_tools.performance_release import (
    load_performance_release,
    load_preparation,
    load_readme_plan,
    measure_release,
    parse_preparation,
    prepare_performance,
    select_measurement_pair,
)
from research_repo_tools.performance_reports import load_report_plan
from research_repo_tools.publication import publish_publication
from research_repo_tools.release_discovery import PublishedRelease

CURRENT = "b" * 40
BASELINE = "a" * 40


def fixture(root):
    (root / "pyproject.toml").write_bytes(b'[project]\nname="fixture"\nversion="1.1.0"\n')
    (root / "source.py").write_bytes(b"# scientific fixture caf\xc3\xa9\r\n")
    (root / "measurement.toml").write_bytes(b'schema=1\ncommand=["inert"]\nsources=["source.py"]\nharness=["source.py"]\nminimum-release="v1.0.0"\n')
    (root / "report.toml").write_bytes(b'schema=1\ncurrent="report.md"\narchive="history"\ntitle="Timings"\n')
    (root / "release.toml").write_bytes(
        b'schema=1\nrepository="example/project"\nmeasurement="measurement.toml"\nreport="report.toml"\n'
        b'publication="publication.toml"\npreparation="scratch/preparation.json"\npayload="scratch/run.json"\nmanifest="scratch/evidence.json"\n'
    )
    (root / "README.md").write_bytes(b"# Results\r\n\r\n<!-- BEGIN -->\r\nold\r\n<!-- END -->\r\n")
    (root / "references.txt").write_bytes(b"Current: v1.1.0\nBaseline: v1.0.0\n")
    (root / "publication.toml").write_bytes(b"""schema=1
document="README.md"
payload="history/v1.1.0-vs-v1.0.0.comparison.json"
manifest="history/v1.1.0-vs-v1.0.0.evidence.json"
begin="<!-- BEGIN -->"
end="<!-- END -->"
unit="ns"
rows=[{benchmark="case", label="Case"}]
current-sources=["source.py"]
current-harness=["source.py"]
[provenance.baseline]
[provenance.current]
[[references]]
path="pyproject.toml"
pattern='version="(?P<value>[^"\\r\\n]+)"'
source="version"
[[references]]
path="references.txt"
pattern='Current: (?P<value>[^\\r\\n]+)'
source="tag"
[[references]]
path="references.txt"
pattern='Baseline: (?P<value>[^\\r\\n]+)'
source="previous-tag"
""")
    return load_performance_release(root, "release.toml")


def evidence(root):
    payload = serialize_comparison(compare_samples(Sample((("case", Estimate(10)),)), Sample((("case", Estimate(5)),))))
    digest = fingerprint_files(root, (Path("source.py"),))
    return Evidence(
        payload,
        COMPARISON_SCHEMA,
        tuple(
            (phase, Provenance(revision, digest, digest, (("release", tag), ("fingerprint-schema", "research-repo-tools/files/v1"))))
            for phase, revision, tag in (("baseline", BASELINE, "v1.0.0"), ("current", CURRENT, "v1.1.0"))
        ),
    )


def suite_fixture(root, *, bounds="", scheduled=False):
    settings = fixture(root)
    declaration = f"schema={6 if scheduled else 5}\n"
    if scheduled:
        declaration += 'schedule={order="alternating",trials=2}\n'
    declaration += f"""[[suites]]
name="shared"
contract="shared-v1"
{bounds}
[suites.measurement]
schema=4
minimum-release="v1.0.0"
backend="export"
harness-mode="common"
sources=["source.py"]
harness=["source.py"]
workloads=["source.py"]
sample-count=2
series=[{{name="baseline",phase="baseline",select={{include=["*"]}}}}, {{name="current",phase="current",select={{include=["*"]}}}}]
[suites.measurement.probes]
fixture=["inert"]
"""
    for phase in ("baseline", "current"):
        declaration += f"""[suites.measurement.phases.{phase}]
command=["inert"]
gate=["inert","gate"]
[suites.measurement.phases.{phase}.discovery]
required=["case"]
suites=[{{name="shared",command=["inert","--list"]}}]
"""
    (root / "measurement.toml").write_text(declaration, encoding="utf-8", newline="\n")
    return settings


class TestPreparation(unittest.TestCase):
    def test_release_intent_accepts_public_cuda_wheel_from_trusted_simple_index(self):
        self.models()
        with tempfile.TemporaryDirectory(prefix="CUDA provenance ") as temporary:
            root = Path(temporary).resolve()
            settings = fixture(root)
            index = "https://download.pytorch.org/whl/cu134"
            host = "download-r2.pytorch.org"
            filename = "torch-2.15.0+cu134-cp315-cp315-manylinux_2_28_x86_64.whl"
            url = f"https://{host}/whl/cu134/" + filename.replace("+", "%2B")
            digest = "802615df50d4b1174c0df683faf537d280ab77ace3fafef539b75597e41e10a6"
            marker = "platform_machine == 'x86_64' and sys_platform == 'linux'"
            manifest = root / "pyproject.toml"
            manifest.write_bytes(
                manifest.read_bytes()
                + (
                    'requires-python=">=3.15,<3.16"\ndependencies=["torch==2.15.0+cu134"]\n'
                    f'[tool.uv]\nenvironments=["{marker}"]\n[tool.uv.sources]\ntorch={{index="pytorch-cu134"}}\n'
                    f'[[tool.uv.index]]\nname="pytorch-cu134"\nurl="{index}"\nexplicit=true\n'
                ).encode()
            )
            (root / "dependency-sources.toml").write_bytes(
                (
                    'schema=1\n[projects.fixture]\necosystem="python"\n[[projects.fixture.index-sources]]\n'
                    f'package="torch"\nversion="2.15.0+cu134"\nindex="pytorch-cu134"\nurl="{index}"\nartifact-hosts=["{host}"]\n'
                ).encode()
            )
            (root / "uv.lock").write_bytes(
                (
                    f'version=1\nrevision=5\nrequires-python="==3.15.*"\nresolution-markers=["{marker}"]\nsupported-markers=["{marker}"]\n'
                    '[[package]]\nname="fixture"\nversion="1.1.0"\nsource={virtual="."}\ndependencies=[{name="torch"}]\n'
                    f'[package.metadata]\nrequires-dist=[{{name="torch",specifier="==2.15.0+cu134",index="{index}"}}]\n'
                    f'[[package]]\nname="torch"\nversion="2.15.0+cu134"\nsource={{registry="{index}"}}\nwheels=[{{url="{url}",hash="sha256:{digest}"}}]\n'
                ).encode()
            )
            metadata = f'<a href="{url}#sha256={digest}">{filename}</a>'.encode()
            environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("UV_")}
            with patch.dict(os.environ, environment, clear=True), patch("research_repo_tools._registry_requests._OPENER.open") as lookup:
                page = index + "/torch/"
                response = lookup.return_value.__enter__.return_value
                response.status, response.url, response.length = 200, page, 0
                response.read.return_value = metadata
                self.assertEqual(main(["--root", str(root), "performance", "prepare", "release.toml", "--release-intent"]), 0)
                self.assertEqual(load_preparation(root, settings).current_revision, CURRENT)
                lookup.assert_called_once()
                (request,) = lookup.call_args.args
                self.assertEqual((request.get_method(), request.full_url), ("GET", page))
                self.assertEqual(
                    request.get_header("Accept"), "application/vnd.pypi.simple.v1+json, application/vnd.pypi.simple.v1+html;q=0.9, text/html;q=0.8"
                )
                response.read.assert_called_once_with(1024 * 1024 + 1)

    def test_suite_selection_enforces_active_floors_with_availability_boundaries(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for scheduled in (False, True):
                for bounds, current, baseline, accepted in (
                    ("", "v1.1.0", "v0.9.0", False),
                    ("", "v0.9.0", "v1.1.0", False),
                    ("", "v1.1.0", "v1.0.0", True),
                    ("", "v1.2.0", "v1.1.0", True),
                    ('since="v1.0.0"', "v1.0.0", "v0.9.0", True),
                    ('since="v1.0.0"', "v0.9.0", "v1.0.0", True),
                    ('since="v0.9.0"', "v1.1.0", "v0.9.0", False),
                    ('before="v0.9.0"', "v0.9.1", "v0.9.0", True),
                    ('before="v0.9.1"', "v1.1.0", "v0.9.0", False),
                ):
                    with self.subTest(scheduled=scheduled, bounds=bounds, current=current, baseline=baseline):
                        suite_fixture(root, bounds=bounds, scheduled=scheduled)
                        with (
                            patch("research_repo_tools.source_exports.capture_source", side_effect=AssertionError("selection captured source")),
                            patch("research_repo_tools.common_measurement.run_command_live", side_effect=AssertionError("selection measured")),
                        ):
                            if accepted:
                                pair, working = select_measurement_pair(root, "measurement.toml", mode="explicit", current=current, baseline=baseline)
                                self.assertEqual((pair.current, pair.baseline, working), (current, baseline, False))
                            else:
                                with self.assertRaisesRegex(ValueError, "requires v1.0.0 or newer"):
                                    select_measurement_pair(root, "measurement.toml", mode="explicit", current=current, baseline=baseline)

    def test_suite_selection_checks_every_active_suite_floor(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            suite_fixture(root)
            path = root / "measurement.toml"
            declaration = path.read_text(encoding="utf-8")
            second = declaration.split("\n", 1)[1].replace('name="shared"\n', 'name="second"\n').replace('minimum-release="v1.0.0"', 'minimum-release="v1.2.0"')
            path.write_text(declaration + second, encoding="utf-8", newline="\n")
            with self.assertRaisesRegex(ValueError, "requires v1.2.0 or newer"):
                select_measurement_pair(root, "measurement.toml", mode="explicit", current="v1.2.0", baseline="v1.1.0")
            path.write_text(declaration + second.replace('name="second"\n', 'name="second"\nsince="v1.2.0"\n'), encoding="utf-8", newline="\n")
            pair, working = select_measurement_pair(root, "measurement.toml", mode="explicit", current="v1.2.0", baseline="v1.1.0")
            self.assertEqual((pair.current, pair.baseline, working), ("v1.2.0", "v1.1.0", False))

    def test_suite_preparation_cli_rejection_preserves_existing_record(self):
        self.models()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = suite_fixture(root)
            args = ["--root", str(root), "performance", "prepare", "release.toml"]
            destination = root / settings.preparation
            for existing in (False, True):
                if existing:
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(main(args), 0)
                    original = destination.read_bytes()
                    self.assertEqual(load_preparation(root, settings).pair.baseline, "v1.0.0")
                else:
                    original = None
                errors = io.StringIO()
                output = io.StringIO()
                with (
                    patch(
                        "research_repo_tools.performance_release.published_releases",
                        return_value=(PublishedRelease("v0.9.0", datetime(2024, 1, 1, tzinfo=UTC)),),
                    ),
                    patch("research_repo_tools.common_measurement.run_command_live", side_effect=AssertionError("preparation measured")),
                    redirect_stderr(errors),
                    redirect_stdout(output),
                ):
                    self.assertEqual(main(args), 1)
                self.assertIn("requires v1.0.0 or newer", errors.getvalue())
                self.assertNotIn("Saved preparation", output.getvalue())
                self.assertEqual(destination.read_bytes() if destination.exists() else None, original)

    @unittest.skipIf(os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1", "Git-mutating fixture disabled")
    def test_native_preparation_preserves_index_and_refs(self):
        from research_repo_tools.process import run_git_bytes

        environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.enterContext(patch.dict(os.environ, environment, clear=True))
        with tempfile.TemporaryDirectory(prefix="native préparation ") as temporary:
            root = Path(temporary).resolve()
            settings = fixture(root)
            (root / ".gitignore").write_bytes(b"scratch/\n")

            def git(*arguments):
                return run_git_bytes(
                    [
                        "--no-pager",
                        "-c",
                        "core.autocrlf=false",
                        "-c",
                        "commit.gpgsign=false",
                        "-c",
                        f"core.hooksPath={root / 'disabled-hooks'}",
                        "-c",
                        "user.name=Fixture",
                        "-c",
                        "user.email=fixture@example.invalid",
                        *arguments,
                    ],
                    cwd=root,
                ).stdout

            git("init", "--template=")
            git("add", ".")
            git("commit", "-m", "fixture")
            git("tag", "v1.0.0")
            head = git("--no-pager", "rev-parse", "HEAD").decode().strip()
            before = {path: path.read_bytes() for path in (root / ".git").rglob("*") if path.is_file()}
            with patch(
                "research_repo_tools.performance_release.published_releases", return_value=(PublishedRelease("v1.0.0", datetime(2024, 1, 1, tzinfo=UTC)),)
            ):
                record = prepare_performance(root, settings)
            self.assertEqual((record.current_revision, record.baseline_revision), (head, head))
            self.assertEqual(load_preparation(root, settings), record)
            self.assertEqual({path: path.read_bytes() for path in (root / ".git").rglob("*") if path.is_file()}, before)
            # An unignored output is rejected, even if the parent exists.
            with self.assertRaisesRegex(ValueError, "ignored"):
                prepare_performance(root, replace(settings, preparation="unignored.json"))
            self.assertFalse((root / "unignored.json").exists())

    def models(self):
        self.refs = {"HEAD": CURRENT, "v1.1.0": "c" * 40, "v1.0.0": BASELINE, "v0.9.0": "d" * 40}
        self.calls = []

        def git(args, **kwargs):
            self.calls.append(args)
            self.assertIn(args[1], ("ls-files", "check-ignore", "show-ref"))
            if args[1] == "show-ref":
                return subprocess.CompletedProcess(args, 1, b"")
            return subprocess.CompletedProcess(args, 0, b"")

        self.enterContext(patch("research_repo_tools.performance_release.run_git_bytes", side_effect=git))
        self.enterContext(patch("research_repo_tools.performance_release.resolve_revision", side_effect=lambda root, ref: self.refs[ref]))
        self.enterContext(
            patch("research_repo_tools.performance_release.published_releases", return_value=(PublishedRelease("v1.0.0", datetime(2024, 1, 1, tzinfo=UTC)),))
        )

    def test_release_preparation_guards_retained_inputs_before_fetch_and_discovery(self):
        from research_repo_tools.release_backup import acquisition_directory

        self.enterContext(patch.dict(os.environ))
        os.environ.pop("RRT_RELEASE_ACQUISITION", None)
        self.models()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve() / "release checkout"
            root.mkdir()
            settings = fixture(root)
            prepare_performance(root, settings)
            preparation = root / settings.preparation
            original = preparation.read_bytes()
            owner = acquisition_directory(root, settings.repository, "v1.1.0")
            checkpoint = root / "scratch/checkpoint"
            for path in (checkpoint, owner, root / settings.payload, root / settings.manifest):
                with self.subTest(path=path):
                    if path in (checkpoint, owner):
                        path.mkdir(parents=True)
                    else:
                        path.write_bytes(b"original retained evidence")
                    with patch(
                        "research_repo_tools.performance_release.select_measurement_pair", side_effect=AssertionError("rediscovered existing acquisition")
                    ):
                        self.calls.clear()
                        with self.assertRaisesRegex(ValueError, "existing acquisition"):
                            prepare_performance(root, settings, release_intent=True, checkpoint="scratch/checkpoint", fetch_tags=True, allow_git_mutations=True)
                        self.assertEqual(self.calls, [])
                        self.assertEqual(preparation.read_bytes(), original)
                    if path.is_dir():
                        path.rmdir()
                    else:
                        path.unlink()

    def test_prepare_measure_readme_and_retries_preserve_measurement_bytes(self):
        self.models()
        with tempfile.TemporaryDirectory(prefix="préparation ") as temporary:
            root = Path(temporary).resolve()
            settings = fixture(root)
            retained = evidence(root)
            with (
                patch("research_repo_tools.performance_acquisition.measure_pair", side_effect=AssertionError("preparation measured")),
                patch("research_repo_tools.publication.publish_publication", side_effect=AssertionError("preparation published")),
            ):
                record = prepare_performance(root, settings)
            self.assertEqual(record.identities, {"current": ("v1.1.0", CURRENT), "baseline": ("v1.0.0", BASELINE)})
            # Parsing in a separate interpreter proves the handoff needs no shell state.
            script = "from pathlib import Path; from research_repo_tools.performance_release import parse_preparation; import sys; r=parse_preparation(Path(sys.argv[1]).read_bytes()); print(r.current_revision, r.baseline_revision)"
            result = subprocess.run(
                [sys.executable, "-I", "-X", "utf8", "-c", script, str(root / settings.preparation)], check=True, capture_output=True, encoding="utf-8"
            )
            self.assertEqual(result.stdout.strip(), f"{CURRENT} {BASELINE}")
            captures = []

            def capture():
                captures.append(((root / settings.payload).read_bytes(), (root / settings.manifest).read_bytes()))
                self.assertFalse((root / "history").exists())

            with patch("research_repo_tools.performance_acquisition.measure_pair", return_value=retained) as acquire:
                measure_release(root, settings, allow_git_mutations=True, before_promotion=capture)
                self.assertEqual(acquire.call_count, 1)
            self.assertEqual(captures, [serialize_evidence(retained)])
            original_readme = (root / "README.md").read_bytes()
            files = {path: path.read_bytes() for folder in ("history", "scratch") for path in (root / folder).rglob("*") if path.is_file()}
            with (
                patch("research_repo_tools.performance_acquisition.measure_pair", side_effect=AssertionError("README measured")),
                patch("research_repo_tools.performance_release.published_releases", side_effect=AssertionError("README fetched provider state")),
            ):
                (root / "README.md").write_bytes(b"missing markers")
                with self.assertRaises(ValueError):
                    load_readme_plan(root, settings)
                (root / "README.md").write_bytes(original_readme)
                publish_publication(load_readme_plan(root, settings))
                first = (root / "README.md").read_bytes()
                self.assertNotEqual(first, original_readme)
                self.assertEqual(publish_publication(load_readme_plan(root, settings)), ())
                self.assertEqual((root / "README.md").read_bytes(), first)
                # Compatibility path never opens a missing preparation record.
                (root / settings.preparation).unlink()
                publish_publication(load_readme_plan(root, settings, identities=MappingProxyType(record.identities)))
            self.assertEqual(
                {path: path.read_bytes() for path in files if path != root / settings.preparation},
                {path: value for path, value in files.items() if path != root / settings.preparation},
            )

    def test_failed_handoff_capture_preserves_raw_evidence_for_offline_promotion_retry(self):
        self.models()
        with tempfile.TemporaryDirectory(prefix="capture retry café ") as temporary:
            root = Path(temporary).resolve()
            settings = fixture(root)
            prepare_performance(root, settings)
            original = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
            retained = evidence(root)
            raw = dict(zip((Path(settings.payload), Path(settings.manifest)), serialize_evidence(retained), strict=True))
            captures = []

            def capture():
                captures.append({name: (root / name).read_bytes() for name in raw})
                self.assertFalse((root / "report.md").exists())
                self.assertFalse((root / "history").exists())
                raise OSError("trusted receipt storage unavailable")

            with patch("research_repo_tools.performance_acquisition.measure_pair", return_value=retained) as acquire:
                with self.assertRaisesRegex(OSError, "trusted receipt storage unavailable"):
                    measure_release(root, settings, allow_git_mutations=True, before_promotion=capture)
                acquire.assert_called_once()
            self.assertEqual(captures, [raw])
            self.assertEqual({path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}, original | raw)
            with (
                patch("research_repo_tools.performance_acquisition.measure_pair", side_effect=AssertionError("retry reacquired")),
                patch("research_repo_tools.performance_release.published_releases", side_effect=AssertionError("retry queried provider")),
            ):
                retry = load_report_plan(root, settings.report, payload=settings.payload, manifest=settings.manifest)
                publish_publication(retry)
                self.assertEqual((root / "history/v1.1.0-vs-v1.0.0.comparison.json").read_bytes(), raw[Path(settings.payload)])
                self.assertEqual((root / "history/v1.1.0-vs-v1.0.0.evidence.json").read_bytes(), raw[Path(settings.manifest)])
                self.assertIn(b"current=v1.1.0 baseline=v1.0.0", (root / "report.md").read_bytes())
                self.assertEqual(publish_publication(load_report_plan(root, settings.report)), ())
            self.assertEqual({name: (root / name).read_bytes() for name in original | raw}, original | raw)

    def test_publication_chronology_and_published_vs_prospective_selection(self):
        self.models()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = fixture(root)
            published = (
                PublishedRelease("v1.1.0", datetime(2024, 1, 3, tzinfo=UTC)),
                PublishedRelease("v1.0.0", datetime(2024, 1, 1, tzinfo=UTC)),
                PublishedRelease("v1.0.1", datetime(2024, 1, 2, tzinfo=UTC)),
            )
            self.refs["v1.0.1"] = "e" * 40
            with patch("research_repo_tools.performance_release.published_releases", return_value=published):
                record = prepare_performance(root, settings)
                self.assertFalse(record.working_tree)
                self.assertEqual(record.current_revision, "c" * 40)
                self.assertEqual(record.pair.baseline, "v1.0.1")
                pair, working = select_measurement_pair(root, settings.measurement)
                self.assertEqual((pair, working), (record.pair, record.working_tree))
            explicit = replace(settings, mode="explicit", current="v1.1.0", baseline="v1.0.0")
            with patch("research_repo_tools.performance_release.published_releases", side_effect=AssertionError("explicit pair queried provider")):
                self.assertEqual(prepare_performance(root, explicit).current_revision, "c" * 40)
            for releases in ((), (PublishedRelease("v1.1.0", datetime(2024, 1, 1, tzinfo=UTC)),)):
                with patch("research_repo_tools.performance_release.published_releases", return_value=releases), self.assertRaises(ValueError):
                    prepare_performance(root, settings)
            with self.assertRaisesRegex(ValueError, "requires v1.0.0"):
                prepare_performance(root, replace(explicit, baseline="v0.9.0"))

    def test_missing_malformed_partial_and_stale_records_preserve_prior_outputs(self):
        self.models()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = fixture(root)
            with self.assertRaises(FileNotFoundError):
                load_preparation(root, settings)
            prepare_performance(root, settings)
            original = (root / settings.preparation).read_bytes()
            raw = json.loads(original)
            for payload in (
                b"",
                b"{}",
                original.replace(b'"current": {', b'"unknown": {'),
                json.dumps({**raw, "schema": "old/v0"}).encode(),
                original.replace(b'"working_tree": true', b'"working_tree": 1'),
                original.replace(CURRENT.encode(), b"short"),
                b'{"schema": 1, "schema": 2}',
            ):
                with self.subTest(payload=payload), self.assertRaises(ValueError):
                    parse_preparation(payload)
            for ref in ("HEAD", "v1.0.0"):
                prior = self.refs[ref]
                self.refs[ref] = "f" * 40
                with self.assertRaisesRegex(ValueError, "stale"):
                    load_preparation(root, settings)
                self.refs[ref] = prior
            # A tag created since preparation must agree with prospective HEAD.
            with (
                patch("research_repo_tools.performance_release.run_git_bytes", return_value=subprocess.CompletedProcess([], 0, b"")),
                self.assertRaisesRegex(ValueError, "prospective tag"),
            ):
                load_preparation(root, settings)
            with patch("research_repo_tools.performance_release.published_releases", side_effect=ValueError("provider failed")), self.assertRaises(ValueError):
                prepare_performance(root, settings)
            self.assertEqual((root / settings.preparation).read_bytes(), original)
            with self.assertRaisesRegex(ValueError, "allow-git-mutations"):
                prepare_performance(root, settings, fetch_tags=True)
            self.assertFalse(any("fetch" in command for command in self.calls))
            with (
                patch("research_repo_tools.performance_release.run_git_bytes", return_value=subprocess.CompletedProcess([], 1, b"")),
                self.assertRaisesRegex(ValueError, "ignored"),
            ):
                prepare_performance(root, settings)
            with patch("research_repo_tools.files._replace_path", side_effect=OSError("replacement denied")), self.assertRaises(OSError):
                prepare_performance(root, settings)
            self.assertEqual((root / settings.preparation).read_bytes(), original)

    def test_cli_partial_explicit_assertions_and_stale_plan_fail_without_reacquisition(self):
        self.models()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = fixture(root)
            args = ["--root", str(root), "performance"]
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main([*args, "prepare", "release.toml"]), 0)
            with patch("research_repo_tools.performance_acquisition.measure_pair", return_value=evidence(root)):
                measure_release(root, settings, allow_git_mutations=True)
            plan = load_readme_plan(root, settings)
            before = (root / "README.md").read_bytes()
            self.refs["HEAD"] = "f" * 40
            with self.assertRaisesRegex(ValueError, "stale"):
                publish_publication(plan)
            self.assertEqual((root / "README.md").read_bytes(), before)
            with redirect_stderr(io.StringIO()):
                self.assertEqual(main([*args, "readme", "release.toml", "--current-release", "v1.1.0"]), 1)


if __name__ == "__main__":
    unittest.main()
