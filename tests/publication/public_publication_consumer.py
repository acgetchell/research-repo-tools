"""Publication contracts exercised against the checkout, installed wheel, and sdist."""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest

from research_repo_tools import files as publication_files
from research_repo_tools import git_inspect
from research_repo_tools.cli import main
from research_repo_tools.evidence import Evidence, fingerprint_files, load_evidence, publish_evidence
from research_repo_tools.postprocess_changelog import MarkdownFormatError
from research_repo_tools.process import run_git_bytes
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
from tests.doubles import Recorder, attribute, returns, substitute, temporary_mapping
from tests.fixture_environment import git_environment, git_mutations_disabled
from tests.fixtures import fixture_git, fixture_git_text, snapshot
from tests.fixtures.publication import DOCUMENT, LAYOUT, MARKERS, comparison, make_fixture
from tests.fixtures.suite_acquisition import git_model


class TestPublicationConsumer:
    def test_recursive_inventory_includes_direct_and_nested_matches_only_under_the_selected_prefix(self, tmp_path, monkeypatch):
        root = tmp_path.resolve()
        (root / "README.md").write_bytes(DOCUMENT)
        (root / "other").mkdir()
        inputs = {"src/a.rs": b"direct", "src/sub/deep/b.rs": b"nested"}
        for name, payload in inputs.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        original = os.scandir

        def scan(path):
            if not isinstance(path, int) and Path(path) == root / "other":
                raise AssertionError("unrelated subtree was scanned")
            return original(path)

        check = GlobCheck(("src/**/[ab].rs",), tuple(inputs))
        with monkeypatch.context() as guard:
            guard.setattr(os, "scandir", scan)
            plan = plan_publication(root, "README.md", MARKERS, "Timings", inputs=inputs, glob_checks=(check,))
            assert publish_publication(plan) == (root / "README.md",)

    def test_glob_prefix_skips_file_links_but_rejects_directory_links(self, tmp_path):
        root = tmp_path.resolve()
        (root / "README.md").write_bytes(DOCUMENT)
        module = root / "src/module"
        module.mkdir(parents=True)
        (module / "a.rs").write_bytes(b"source")
        note = root / "src/note"
        note.write_bytes(b"note")
        inputs = {"src/module/a.rs": b"source"}
        check = GlobCheck(("src/*/a.rs",), tuple(inputs))
        # Model the two target kinds even on hosts without symlink privileges.
        with attribute(Path, "is_symlink", lambda path: path == note):
            plan = plan_publication(root, "README.md", MARKERS, "Timings", inputs=inputs, glob_checks=(check,))
        linked = root / "src/extra"
        linked.mkdir()
        with attribute(Path, "is_symlink", lambda path: path == linked), pytest.raises(ValueError, match="symlink"):
            publish_publication(plan)
        assert (root / "README.md").read_bytes() == DOCUMENT

    def test_publication_globs_use_portable_case_sensitive_spelling(self, tmp_path):
        root = tmp_path.resolve()
        (root / "README.md").write_bytes(DOCUMENT)
        (root / "rates.csv").write_bytes(b"rates")
        (root / "historic.CSV").write_bytes(b"historic")
        inputs = {"rates.csv": b"rates"}
        check = GlobCheck(("*.csv",), ("rates.csv",))
        plan = plan_publication(root, "README.md", MARKERS, "Timings", inputs=inputs, glob_checks=(check,))
        assert publish_publication(plan) == (root / "README.md",)
        with pytest.raises(ValueError, match="source pattern has no matches"):
            plan_publication(root, "README.md", MARKERS, "Timings", inputs=inputs, glob_checks=(GlobCheck(("RATES.csv",), ("rates.csv",)),))

    def test_publication_checks_require_distinct_path_entries(self, subtests):
        with pytest.raises(ValueError, match="sequence"):
            GitCheck("v1.0.0", cast(Any, "ab"))
        for patterns, paths in ((iter(()), ("report",)), (("*.md",), iter(()))):
            with subtests.test(patterns=patterns, paths=paths), pytest.raises(ValueError, match="nonempty"):
                GlobCheck(cast(Any, patterns), cast(Any, paths))

    def test_publication_rejects_unstable_future_tags_and_symbolic_revisions(self):
        with pytest.raises(ValueError, match="canonical stable"):
            GitCheck("v1.0.0-rc.1+build.007", ("report",), allow_missing=True)
        with pytest.raises(ValueError, match="full lowercase commit ID"):
            GitCheck("v1.0.0", revision="HEAD")

    @pytest.mark.parametrize(("count", "name_length", "size"), [(100, 180, 1), (129, 10, 65536)], ids=["arguments", "payload"])
    def test_tag_verification_covers_every_batch(self, tmp_path, count, name_length, size):
        payload = b"x" * size
        files = {str(index).zfill(name_length): payload for index in range(count)}
        tag = "v1.0.0"
        with attribute(git_inspect, "_local_git", Recorder(git_model({tag: files}))) as git:
            assert verify_tagged_files(tmp_path, tag, files) == "a" * 40
            batches = [call.args[call.args.index("--") + 1 :] for call in git.calls if call.args[1] == "ls-tree"]
            assert len(batches) > 1
            assert [path for batch in batches for path in batch] == list(files)
            last = next(reversed(files))
            with pytest.raises(ValueError, match=f"exact publication artifact {last}"):
                verify_tagged_files(tmp_path, tag, {**files, last: b"y" * size})

    @pytest.mark.parametrize("damage", ["invalid-id", "wrong-kind", "truncated", "trailing"])
    def test_tag_verification_rejects_malformed_git_data(self, tmp_path, damage):
        files = {"report.bin": b"data\r\n\xff"}
        tag = "v1.0.0"
        read = git_model({tag: files})

        def corrupted(root, *args, input=None):
            data = read(root, *args, input=input)
            if args[0] == "ls-tree" and damage == "invalid-id":
                return data.replace(b" blob ", b" blob z", 1)
            if args[0] == "cat-file":
                if damage == "wrong-kind":
                    return data.replace(b" blob ", b" tree ", 1)
                if damage == "truncated":
                    return data[:-1]
                if damage == "trailing":
                    return data + b"extra"
            return data

        with attribute(git_inspect, "_local_git", corrupted), pytest.raises(ValueError, match="tag v1.0.0 does not contain the exact publication artifacts"):
            verify_tagged_files(tmp_path, tag, files)

    def test_rechecking_a_case_insensitive_inventory_detects_new_matches(self, tmp_path):
        root = tmp_path.resolve()
        (root / "README.md").write_bytes(DOCUMENT)
        (root / "rates.csv").write_bytes(b"rates")
        plan = plan_publication(
            root, "README.md", MARKERS, "Timings", inputs={"rates.csv": b"rates"}, glob_checks=(GlobCheck(("*.CSV",), ("rates.csv",), case_sensitive=False),)
        )
        (root / "new.CsV").write_bytes(b"new")
        with pytest.raises(ValueError, match="inventory changed"):
            publish_publication(plan)
        assert (root / "README.md").read_bytes() == DOCUMENT

    def test_preview_distinguishes_creating_an_empty_output_from_a_noop(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "source").write_bytes(b"source")
            outputs, inputs = {"empty.txt": b""}, {"source": b"source"}
            plan = plan_outputs(root, outputs, inputs=inputs)
            assert "empty.txt" in preview_publication(plan)
            assert not (root / "empty.txt").exists()
            assert publish_publication(plan) == (root / "empty.txt",)
            assert (root / "empty.txt").read_bytes() == b""
            assert preview_publication(plan_outputs(root, outputs, inputs=inputs)) == ""

    def test_one_shot_protections_survive_planning_and_revalidation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "input.txt").write_bytes(b"source")
            (root / "retained").write_bytes(b"original")
            inputs = {"input.txt": b"source"}
            with pytest.raises(ValueError, match="immutable output differs"):
                plan_outputs(root, {"retained": b"replacement"}, inputs=inputs, immutable=iter(["retained"]))
            document = b"<!-- begin -->\nold\n<!-- end -->\n"
            (root / "README.md").write_bytes(document)
            glob = GlobCheck(("*.txt",), ("input.txt",))
            plan = plan_publication(root, "README.md", MarkerPair("<!-- begin -->", "<!-- end -->"), "new", inputs=inputs, glob_checks=iter([glob]))
            (root / "added.txt").write_bytes(b"new input")
            with pytest.raises(ValueError, match="inventory changed"):
                publish_publication(plan)
            assert (root / "README.md").read_bytes() == document

    def test_preview_preserves_unicode_separators_and_unterminated_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "input").write_bytes(b"source")
            (root / "report").write_bytes("old\u2028value".encode())
            plan = plan_outputs(root, {"report": "new\u2028value".encode()}, inputs={"input": b"source"})
            preview = preview_publication(plan)
            assert "-old\u2028value\n\\ No newline at end of file\n+new\u2028value\n\\ No newline at end of file\n" in preview

    def test_staging_edits_reject_before_replacing_any_output(self, subtests) -> None:
        for changed in ("evidence.json", "README.md", "figures/timing.svg"):
            with subtests.test(changed=changed), tempfile.TemporaryDirectory(prefix="publication café ") as temporary:
                root = Path(temporary).resolve()
                make_fixture(root)
                plan = load_publication(root, "publication.toml")
                before = snapshot(root)
                stage = publication_files._stage_writes

                def stage_then_edit(writes):
                    staged = stage(writes)
                    (root / changed).write_bytes(b"intervening edit\r\n\x00\xff")
                    return staged

                with attribute(publication_files, "_stage_writes", stage_then_edit):
                    with pytest.raises(ValueError, match="changed after planning"):
                        publish_publication(plan)
                before[changed] = b"intervening edit\r\n\x00\xff"
                assert snapshot(root) == before
                assert (root / "figures").exists() == (changed == "figures/timing.svg")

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
                assert command == "rumdl"
                assert not (root / "new").exists()
                assert (root / "README.md").read_bytes() == original
                calls.append(args)
                if "--fix" in args:
                    assert "--extend-disable" in args
                    return subprocess.CompletedProcess(args, 0, kwargs["input"].replace("\r\n", "\n"), "")
                assert "--extend-disable" not in args
                assert "--stdin-batch-closed-world" not in args
                inventory = Path(args[args.index("--stdin-batch-targets") + 1])
                inventories.append(inventory)
                assert inventory.read_bytes() == (str(root / "new/data.csv") + "\0" + str(root / "new/image.png") + "\0").encode("utf-8")
                records = kwargs["input"].split("\0")
                assert records[-1] == ""
                documents = dict(zip(records[:-1:2], records[1::2], strict=True))
                assert documents[str(root / "new/Guide.MD")] == "# New heading\n"
                assert "[Guide](new/Guide.MD#new-heading)" in documents[str(root / "README.md")]
                return subprocess.CompletedProcess(args, 0, "", "")

            with substitute("research_repo_tools.postprocess_changelog.run_safe_command", formatter):
                plan = plan_publication(
                    root,
                    "README.md",
                    MARKERS,
                    "[Guide](new/Guide.MD#new-heading)",
                    inputs={"format.toml": b"[global]\n"},
                    figures=figures,
                    formatter="format.toml",
                )
            assert len(calls) == 2
            assert all(not path.exists() for path in inventories)
            assert not (root / "new").exists()
            publish_publication(plan)
            for name, expected in figures.items():
                assert (root / name).read_bytes() == expected

    @pytest.mark.skipif(shutil.which("rumdl") is None, reason="native rumdl is not installed")
    def test_formatter_checks_proposed_markdown_fragments_and_real_workspace_links(self, subtests) -> None:
        for link, accepted in (("new/Guide.MD#new-heading", True), ("new/Guide.MD#old-heading", False), ("missing.csv", False)):
            with subtests.test(link=link), tempfile.TemporaryDirectory(prefix="publication café ") as temporary:
                root = Path(temporary).resolve()
                (root / "README.md").write_bytes(b"# Results\n" + MARKERS.begin.encode() + b"\nold\n" + MARKERS.end.encode() + b"\n")
                (root / "new").mkdir()
                (root / "new/Guide.MD").write_bytes(b"# Old heading\n")
                (root / "existing.md").write_bytes(b"# Existing\n")
                policy = b'[global]\nenable = ["MD051", "MD057"]\n'
                (root / "format.toml").write_bytes(policy)
                before = snapshot(root)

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
                    assert dict(plan.outputs)["new/Guide.MD"] == b"# New heading\n"
                else:
                    with pytest.raises(MarkdownFormatError, match="MD051|MD057"):
                        prepare()
                assert snapshot(root) == before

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
            assert f"[rrt-performance-link-1]:\n  <{destination}>".encode() in content
            assert b"[Complete original measurement parameters and diagnostics][rrt-performance-link-1]" in content
            assert b"[Evidence](evidence.json)" in content
            assert name in dict(plan.originals)
            publish_publication(plan)
            assert publish_publication(load_publication(root, "publication.toml")) == ()

    def test_glob_checks_require_complete_snapshotted_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "README.md").write_bytes(DOCUMENT)
            (root / "first.rs").write_bytes(b"first\r\n")
            (root / "second.rs").write_bytes(b"second\n")
            incomplete = {"first.rs": b"first\r\n"}
            check = GlobCheck(("*.rs",), ("second.rs", "first.rs"))
            with pytest.raises(ValueError, match="validated inputs"):
                plan_publication(root, "README.md", MARKERS, "Timings", inputs=incomplete, glob_checks=(check,))
            with pytest.raises(ValueError, match="inventory changed"):
                plan_publication(root, "README.md", MARKERS, "Timings", inputs=incomplete, glob_checks=(GlobCheck(("*.rs",), ("first.rs",)),))
            assert (root / "README.md").read_bytes() == DOCUMENT
            complete = {**incomplete, "second.rs": b"second\n"}
            plan = plan_publication(root, "README.md", MARKERS, "Timings", inputs=complete, glob_checks=(check,))
            assert publish_publication(plan) == (root / "README.md",)

    @pytest.mark.parametrize("record_windows_rule", [False, True])
    def test_preparation_rechecks_source_and_harness_inventories_before_writing(self, subtests, record_windows_rule) -> None:
        for directory in ("source", "harness"):
            for mutation in ("add", "remove", "rename", "edit"):
                with subtests.test(directory=directory, mutation=mutation), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary).resolve()
                    config = make_fixture(root)
                    for name in ("source", "harness"):
                        (root / name).mkdir()
                        (root / name / "measured.rs").write_bytes(b"measured bytes\r\n")
                    retained = load_evidence(root / "evidence.json", root / "manifest.json")
                    sources = dict(retained.sources)
                    harness_digest = fingerprint_files(root, (Path("harness/measured.rs"),))
                    context = {"release": "v1.1.0", "mode": "working-tree", "fingerprint-schema": "research-repo-tools/files/v1"}
                    if record_windows_rule:
                        context["phase-source-case-sensitive"] = "false"
                    sources["current"] = replace(
                        sources["current"],
                        source_sha256=fingerprint_files(root, (Path("source/measured.rs"),)),
                        harness_sha256=harness_digest,
                        context=tuple(context.items()),
                    )
                    publish_evidence(
                        Evidence(retained.payload, retained.payload_schema, tuple(sources.items())), root / "evidence.json", root / "manifest.json"
                    )
                    baseline, current = config.split("[provenance.current]", 1)
                    extension = "RS" if record_windows_rule or os.name == "nt" else "rs"
                    config = (
                        f'repository="example/project"\ntag-policy="prepare"\ncurrent-sources=["source/*.{extension}"]\ncurrent-harness=["harness/*.{extension}"]\n'
                        + baseline
                        + "[provenance.current]"
                        + current.replace("c" * 64, harness_digest, 1)
                    )
                    (root / "publication.toml").write_text(config, encoding="utf-8", newline="\n")
                    with substitute("research_repo_tools.publication._local_tag_exists", returns(False)):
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
                        before = snapshot(root)
                        with pytest.raises(ValueError):
                            publish_publication(plan)
                        assert snapshot(root) == before
                        assert not (root / "figures").exists()
                        measured.write_bytes(b"measured bytes\r\n")
                        added.unlink(missing_ok=True)
                        (root / directory / "notes.txt").write_bytes(b"unselected input\n")
                        assert len(publish_publication(plan)) == 2

    def test_fixture_git_overrides_inherited_signing(self) -> None:
        # Reading effective configuration needs no repository or Git mutation.
        inherited = {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "commit.gpgsign",
            "GIT_CONFIG_VALUE_0": "true",
            "GIT_CONFIG_KEY_1": "tag.gpgsign",
            "GIT_CONFIG_VALUE_1": "true",
        }
        with tempfile.TemporaryDirectory() as temporary, temporary_mapping(os.environ, {**git_environment(), **inherited}, clear=True):
            root = Path(temporary)
            for key in ("commit.gpgsign", "tag.gpgsign"):
                original = run_git_bytes(["--no-pager", "config", "--get", key], cwd=root)
                assert original.stdout.strip() == b"true"
                assert fixture_git(root, "config", "--get", key).strip() == b"false"

    def test_preview_preserves_utf8_and_newlines_on_stdout(self, subtests) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            configuration = make_fixture(root).replace('label = "Tiny"', 'label = "café 分析"')
            (root / "publication.toml").write_text(configuration, encoding="utf-8", newline="\n")
            expected = preview_publication(load_publication(root, "publication.toml")).encode("utf-8")
            assert "café 分析".encode() in expected
            assert b"\xef\xbb\xbf# Results\r\n" in expected
            command = ["--root", str(root), "performance", "publish", "publication.toml", "--preview"]
            for encoding in ("utf-8", "cp1252"):
                for newline in ("\n", "\r\n"):
                    with subtests.test(encoding=encoding, newline=newline):
                        with io.BytesIO() as buffer, io.TextIOWrapper(buffer, encoding=encoding, newline=newline) as stdout:
                            with substitute("sys.stdout", stdout):
                                assert main(command) == 0
                            stdout.flush()
                            assert buffer.getvalue() == expected
            with io.StringIO() as stdout, substitute("sys.stdout", stdout):
                assert main(command) == 0
                assert stdout.getvalue() == expected.decode("utf-8")
            assert (root / "README.md").read_bytes() == DOCUMENT
            assert not (root / "figures").exists()

    def test_comparison_publication_rejects_peer_archives(self, tmp_path) -> None:
        make_fixture(tmp_path)
        before = snapshot(tmp_path)
        with pytest.raises(ValueError, match="crate archives require publication schema 2"):
            load_publication(tmp_path, "publication.toml", crate_archives={"peer": "peer.crate"})
        assert snapshot(tmp_path) == before

    def test_reference_selector_accepts_lf_and_crlf(self, subtests) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            make_fixture(root)
            for newline in (b"\n", b"\r\n"):
                with subtests.test(newline=newline):
                    cargo = b'[package]\nversion="1.1.0"\n'.replace(b"\n", newline)
                    (root / "Cargo.toml").write_bytes(cargo)
                    assert load_publication(root, "publication.toml").changed_paths
                    assert (root / "Cargo.toml").read_bytes() == cargo

    def test_exact_surrounding_bytes_and_deterministic_rendering(self) -> None:
        table = render_table(comparison(), LAYOUT)
        assert "| Step &#124; &lt;two&gt; | 100 ns [90, 110] (0.95 confidence) | 80 ns | 1.25 | 20 |" in table
        assert "| Tiny | 3 ns | 6 ns | 0.5 | -100 |" in table
        assert "2 selected of 2 comparable; 1 current-only; 1 baseline-only" in table
        updated = replace_section(DOCUMENT, MARKERS, table)
        prefix = DOCUMENT.split(MARKERS.begin.encode())[0] + MARKERS.begin.encode()
        suffix = MARKERS.end.encode() + DOCUMENT.split(MARKERS.end.encode())[1]
        assert updated.startswith(prefix + b"\n\n")
        assert updated.endswith(b"\n\n" + suffix)
        assert replace_section(updated, MARKERS, table) == updated
        svg = render_svg(comparison(), LAYOUT)
        assert svg == render_svg(comparison(), LAYOUT)
        parsed = ET.fromstring(svg)
        labels = [node.text for node in parsed.iter("{http://www.w3.org/2000/svg}text")]
        assert "Step | <two>" in labels
        widths = [float(node.attrib["width"]) for node in parsed.iter("{http://www.w3.org/2000/svg}rect")]
        assert widths == [360, 144]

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
            assert "Consumer narrative" in preview_publication(plan)
            assert not (root / "figures").exists()
            assert (root / "README.md").read_bytes() == DOCUMENT
            (root / "legacy.csv").write_bytes(payload.replace(b"\r\n", b"\n"))
            with pytest.raises(ValueError, match="changed after planning"):
                publish_publication(plan)
            assert (root / "README.md").read_bytes() == DOCUMENT
            assert not (root / "figures").exists()
            (root / "legacy.csv").write_bytes(payload)
            assert len(publish_publication(plan)) == 2
            assert (root / "legacy.csv").read_bytes() == payload

    def test_configuration_cli_check_preview_publish_and_idempotence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            make_fixture(root)
            plan = load_publication(root, "publication.toml")
            assert plan.changed_paths == (root.resolve() / "README.md", root.resolve() / "figures/timing.svg")
            command = [sys.executable, "-I", "-m", "research_repo_tools", "--root", str(root), "performance", "publish", "publication.toml"]

            def run(*options):
                return subprocess.run([*command, *options], cwd=root, capture_output=True, timeout=30)

            stale = run("--check")
            assert stale.returncode == 1, stale.stderr
            assert b"Stale publication" in stale.stdout
            preview = run("--preview")
            assert preview.returncode == 0, preview.stderr
            assert preview.stdout == preview_publication(plan).encode("utf-8")
            assert (root / "README.md").read_bytes() == DOCUMENT
            assert not (root / "figures").exists()
            published = run()
            assert published.returncode == 0, published.stderr
            for name, data in plan.outputs:
                assert (root / name).read_bytes() == data
            assert run("--check").returncode == 0
            assert b"already current" in run().stdout
            (root / "report.md").write_bytes(b"Baseline: v1.0.0\nCurrent: v9.0.0\n")
            before = (root / "README.md").read_bytes()
            failure = run()
            assert failure.returncode == 1
            assert b"publication reference" in failure.stderr
            assert b"Traceback" not in failure.stderr
            assert (root / "README.md").read_bytes() == before


