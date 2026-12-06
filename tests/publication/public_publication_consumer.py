"""Publication contracts exercised against the checkout, installed wheel, and sdist."""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research_repo_tools import files as publication_files
from research_repo_tools.cli import main
from research_repo_tools.evidence import Evidence, fingerprint_files, load_evidence, publish_evidence
from research_repo_tools.postprocess_changelog import MarkdownFormatError
from research_repo_tools.publication import (
    GitCheck,
    GlobCheck,
    MarkerPair,
    plan_outputs,
    plan_publication,
    preview_publication,
    publish_publication,
    render_svg,
    render_table,
    replace_section,
    verify_tagged_files,
)
from research_repo_tools.publication_config import load_publication
from research_repo_tools.release_policy import FixedValue
from research_repo_tools.releases import ReleaseRule
from tests.fixture_environment import git_environment
from tests.fixtures.publication import DOCUMENT, LAYOUT, MARKERS, comparison, make_fixture


def fixture_git(root: Path, *args: str, input: bytes | None = None) -> bytes:
    """Run isolated fixture Git without commit or tag signing preferences."""
    return subprocess.run(
        ["git", "--no-pager", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        input=input,
        cwd=root,
        env=git_environment(),
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout.strip()


class TestPublicationConsumer(unittest.TestCase):
    def test_publication_checks_require_distinct_path_entries(self):
        with self.assertRaisesRegex(ValueError, "sequence"):
            GitCheck("v1.0.0", cast(Any, "ab"))
        for patterns, paths in ((iter(()), ("report",)), (("*.md",), iter(()))):
            with self.subTest(patterns=patterns, paths=paths), self.assertRaisesRegex(ValueError, "nonempty"):
                GlobCheck(cast(Any, patterns), cast(Any, paths))

    def test_preview_distinguishes_creating_an_empty_output_from_a_noop(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "source").write_bytes(b"source")
            outputs, inputs = {"empty.txt": b""}, {"source": b"source"}
            plan = plan_outputs(root, outputs, inputs=inputs)
            self.assertIn("empty.txt", preview_publication(plan))
            self.assertFalse((root / "empty.txt").exists())
            self.assertEqual(publish_publication(plan), (root / "empty.txt",))
            self.assertEqual((root / "empty.txt").read_bytes(), b"")
            self.assertEqual(preview_publication(plan_outputs(root, outputs, inputs=inputs)), "")

    def test_one_shot_protections_survive_planning_and_revalidation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "input.txt").write_bytes(b"source")
            (root / "retained").write_bytes(b"original")
            inputs = {"input.txt": b"source"}
            with self.assertRaisesRegex(ValueError, "immutable output differs"):
                plan_outputs(root, {"retained": b"replacement"}, inputs=inputs, immutable=iter(["retained"]))
            document = b"<!-- begin -->\nold\n<!-- end -->\n"
            (root / "README.md").write_bytes(document)
            glob = GlobCheck(("*.txt",), ("input.txt",))
            plan = plan_publication(root, "README.md", MarkerPair("<!-- begin -->", "<!-- end -->"), "new", inputs=inputs, glob_checks=iter([glob]))
            (root / "added.txt").write_bytes(b"new input")
            with self.assertRaisesRegex(ValueError, "inventory changed"):
                publish_publication(plan)
            self.assertEqual((root / "README.md").read_bytes(), document)

    def test_preview_preserves_unicode_separators_and_unterminated_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "input").write_bytes(b"source")
            (root / "report").write_bytes("old\u2028value".encode())
            plan = plan_outputs(root, {"report": "new\u2028value".encode()}, inputs={"input": b"source"})
            preview = preview_publication(plan)
            self.assertIn("-old\u2028value\n\\ No newline at end of file\n+new\u2028value\n\\ No newline at end of file\n", preview)

    def test_staging_edits_reject_before_replacing_any_output(self) -> None:
        for changed in ("evidence.json", "README.md", "figures/timing.svg"):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory(prefix="publication café ") as temporary:
                root = Path(temporary).resolve()
                make_fixture(root)
                plan = load_publication(root, "publication.toml")
                before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
                stage = publication_files._stage_writes

                def stage_then_edit(writes):
                    staged = stage(writes)
                    (root / changed).write_bytes(b"intervening edit\r\n\x00\xff")
                    return staged

                with patch.object(publication_files, "_stage_writes", side_effect=stage_then_edit):
                    with self.assertRaisesRegex(ValueError, "changed after planning"):
                        publish_publication(plan)
                before[Path(changed)] = b"intervening edit\r\n\x00\xff"
                self.assertEqual({path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}, before)
                self.assertEqual((root / "figures").exists(), changed == "figures/timing.svg")

    def test_formatter_receives_candidate_contents_and_binary_target_inventory(self) -> None:
        with tempfile.TemporaryDirectory(prefix="publication café ") as temporary:
            root = Path(temporary).resolve()
            original = b"# Results\r\n" + MARKERS.begin.encode() + b"\r\nold\r\n" + MARKERS.end.encode() + b"\r\n"
            (root / "README.md").write_bytes(original)
            (root / "format.toml").write_bytes(b"[global]\n")
            figures = {"new/data.csv": b"value\r\n42\r\n", "new/image.png": b"\x89PNG\0\xff", "new/Guide.MD": b"# New heading\n"}
            calls = []
            inventories = []

            def formatter(command, args, **kwargs):
                self.assertEqual(command, "rumdl")
                self.assertFalse((root / "new").exists())
                self.assertEqual((root / "README.md").read_bytes(), original)
                calls.append(args)
                if "--fix" in args:
                    self.assertIn("--extend-disable", args)
                    return subprocess.CompletedProcess(args, 0, kwargs["input"].replace("\r\n", "\n"), "")
                self.assertNotIn("--extend-disable", args)
                self.assertNotIn("--stdin-batch-closed-world", args)
                inventory = Path(args[args.index("--stdin-batch-targets") + 1])
                inventories.append(inventory)
                self.assertEqual(inventory.read_bytes(), (str(root / "new/data.csv") + "\0" + str(root / "new/image.png") + "\0").encode("utf-8"))
                records = kwargs["input"].split("\0")
                self.assertEqual(records[-1], "")
                documents = dict(zip(records[:-1:2], records[1::2], strict=True))
                self.assertEqual(documents[str(root / "new/Guide.MD")], "# New heading\n")
                self.assertIn("[Guide](new/Guide.MD#new-heading)", documents[str(root / "README.md")])
                return subprocess.CompletedProcess(args, 0, "", "")

            with patch("research_repo_tools.postprocess_changelog.run_safe_command", side_effect=formatter):
                plan = plan_publication(
                    root,
                    "README.md",
                    MARKERS,
                    "[Guide](new/Guide.MD#new-heading)",
                    inputs={"format.toml": b"[global]\n"},
                    figures=figures,
                    formatter="format.toml",
                )
            self.assertEqual(len(calls), 2)
            self.assertTrue(all(not path.exists() for path in inventories))
            self.assertFalse((root / "new").exists())
            publish_publication(plan)
            for name, expected in figures.items():
                self.assertEqual((root / name).read_bytes(), expected)

    @unittest.skipUnless(shutil.which("rumdl"), "native rumdl is not installed")
    def test_formatter_checks_proposed_markdown_fragments_and_real_workspace_links(self) -> None:
        for link, accepted in (("new/Guide.MD#new-heading", True), ("new/Guide.MD#old-heading", False), ("missing.csv", False)):
            with self.subTest(link=link), tempfile.TemporaryDirectory(prefix="publication café ") as temporary:
                root = Path(temporary).resolve()
                (root / "README.md").write_bytes(b"# Results\n" + MARKERS.begin.encode() + b"\nold\n" + MARKERS.end.encode() + b"\n")
                (root / "new").mkdir()
                (root / "new/Guide.MD").write_bytes(b"# Old heading\n")
                (root / "existing.md").write_bytes(b"# Existing\n")
                policy = b'[global]\nenable = ["MD051", "MD057"]\n'
                (root / "format.toml").write_bytes(policy)
                before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

                def prepare():
                    return plan_publication(
                        root,
                        "README.md",
                        MARKERS,
                        f"[Guide]({link})\n\n[Existing](existing.md#existing)",
                        inputs={"format.toml": policy},
                        figures={"new/Guide.MD": b"# New heading\n"},
                        formatter="format.toml",
                    )

                if accepted:
                    plan = prepare()
                    self.assertEqual(dict(plan.outputs)["new/Guide.MD"], b"# New heading\n")
                else:
                    with self.assertRaisesRegex(MarkdownFormatError, "MD051|MD057"):
                        prepare()
                self.assertEqual({path: path.read_bytes() for path in root.rglob("*") if path.is_file()}, before)

    def test_long_custom_links_preserve_destination_and_short_links(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = make_fixture(root)
            name = "details " + "x" * 100 + "(café).md"
            (root / name).write_bytes(b"# Original parameters\n")
            config = config.replace(
                'label = "Report", path = "report.md"',
                f'label = "Complete original measurement parameters and diagnostics", path = "{name}"',
            )
            (root / "publication.toml").write_text(config, encoding="utf-8", newline="\n")
            plan = load_publication(root, "publication.toml")
            content = dict(plan.outputs)["README.md"]
            from urllib.parse import quote

            destination = quote(name, safe="/.")
            self.assertIn(f"[rrt-performance-link-1]:\n  <{destination}>".encode(), content)
            self.assertIn(b"[Complete original measurement parameters and diagnostics][rrt-performance-link-1]", content)
            self.assertIn(b"[Evidence](evidence.json)", content)
            self.assertIn(name, dict(plan.originals))
            publish_publication(plan)
            self.assertEqual(publish_publication(load_publication(root, "publication.toml")), ())

    def test_glob_checks_require_complete_snapshotted_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "README.md").write_bytes(DOCUMENT)
            (root / "first.rs").write_bytes(b"first\r\n")
            (root / "second.rs").write_bytes(b"second\n")
            incomplete = {"first.rs": b"first\r\n"}
            check = GlobCheck(("*.rs",), ("second.rs", "first.rs"))
            with self.assertRaisesRegex(ValueError, "validated inputs"):
                plan_publication(root, "README.md", MARKERS, "Timings", inputs=incomplete, glob_checks=(check,))
            with self.assertRaisesRegex(ValueError, "inventory changed"):
                plan_publication(root, "README.md", MARKERS, "Timings", inputs=incomplete, glob_checks=(GlobCheck(("*.rs",), ("first.rs",)),))
            self.assertEqual((root / "README.md").read_bytes(), DOCUMENT)
            complete = {**incomplete, "second.rs": b"second\n"}
            plan = plan_publication(root, "README.md", MARKERS, "Timings", inputs=complete, glob_checks=(check,))
            self.assertEqual(publish_publication(plan), (root / "README.md",))

    def test_preparation_rechecks_source_and_harness_inventories_before_writing(self) -> None:
        for directory in ("source", "harness"):
            for mutation in ("add", "remove", "rename", "edit"):
                with self.subTest(directory=directory, mutation=mutation), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary).resolve()
                    config = make_fixture(root)
                    for name in ("source", "harness"):
                        (root / name).mkdir()
                        (root / name / "measured.rs").write_bytes(b"measured bytes\r\n")
                    retained = load_evidence(root / "evidence.json", root / "manifest.json")
                    sources = dict(retained.sources)
                    harness_digest = fingerprint_files(root, (Path("harness/measured.rs"),))
                    sources["current"] = replace(
                        sources["current"],
                        source_sha256=fingerprint_files(root, (Path("source/measured.rs"),)),
                        harness_sha256=harness_digest,
                        context=(("release", "v1.1.0"), ("mode", "working-tree"), ("fingerprint-schema", "research-repo-tools/files/v1")),
                    )
                    publish_evidence(
                        Evidence(retained.payload, retained.payload_schema, tuple(sources.items())), root / "evidence.json", root / "manifest.json"
                    )
                    baseline, current = config.split("[provenance.current]", 1)
                    config = (
                        'repository="example/project"\ntag-policy="prepare"\ncurrent-sources=["source/*.rs"]\ncurrent-harness=["harness/*.rs"]\n'
                        + baseline
                        + "[provenance.current]"
                        + current.replace("c" * 64, harness_digest, 1)
                    )
                    (root / "publication.toml").write_text(config, encoding="utf-8", newline="\n")
                    with patch("research_repo_tools.publication.run_git_bytes", return_value=subprocess.CompletedProcess([], 1, b"", b"")):
                        plan = load_publication(root, "publication.toml")
                        measured, added = root / directory / "measured.rs", root / directory / "added.rs"
                        if mutation == "add":
                            added.write_bytes(b"new source\n")
                        elif mutation == "remove":
                            measured.unlink()
                        elif mutation == "rename":
                            measured.rename(added)
                        else:
                            measured.write_bytes(b"edited source\n")
                        before = {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}
                        with self.assertRaises(ValueError):
                            publish_publication(plan)
                        self.assertEqual({path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}, before)
                        self.assertFalse((root / "figures").exists())
                        measured.write_bytes(b"measured bytes\r\n")
                        added.unlink(missing_ok=True)
                        (root / directory / "notes.txt").write_bytes(b"unselected input\n")
                        self.assertEqual(len(publish_publication(plan)), 2)

    def test_fixture_git_overrides_inherited_signing(self) -> None:
        # Reading effective configuration needs no repository or Git mutation.
        inherited = {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "commit.gpgsign",
            "GIT_CONFIG_VALUE_0": "true",
            "GIT_CONFIG_KEY_1": "tag.gpgsign",
            "GIT_CONFIG_VALUE_1": "true",
        }
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {**git_environment(), **inherited}, clear=True):
            root = Path(temporary)
            for key in ("commit.gpgsign", "tag.gpgsign"):
                original = subprocess.run(["git", "--no-pager", "config", "--get", key], cwd=root, check=True, capture_output=True, timeout=30)
                self.assertEqual(original.stdout.strip(), b"true")
                self.assertEqual(fixture_git(root, "config", "--get", key), b"false")

    def test_preview_preserves_utf8_and_newlines_on_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            configuration = make_fixture(root).replace('label = "Tiny"', 'label = "café 分析"')
            (root / "publication.toml").write_text(configuration, encoding="utf-8", newline="\n")
            expected = preview_publication(load_publication(root, "publication.toml")).encode("utf-8")
            self.assertIn("café 分析".encode(), expected)
            self.assertIn(b"\xef\xbb\xbf# Results\r\n", expected)
            command = ["--root", str(root), "performance", "publish", "publication.toml", "--preview"]
            for encoding in ("utf-8", "cp1252"):
                for newline in ("\n", "\r\n"):
                    with self.subTest(encoding=encoding, newline=newline):
                        with io.BytesIO() as buffer, io.TextIOWrapper(buffer, encoding=encoding, newline=newline) as stdout:
                            with patch("sys.stdout", stdout):
                                self.assertEqual(main(command), 0)
                            stdout.flush()
                            self.assertEqual(buffer.getvalue(), expected)
            with io.StringIO() as stdout, patch("sys.stdout", stdout):
                self.assertEqual(main(command), 0)
                self.assertEqual(stdout.getvalue(), expected.decode("utf-8"))
            self.assertEqual((root / "README.md").read_bytes(), DOCUMENT)
            self.assertFalse((root / "figures").exists())

    def test_reference_selector_accepts_lf_and_crlf(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            make_fixture(root)
            for newline in (b"\n", b"\r\n"):
                with self.subTest(newline=newline):
                    cargo = b'[package]\nversion="1.1.0"\n'.replace(b"\n", newline)
                    (root / "Cargo.toml").write_bytes(cargo)
                    self.assertTrue(load_publication(root, "publication.toml").changed_paths)
                    self.assertEqual((root / "Cargo.toml").read_bytes(), cargo)

    def test_exact_surrounding_bytes_and_deterministic_rendering(self) -> None:
        table = render_table(comparison(), LAYOUT)
        self.assertIn("| Step &#124; &lt;two&gt; | 100 ns [90, 110] (0.95 confidence) | 80 ns | 1.25 | 20 |", table)
        self.assertIn("| Tiny | 3 ns | 6 ns | 0.5 | -100 |", table)
        self.assertIn("2 selected of 2 comparable; 1 current-only; 1 baseline-only", table)
        updated = replace_section(DOCUMENT, MARKERS, table)
        prefix = DOCUMENT.split(MARKERS.begin.encode())[0] + MARKERS.begin.encode()
        suffix = MARKERS.end.encode() + DOCUMENT.split(MARKERS.end.encode())[1]
        self.assertTrue(updated.startswith(prefix + b"\n\n"))
        self.assertTrue(updated.endswith(b"\n\n" + suffix))
        self.assertEqual(replace_section(updated, MARKERS, table), updated)
        svg = render_svg(comparison(), LAYOUT)
        self.assertEqual(svg, render_svg(comparison(), LAYOUT))
        parsed = ET.fromstring(svg)
        labels = [node.text for node in parsed.iter("{http://www.w3.org/2000/svg}text")]
        self.assertIn("Step | <two>", labels)
        widths = [float(node.attrib["width"]) for node in parsed.iter("{http://www.w3.org/2000/svg}rect")]
        self.assertEqual(widths, [360, 144])

    def test_legacy_adapter_and_snapshot_guards(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "README.md").write_bytes(DOCUMENT)
            # A consumer can retain its CSV/provenance parser and custom renderer.
            payload = b"benchmark,time\r\nstep,80\r\n"
            (root / "legacy.csv").write_bytes(payload)
            plan = plan_publication(
                root,
                "README.md",
                MARKERS,
                "Consumer narrative\n" + render_table(comparison(), LAYOUT),
                inputs={"legacy.csv": payload},
                figures={"figures/timing.svg": render_svg(comparison(), LAYOUT)},
                references=(ReleaseRule("README.md", r"(?P<value>old/v[^/]+/report.md)", replacement=FixedValue("old/v0.9/report.md")),),
            )
            self.assertIn("Consumer narrative", preview_publication(plan))
            self.assertFalse((root / "figures").exists())
            self.assertEqual((root / "README.md").read_bytes(), DOCUMENT)
            (root / "legacy.csv").write_bytes(payload.replace(b"\r\n", b"\n"))
            with self.assertRaisesRegex(ValueError, "changed after planning"):
                publish_publication(plan)
            self.assertEqual((root / "README.md").read_bytes(), DOCUMENT)
            self.assertFalse((root / "figures").exists())
            (root / "legacy.csv").write_bytes(payload)
            self.assertEqual(len(publish_publication(plan)), 2)
            self.assertEqual((root / "legacy.csv").read_bytes(), payload)

    def test_configuration_cli_check_preview_publish_and_idempotence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            make_fixture(root)
            plan = load_publication(root, "publication.toml")
            self.assertEqual(plan.changed_paths, (root.resolve() / "README.md", root.resolve() / "figures/timing.svg"))
            command = [sys.executable, "-I", "-m", "research_repo_tools", "--root", str(root), "performance", "publish", "publication.toml"]

            def run(*options):
                return subprocess.run([*command, *options], cwd=root, capture_output=True, timeout=30)

            stale = run("--check")
            self.assertEqual(stale.returncode, 1, stale.stderr)
            self.assertIn(b"Stale publication", stale.stdout)
            preview = run("--preview")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(preview.stdout, preview_publication(plan).encode("utf-8"))
            self.assertEqual((root / "README.md").read_bytes(), DOCUMENT)
            self.assertFalse((root / "figures").exists())
            published = run()
            self.assertEqual(published.returncode, 0, published.stderr)
            for name, data in plan.outputs:
                self.assertEqual((root / name).read_bytes(), data)
            self.assertEqual(run("--check").returncode, 0)
            self.assertIn(b"already current", run().stdout)
            (root / "report.md").write_bytes(b"Baseline: v1.0.0\nCurrent: v9.0.0\n")
            before = (root / "README.md").read_bytes()
            failure = run()
            self.assertEqual(failure.returncode, 1)
            self.assertIn(b"publication reference", failure.stderr)
            self.assertNotIn(b"Traceback", failure.stderr)
            self.assertEqual((root / "README.md").read_bytes(), before)


@unittest.skipIf(
    os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1",
    "Git mutations disabled by RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS=1",
)
class TestGitPublicationConsumer(unittest.TestCase):
    def test_git_verifies_stored_bytes_without_filters_or_text_conversion(self) -> None:
        self.enterContext(patch.dict(os.environ, git_environment(), clear=True))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            def git(*args, input=None):
                return fixture_git(root, *args, input=input)

            # Mutating Git is confined to a disposable fixture, never a checkout.
            git("init", "--quiet")
            git("config", "user.name", "Publication fixture")
            git("config", "user.email", "fixture@example.test")
            git("config", "core.autocrlf", "false")
            payload = b"\xff\x00\r\nexact retained bytes\r\n"
            (root / "asset.bin").write_bytes(payload)
            (root / "README.md").write_bytes(DOCUMENT)
            git("add", "asset.bin", "README.md")
            git("commit", "--quiet", "-m", "fixture")
            git("tag", "v1.1.0")
            revision = git("rev-parse", "HEAD").decode("ascii")
            # A clean filter must not be applied while verifying stored objects.
            (root / ".gitattributes").write_bytes(b"asset.bin text eol=lf\n")
            self.assertEqual(verify_tagged_files(root, "v1.1.0", {"asset.bin": payload}, revision=revision), revision)
            with self.assertRaisesRegex(ValueError, "exact publication artifact"):
                verify_tagged_files(root, "v1.1.0", {"asset.bin": payload.replace(b"\r\n", b"\n")})
            with self.assertRaisesRegex(ValueError, "source revision"):
                verify_tagged_files(root, "v1.1.0", {}, revision="a" * 40)
            with self.assertRaisesRegex(ValueError, "existing local tag"):
                verify_tagged_files(root, "v9.9.9", {"asset.bin": payload})
            with self.assertRaisesRegex(ValueError, "invalid publication tag"):
                verify_tagged_files(root, "v1.1.0~1", {"asset.bin": payload})
            # Model a stored symlink without requiring native symlink privileges.
            link_blob = git("hash-object", "-w", "--stdin", input=b"asset.bin").decode("ascii")
            git("update-index", "--add", "--cacheinfo", f"120000,{link_blob},link.bin")
            git("commit", "--quiet", "-m", "link fixture")
            git("tag", "v1.2.0")
            with self.assertRaisesRegex(ValueError, "regular publication artifact"):
                verify_tagged_files(root, "v1.2.0", {"link.bin": b"asset.bin"})
            (root / "asset.bin").write_bytes(b"substitute content\n")
            git("add", "asset.bin")
            git("commit", "--quiet", "-m", "substitute object fixture")
            substitute = git("rev-parse", "HEAD").decode("ascii")
            git("replace", revision, substitute)
            self.assertEqual(verify_tagged_files(root, "v1.1.0", {"asset.bin": payload}, revision=revision), revision)
            with self.assertRaisesRegex(ValueError, "exact publication artifact"):
                verify_tagged_files(root, "v1.1.0", {"asset.bin": b"substitute content\n"})
            (root / "asset.bin").write_bytes(payload)
            plan = plan_publication(
                root, "README.md", MARKERS, "verified", inputs={"asset.bin": payload}, git_checks=(GitCheck("v1.1.0", ("asset.bin",), revision),)
            )
            git("tag", "--delete", "v1.1.0")
            with self.assertRaisesRegex(ValueError, "existing local tag"):
                publish_publication(plan)
            self.assertEqual((root / "README.md").read_bytes(), DOCUMENT)

    def test_tagged_links_require_the_generated_artifacts_at_the_tag(self) -> None:
        self.enterContext(patch.dict(os.environ, git_environment(), clear=True))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            configuration = make_fixture(root)
            local = load_publication(root, "publication.toml")
            publish_publication(local)

            def git(*args):
                return fixture_git(root, *args)

            git("init", "--quiet")
            git("config", "user.name", "Publication fixture")
            git("config", "user.email", "fixture@example.test")
            git("config", "core.autocrlf", "false")
            git("add", "Cargo.toml", "report.md", "evidence.json", "manifest.json", "figures/timing.svg")
            git("commit", "--quiet", "-m", "retained artifacts")
            tagged_config = 'repository = "example/project"\n' + configuration
            (root / "publication.toml").write_text(tagged_config, encoding="utf-8", newline="\n")
            with self.assertRaisesRegex(ValueError, "existing local tag"):
                load_publication(root, "publication.toml")
            git("tag", "v1.1.0")
            tagged = load_publication(root, "publication.toml")
            contents = dict(tagged.outputs)["README.md"]
            self.assertIn(b"https://github.com/example/project/blob/v1.1.0/report.md", contents)
            self.assertIn(b"https://raw.githubusercontent.com/example/project/v1.1.0/figures/timing.svg", contents)
            publish_publication(tagged)
            self.assertFalse(load_publication(root, "publication.toml").changed_paths)
            original = (root / "README.md").read_bytes()
            # A rendering change is a different artifact even with identical timings.
            (root / "publication.toml").write_text(tagged_config.replace('label = "Tiny"', 'label = "New label"'), encoding="utf-8", newline="\n")
            with self.assertRaisesRegex(ValueError, "exact publication artifact figures/timing.svg"):
                load_publication(root, "publication.toml")
            self.assertEqual((root / "README.md").read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