@pytest.mark.skipif(git_mutations_disabled(), reason="Git mutations disabled by RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS=1")
@pytest.mark.usefixtures("git_mutations_allowed")
class TestGitPublicationConsumer:
    def test_git_verifies_stored_bytes_without_filters_or_text_conversion(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            git = partial(fixture_git, root)

            # Mutating Git is confined to a disposable fixture, never a checkout.
            git("init", "--quiet")
            payload = b"\xff\x00\r\nexact retained bytes\r\n"
            (root / "README.md").write_bytes(DOCUMENT)
            (root / "reports").mkdir()
            files = {"reports/[a].bin": payload, "asset.bin": payload, "reports/a.bin": b"other"}
            for name, data in files.items():
                (root / name).write_bytes(data)
            git("add", "asset.bin", "README.md", "reports")
            git("commit", "--quiet", "-m", "fixture")
            git("tag", "v1.1.0")
            revision = fixture_git_text(root, "rev-parse", "HEAD")
            with attribute(git_inspect, "run_git_bytes", Recorder(git_inspect.run_git_bytes)) as calls:
                assert verify_tagged_files(root, "v1.1.0", files) == revision
            batches = [call.kwargs["input"].splitlines() for call in calls.calls if "cat-file" in call.args[0]]
            assert len(batches) == 1 and len(set(batches[0])) == len(batches[0]) == 2
            assert verify_tagged_files(root, "v1.1.0", {}, revision=revision) == revision
            with pytest.raises(ValueError, match="repository root"):
                verify_tagged_files(root / "reports", "v1.1.0", {}, revision=revision)
            with pytest.raises(ValueError, match="exact publication artifact"):
                verify_tagged_files(root, "v1.1.0", {**files, "asset.bin": b"x" * len(payload)})
            with pytest.raises(ValueError, match="regular publication artifact"):
                verify_tagged_files(root, "v1.1.0", {**files, "missing": b""})
            # A clean filter must not be applied while verifying stored objects.
            (root / ".gitattributes").write_bytes(b"asset.bin text eol=lf\n")
            assert verify_tagged_files(root, "v1.1.0", {"asset.bin": payload}, revision=revision) == revision
            with pytest.raises(ValueError, match="exact publication artifact"):
                verify_tagged_files(root, "v1.1.0", {"asset.bin": payload.replace(b"\r\n", b"\n")})
            with pytest.raises(ValueError, match="source revision"):
                verify_tagged_files(root, "v1.1.0", {}, revision="a" * 40)
            with pytest.raises(ValueError, match="existing local tag"):
                verify_tagged_files(root, "v9.9.9", {"asset.bin": payload})
            with pytest.raises(ValueError, match="invalid publication tag"):
                verify_tagged_files(root, "v1.1.0~1", {"asset.bin": payload})
            # Model a stored symlink without requiring native symlink privileges.
            link_blob = git("hash-object", "-w", "--stdin", input=b"asset.bin").decode("ascii").strip()
            git("update-index", "--add", "--cacheinfo", f"120000,{link_blob},link.bin")
            git("commit", "--quiet", "-m", "link fixture")
            git("tag", "v1.2.0")
            with pytest.raises(ValueError, match="regular publication artifact"):
                verify_tagged_files(root, "v1.2.0", {"link.bin": b"asset.bin"})
            (root / "asset.bin").write_bytes(b"substitute content\n")
            git("add", "asset.bin")
            git("commit", "--quiet", "-m", "substitute object fixture")
            substitute_id = fixture_git_text(root, "rev-parse", "HEAD")
            git("replace", revision, substitute_id)
            assert verify_tagged_files(root, "v1.1.0", {"asset.bin": payload}, revision=revision) == revision
            with pytest.raises(ValueError, match="exact publication artifact"):
                verify_tagged_files(root, "v1.1.0", {"asset.bin": b"substitute content\n"})
            (root / "asset.bin").write_bytes(payload)
            plan = plan_publication(
                root, "README.md", MARKERS, "verified", inputs={"asset.bin": payload}, git_checks=(GitCheck("v1.1.0", ("asset.bin",), revision),)
            )
            git("tag", "--delete", "v1.1.0")
            with pytest.raises(ValueError, match="existing local tag"):
                publish_publication(plan)
            assert (root / "README.md").read_bytes() == DOCUMENT

    def test_tagged_links_require_the_generated_artifacts_at_the_tag(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            configuration = make_fixture(root)
            local = load_publication(root, "publication.toml")
            publish_publication(local)

            git = partial(fixture_git, root)

            git("init", "--quiet")
            git("add", "Cargo.toml", "report.md", "evidence.json", "manifest.json", "figures/timing.svg")
            git("commit", "--quiet", "-m", "retained artifacts")
            tagged_config = 'repository = "example/project"\n' + configuration
            (root / "publication.toml").write_text(tagged_config, encoding="utf-8", newline="\n")
            with pytest.raises(ValueError, match="existing local tag"):
                load_publication(root, "publication.toml")
            git("tag", "v1.1.0")
            tagged = load_publication(root, "publication.toml")
            contents = dict(tagged.outputs)["README.md"]
            assert b"https://github.com/example/project/blob/v1.1.0/report.md" in contents
            assert b"https://raw.githubusercontent.com/example/project/v1.1.0/figures/timing.svg" in contents
            publish_publication(tagged)
            assert not load_publication(root, "publication.toml").changed_paths
            original = (root / "README.md").read_bytes()
            # A rendering change is a different artifact even with identical timings.
            (root / "publication.toml").write_text(tagged_config.replace('label = "Tiny"', 'label = "New label"'), encoding="utf-8", newline="\n")
            with pytest.raises(ValueError, match="exact publication artifact figures/timing.svg"):
                load_publication(root, "publication.toml")
            assert (root / "README.md").read_bytes() == original
