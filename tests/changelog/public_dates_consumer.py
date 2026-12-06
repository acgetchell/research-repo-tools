"""Installed citation date parsing and transactional generation contracts."""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research_repo_tools import changelog, cli, config
from research_repo_tools.process import run_git_bytes
from tests.fixture_environment import git_environment


def reviewed_changelog(root: Path) -> config.Config:
    (root / "cliff.toml").write_bytes(b"[changelog]\n")
    return config.parse({"changelog": {"cliff-config": "cliff.toml", "published-history": "a" * 40}}, root=root)


class TestCitationDates(unittest.TestCase):
    def test_tag_checks_configured_and_root_citation_dates(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = config.parse({"changelog": {"citation": "prepared.cff"}, "release": {"date-policy": "declared"}}, root=root)
            (root / "pyproject.toml").write_bytes(b'[project]\nname="fixture"\nversion="1.2.3"\n')
            (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2024-02-29\n\n- Prepared release.\n")
            citations = (root / "prepared.cff", root / "CITATION.cff")
            for citation in citations:
                citation.write_bytes(b"version: 1.2.3\ndate-released: 2024-02-29\n")
            with patch("research_repo_tools.changelog.run_git_command", return_value=subprocess.CompletedProcess([], 1, "")):
                self.assertIn("Prepared release.", changelog.tag(settings, "v1.2.3", dry_run=True))
            for citation in citations:
                with self.subTest(citation=citation):
                    citation.write_bytes(b"version: 1.2.3\ndate-released: 2024-03-01\n")
                    with (
                        patch("research_repo_tools.changelog.run_git_command", side_effect=AssertionError("invalid citation reached Git")),
                        self.assertRaisesRegex(ValueError, "date and changelog release date differ"),
                    ):
                        changelog.tag(settings, "v1.2.3", dry_run=True)
                    citation.write_bytes(b"version: 1.2.3\ndate-released: 2024-02-29\n")

    def test_quoted_unquoted_leap_dates_and_configured_authority(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = config.parse({"changelog": {"date-source": "citation", "citation": "prepared.cff"}, "release": {"date-policy": "declared"}}, root=root)
            (root / "pyproject.toml").write_bytes(b'[project]\nname="fixture"\nversion="1.2.3"\n')
            (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2024-02-29\n\n- Prepared release.\n")
            for key_quote in ("", "'", '"'):
                for quote in ("", "'", '"'):
                    with self.subTest(key_quote=key_quote, quote=quote):
                        (root / "prepared.cff").write_bytes(f"version: '1.2.3'\r\n{key_quote}date-released{key_quote}: {quote}2024-02-29{quote}\r\n".encode())
                        before = (root / "prepared.cff").read_bytes()
                        self.assertEqual(changelog.resolve_date(settings, tag="v1.2.3"), "2024-02-29")
                        with patch("research_repo_tools.changelog.run_git_command", return_value=subprocess.CompletedProcess([], 1, "")):
                            self.assertIn("Prepared release.", changelog.tag(settings, "v1.2.3", dry_run=True))
                        self.assertEqual((root / "prepared.cff").read_bytes(), before)

    def test_tag_checks_resolved_citation_path_only_once(self):
        from research_repo_tools.release_metadata import _citation_date_reference

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            settings = config.parse({"changelog": {"citation": "alias.cff"}, "release": {"date-policy": "declared"}}, root=root)
            (root / "pyproject.toml").write_bytes(b'[project]\nname="fixture"\nversion="1.2.3"\n')
            (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2024-02-29\n\n- Prepared release.\n")
            (root / "CITATION.cff").write_bytes(b"version: 1.2.3\ndate-released: 2024-02-29\n")
            resolve = Path.resolve
            # Model a resolved alias without requiring native symlink privileges.
            with (
                patch.object(Path, "resolve", lambda path: root / "CITATION.cff" if path == root / "alias.cff" else resolve(path)),
                patch("research_repo_tools.release_metadata._citation_date_reference", wraps=_citation_date_reference) as read,
                patch("research_repo_tools.changelog.run_git_command", return_value=subprocess.CompletedProcess([], 1, "")),
            ):
                self.assertIn("Prepared release.", changelog.tag(settings, "v1.2.3", dry_run=True))
            self.assertEqual(read.call_count, 1)

    def test_generation_and_tagging_reject_ambiguous_date_keys(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = config.parse({"changelog": {"date-source": "citation"}, "release": {"date-policy": "declared"}}, root=root)
            (root / "pyproject.toml").write_bytes(b'[project]\nname="fixture"\nversion="1.2.3"\n')
            (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.3] - 2024-02-29\n\n- Prepared release.\n")
            for fields in (
                b'date-released: 2024-02-29\n"date-released": 2024-02-29\n',
                b"\"date-released\": 2024-02-29\n'date-released': 2024-03-01\n",
                b"date-released: 2024-02-29\n<<: {date-released: 2024-03-01}\n",
            ):
                with self.subTest(fields=fields):
                    (root / "CITATION.cff").write_bytes(b"version: 1.2.3\n" + fields)
                    with self.assertRaises(ValueError):
                        changelog.resolve_date(settings, tag="v1.2.3")
                    with (
                        patch("research_repo_tools.changelog.run_git_command", side_effect=AssertionError("ambiguous date reached Git")),
                        self.assertRaises(ValueError),
                    ):
                        changelog.tag(settings, "v1.2.3", dry_run=True)

    def test_every_invalid_citation_fails_before_generator_and_preserves_files(self):
        invalid = (
            None,
            b"",
            b"[]",
            b"version: [",
            b"version: 1.2.3\n",
            b"date-released: 2024-02-29\n",
            b"version: 1.2.3\nversion: 1.2.3\ndate-released: 2024-02-29\n",
            b"version: 1.2.3\ndate-released: 2024-02-29\ndate-released: 2024-02-29\n",
            b"version: 1.2.3\nnested:\n  date-released: 2024-02-29\n",
            *(
                f"version: {version}\ndate-released: {date}\n".encode()
                for version, date in (
                    ("1.2.4", "2024-02-29"),
                    ("[]", "2024-02-29"),
                    ("''", "2024-02-29"),
                    ("1.2.3", "''"),
                    ("1.2.3", "[]"),
                    ("1.2.3", "{date: 2024-02-29}"),
                    ("1.2.3", "2023-02-29"),
                    ("1.2.3", "2024-2-29"),
                    ("1.2.3", "2024-02-29T00:00:00Z"),
                    ("1.2.3", "null"),
                    ("1.2.3", "|\n  2024-02-29"),
                )
            ),
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [1.2.2] - 2020-01-01\n\n- Existing.\n")
            archives = root / "docs/archives/changelog"
            archives.mkdir(parents=True)
            (archives / "0.9.md").write_bytes(b"# Archive\n\n## [0.9.0] - 2019-01-01\n\n- Retained.\n")
            settings = config.parse({"changelog": {"date-source": "citation", "owner": "example", "repository": "test"}}, root=root)
            for value in invalid:
                with self.subTest(value=value):
                    citation = root / "CITATION.cff"
                    if value is None:
                        citation.unlink(missing_ok=True)
                    else:
                        citation.write_bytes(value)
                    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
                    with patch("research_repo_tools.changelog.run_safe_command", side_effect=AssertionError("invalid input reached generator")):
                        for dry_run in (False, True):
                            with self.assertRaises(ValueError):
                                changelog.generate(settings, tag="v1.2.3", dry_run=dry_run)
                    self.assertEqual({path: path.read_bytes() for path in root.rglob("*") if path.is_file()}, before)

    def test_explicit_and_untagged_calls_never_read_citation(self):
        with tempfile.TemporaryDirectory() as temporary:
            settings = config.parse({"changelog": {"date-source": "citation"}}, root=Path(temporary))
            with patch.object(Path, "read_bytes", side_effect=AssertionError("citation lookup")):
                self.assertEqual(changelog.resolve_date(settings, tag="v1.2.3", released="2024-02-29"), "2024-02-29")
                self.assertIsNone(changelog.resolve_date(settings))
            for value in ("", "2023-02-29", "2024-2-29"):
                with self.assertRaises(ValueError):
                    changelog.resolve_date(settings, tag="v1.2.3", released=value)

    def test_generate_preserves_reviewed_history_for_preview_and_release(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            archive = root / "docs/archives/changelog/1.0.md"
            archive.parent.mkdir(parents=True)
            original = b"## [1.1.0] - 2026-01-08\r\n\r\n- Reviewed text.\r\n\r\n  A second paragraph.\r\n"
            path.write_bytes(b"# Changelog\r\n\r\n" + original)
            archive.write_bytes(b"# Archived notes\n\n## [1.0.0] - 2025-12-30\n\n- Old layout.\n\n[1.0.0]: https://example.org/release\n")
            baseline = {path: path.read_bytes(), archive: archive.read_bytes()}
            settings = reviewed_changelog(root)
            generated = (
                "## [1.1.0] - 2026-01-08\n\n- More squash commit detail.\n\n## [1.0.0] - 2025-12-30\n\n- New layout.\n\n[1.0.0]: https://example.org/release\n"
            )
            with patch("research_repo_tools.changelog_history._reviewed", return_value=baseline):
                for heading, tag, released in (("Unreleased", None, None), ("1.1.1", "v1.1.1", "2026-01-10")):
                    incoming = f"# Changelog\n\n## [{heading}]" + (" - 2026-01-10" if tag is not None else "") + "\n\n- New work.\n\n" + generated
                    with patch.object(changelog, "_run_cliff", return_value=incoming):
                        preview = changelog.generate(settings, dry_run=True, tag=tag, released=released).encode()
                        self.assertIn(original, preview)
                        self.assertIn(b"- New work.", preview)
                        self.assertEqual({f: f.read_bytes() for f in baseline}, baseline)
                        if tag is not None:
                            self.assertEqual(changelog.generate(settings, tag=tag, released=released).encode(), preview)
                            self.assertEqual(path.read_bytes(), preview)
                            self.assertEqual(archive.read_bytes(), baseline[archive])
                            for old, new, conflict in (
                                (b"Old layout", b"Edited layout", "release"),
                                (b"2025-12-30", b"2025-12-29", "release"),
                                (b".org/release", b".org/edited", "release"),
                                (b"# Archived notes", b"# Maintainer's introduction", "archive"),
                            ):
                                with self.subTest(old=old):
                                    edited = baseline[archive].replace(old, new)
                                    archive.write_bytes(edited)
                                    with self.assertRaisesRegex(ValueError, f"conflicting retained {conflict}"):
                                        changelog.generate(settings, tag=tag, released=released)
                                    self.assertEqual(archive.read_bytes(), edited)
                                    self.assertEqual(path.read_bytes(), preview)

    def test_minor_rotation_preserves_reviewed_prose_and_rebases_its_links_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            archive = root / "docs/archives/changelog/1.0.md"
            published = (
                b"# Changelog\r\n\r\n## [1.0.0] - 2025-12-01\r\n\r\n- Previously [published](README.md) with [detail].\r\n\r\n[detail]: docs/design.md\r\n"
            )
            path.write_bytes(published)
            settings = reviewed_changelog(root)
            rendered = "# Changelog\n\n## [1.1.0] - 2025-12-10\n\n- New work.\n\n## [1.0.0] - 2025-12-01\n\n- Rewritten [detail].\n\n[detail]: docs/design.md\n"
            with (
                patch("research_repo_tools.changelog_history._reviewed", return_value={path: published}),
                patch.object(changelog, "_run_cliff", return_value=rendered),
            ):
                preview = changelog.generate(settings, dry_run=True)
                self.assertIn("(docs/archives/changelog/1.0.md)", preview)
                self.assertEqual(path.read_bytes(), published)
                self.assertFalse(archive.exists())
                self.assertEqual(changelog.generate(settings), preview)
                moved = archive.read_bytes()
                self.assertIn(b"## [1.0.0] - 2025-12-01\r\n\r\n- Previously [published](../../../README.md) with [detail].\r\n", moved)
                self.assertIn(b"[detail]: ../../../docs/design.md\n", moved)
                self.assertEqual(changelog.generate(settings), preview)
                self.assertEqual(archive.read_bytes(), moved)
                edited = moved.replace(b"# Changelog - 1.0.x", b"# Published archive\r\n\r\nMaintainer's introduction.")
                archive.write_bytes(edited)
                self.assertEqual(changelog.generate(settings), preview)
                self.assertEqual(archive.read_bytes(), edited)

    def test_archive_introduction_cannot_turn_a_relocated_literal_into_a_link(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            archive = root / "docs/archives/changelog/1.0.md"
            archive.parent.mkdir(parents=True)
            previous = b"# Changelog\n\n## [1.0.1]\n\n- Literal [manual] in released notes.\n"
            older = b"# Archived notes\n\n[manual]: https://example.org/archive-manual\n\n## [1.0.0]\n\n- Older patch.\n"
            path.write_bytes(previous)
            archive.write_bytes(older)
            settings = reviewed_changelog(root)
            rendered = "# Changelog\n\n## [1.1.0]\n\n- Next series.\n\n## [1.0.1]\n\n- Literal [manual] in released notes.\n\n## [1.0.0]\n\n- Older patch.\n"
            with (
                patch("research_repo_tools.changelog_history._reviewed", return_value={path: previous, archive: older}),
                patch.object(changelog, "_run_cliff", return_value=rendered),
            ):
                for dry_run in (True, False):
                    with self.assertRaisesRegex(ValueError, "conflicting published reference for 1.0.1"):
                        changelog.generate(settings, dry_run=dry_run)
                    self.assertEqual(path.read_bytes(), previous)
                    self.assertEqual(archive.read_bytes(), older)

    def test_growing_archive_keeps_links_used_only_by_its_introduction(self):
        from markdown_it import MarkdownIt

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            archive = root / "docs/archives/changelog/1.0.md"
            archive.parent.mkdir(parents=True)
            introduction = b"# Archived notes\r\n\r\nSee [policy]. Keep [literal] and `[example]`.\r\n\r\n"
            definition = b"[policy]:\r\n  <https://example.org/policy>\r\n  'Policy guide'"
            old = introduction + b"## [1.0.0]\r\n\r\nOlder.\r\n\r\n" + definition + b"\r\n[example]: unused.md\r\n"
            previous = b"# Changelog\n\n## [1.0.1]\n\nPatch.\n"
            originals = {path: previous, archive: old}
            settings = reviewed_changelog(root)

            def generate(new_patch, footer, *, dry_run=False):
                rendered = f"# Changelog\n\n## [1.1.0]\n\nNext.\n\n## [1.0.2]\n\n{new_patch}\n\n## [1.0.1]\n\nPatch.\n\n## [1.0.0]\n\nOlder.\n\n{footer}\n"
                with patch.object(changelog, "_run_cliff", return_value=rendered):
                    return changelog.generate(settings, dry_run=dry_run)

            with patch("research_repo_tools.changelog_history._reviewed", return_value=originals):
                path.write_bytes(previous)
                archive.write_bytes(old)
                for label, footer, diagnostic in (
                    ("policy", "[policy]: https://example.org/other 'Policy guide'", "Conflicting reference definitions"),
                    ("policy", "[policy]: https://example.org/policy 'Other title'", "Conflicting reference definitions"),
                    ("literal", "[literal]: https://example.org/new", "conflicting published reference in archive introduction"),
                ):
                    for dry_run in (True, False):
                        with self.subTest(footer=footer, dry_run=dry_run), self.assertRaisesRegex(ValueError, diagnostic):
                            generate(f"Use [{label}].", footer, dry_run=dry_run)
                        self.assertEqual({file: file.read_bytes() for file in originals}, originals)

                for new_patch, footer in (("New patch.", ""), ("Use [policy].", '[POLICY]: https://example.org/policy "Policy guide"')):
                    with self.subTest(new_patch=new_patch):
                        path.write_bytes(previous)
                        archive.write_bytes(old)
                        generate(new_patch, footer)
                        published = archive.read_bytes()
                        self.assertTrue(published.startswith(introduction))
                        self.assertEqual(published.lower().count(b"[policy]:"), 1)
                        self.assertNotIn(b"unused.md", published)
                        html = MarkdownIt("commonmark").render(published.decode())
                        self.assertIn(
                            '<p>See <a href="https://example.org/policy" title="Policy guide">policy</a>. Keep [literal] and <code>[example]</code>.</p>', html
                        )
                        generate(new_patch, footer)
                        self.assertEqual(archive.read_bytes(), published)

    def test_linked_image_references_survive_rotation_and_reject_destination_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            archive = root / "docs/archives/changelog/1.0.md"
            prose = "- [![Build][badge]](https://example.org/build) and [![status]](https://example.org/status)."
            published = f"# Changelog\n\n## [1.0.0]\n\n{prose}\n\n[badge]: images/build.svg\n[status]: images/status.svg\n"
            path.write_bytes(published.encode())
            settings = reviewed_changelog(root)
            rendered = published.replace("## [1.0.0]", "## [1.1.0]\n\n- New series.\n\n## [1.0.0]")
            with patch("research_repo_tools.changelog_history._reviewed", return_value={path: published.encode()}):
                for image in ("build", "status"):
                    with self.subTest(image=image), patch.object(changelog, "_run_cliff", return_value=rendered.replace(f"{image}.svg", "changed.svg")):
                        with self.assertRaisesRegex(ValueError, "conflicting published reference for 1.0.0"):
                            changelog.generate(settings)
                        self.assertEqual(path.read_bytes(), published.encode())
                        self.assertFalse(archive.exists())
                with patch.object(changelog, "_run_cliff", return_value=rendered):
                    changelog.generate(settings)
                notes, source, _ = changelog.notes(settings, "v1.0.0")
                self.assertEqual(source, archive)
                self.assertIn(prose, notes)
                self.assertIn("[badge]: ../../../images/build.svg", notes)
                self.assertIn("[status]: ../../../images/status.svg", notes)

    def test_archived_fragments_target_the_document_that_retains_the_heading(self):
        from markdown_it import MarkdownIt

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            intro = "# Changelog\n\n### Root only\n\n[guide]: #root-only\n\n"
            release = "## [1.0.0]\n\n### Entry details\n\nRead [guide] or [details].\n"
            footer = "\n[details]: #entry-details\n"
            original = (intro + release + footer).encode()
            path.write_bytes(original)
            settings = reviewed_changelog(root)
            rendered = intro + "## [1.1.0]\n\n- New.\n\n" + release + footer
            with (
                patch("research_repo_tools.changelog_history._reviewed", return_value={path: original}),
                patch.object(changelog, "_run_cliff", return_value=rendered),
            ):
                changelog.generate(settings)
            notes, archive, _ = changelog.notes(settings, "v1.0.0")
            self.assertEqual(archive, root / "docs/archives/changelog/1.0.md")
            html = MarkdownIt("commonmark").render(notes)
            self.assertIn('<a href="../../../CHANGELOG.md#root-only">guide</a>', html)
            self.assertIn('<a href="#entry-details">details</a>', html)
            self.assertIn("### Root only", path.read_text(encoding="utf-8"))
            self.assertIn("### Entry details", archive.read_text(encoding="utf-8"))

    def test_rotation_supplies_real_definitions_for_legacy_paragraph_references(self):
        from markdown_it import MarkdownIt

        from research_repo_tools.archive_changelog import archive_changelog

        for footer in ("", "\n[guide]: docs/guide.md\n"):
            with self.subTest(footer=footer), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                path = root / "CHANGELOG.md"
                body = "Prose\n[guide]: docs/guide.md\n[unused]: unused.md\n\nSee [guide].\n"
                path.write_bytes(("# Changelog\n\n## [1.1.0]\n\n" + body + "\n## [1.0.0]\n\n" + body + footer).encode())
                archive_changelog(path)
                archive = root / "docs/archives/changelog/1.0.md"
                for output, target in ((path, "docs/guide.md"), (archive, "../../../docs/guide.md")):
                    env = {}
                    rendered = MarkdownIt("commonmark").render(output.read_text(encoding="utf-8"), env)
                    self.assertNotIn("UNUSED", env["references"])
                    self.assertIn(f'<p>See <a href="{target}">guide</a>.</p>', rendered)

    def test_rotation_checks_interior_references_before_deduplicating_the_footer(self):
        from markdown_it import MarkdownIt

        from research_repo_tools.archive_changelog import archive_changelog

        definition = '[guide]: docs/guide.md "User guide"'
        body = definition + "\n\nSee [guide]."
        for version in ("1.0.0", "1.1.0"):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                path = root / "CHANGELOG.md"
                archive = root / "docs/archives/changelog/1.0.md"
                releases = "".join(f"## [{v}]\n\n{body if version == v else 'Other release.'}\n\n" for v in ("1.1.0", "1.0.0"))
                for footer in (definition.replace("guide.md", "old.md"), definition.replace("User guide", "Old guide")):
                    for conflicting in (releases + footer, releases.replace("Other release.", f"> {footer}\n\nOther release.")):
                        original = ("# Changelog\n\n" + conflicting + "\n").encode()
                        path.write_bytes(original)
                        with self.assertRaisesRegex(ValueError, "Conflicting reference definitions for 'guide'"):
                            archive_changelog(path)
                        self.assertEqual(path.read_bytes(), original)
                        self.assertFalse(archive.parent.exists())
                path.write_bytes(("# Changelog\n\n" + releases + "[GUIDE]: <docs/guide.md> 'User guide'\n").encode())
                archive_changelog(path)
                recent = version == "1.1.0"
                document = (path if recent else archive).read_text(encoding="utf-8")
                self.assertEqual(document.casefold().count("[guide]:"), 1)
                href = "docs/guide.md" if recent else "../../../docs/guide.md"
                self.assertIn(f'<a href="{href}" title="User guide">guide</a>', MarkdownIt("commonmark").render(document))

    def test_preserved_external_archive_accepts_equivalent_unicode_destinations(self):
        from research_repo_tools import changelog_history

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "café"
            path, archive = root / "CHANGELOG.md", root.parent / "history" / "1.0.md"
            original = b"# Changelog\n\n## [1.0.0]\n\nSee [guide].\n\n[guide]: docs/guide.md 'Guide'\n"
            with patch.object(changelog_history, "_reviewed", return_value={path: original}):
                for prefix in ("../café", "../caf%C3%A9"):
                    with self.subTest(prefix=prefix):
                        retained = {archive: original.replace(b"docs/guide.md", f"{prefix}/docs/guide.md".encode())}
                        self.assertEqual(changelog_history.preserve(root, "a" * 40, retained, retained.copy()), retained)
                        drift = {archive: retained[archive].replace(b"guide.md", b"other.md")}
                        with self.assertRaisesRegex(ValueError, "conflicting retained release 1.0.0"):
                            changelog_history.preserve(root, "a" * 40, drift, drift.copy())

    def test_notes_keep_list_and_quote_definitions_resolvable_after_extraction(self):
        from markdown_it import MarkdownIt

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = config.parse({}, root=root)
            for container in ("", "> "):
                with self.subTest(container=container):
                    body = "- Read [guide].\n\n    [guide]:\n      <docs/guide.md>\n      'User guide'".split("\n")
                    document = "# Changelog\n\n## [1.0.0]\n\n" + "\n".join(container + line for line in body) + "\n\nClosing paragraph.\n"
                    (root / "CHANGELOG.md").write_bytes(document.encode())
                    notes = changelog.notes(settings, "v1.0.0")[0]
                    rendered = MarkdownIt("commonmark").render(notes)
                    self.assertIn('<a href="docs/guide.md" title="User guide">guide</a>', rendered)
                    self.assertIn("<p>Closing paragraph.</p>", rendered)
                    self.assertNotIn("<pre>", rendered)

    def test_multiline_reference_definitions_survive_archive_rotation_and_reject_incomplete_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            archive = root / "docs/archives/changelog/1.0.md"
            definition = '[guide]:\n  <docs/guide.md>\n  "User guide"'
            previous = f"# Changelog\n\n{definition}\n\n## [1.0.0]\n\n- Follow the [guide].\n"
            path.write_bytes(previous.encode())
            settings = reviewed_changelog(root)
            rendered = "# Changelog\n\n## [1.1.0]\n\n- New.\n\n## [1.0.0]\n\n- Follow the [guide].\n"
            self.assertIn(definition, changelog.notes(settings, "v1.0.0")[0])
            with patch("research_repo_tools.changelog_history._reviewed", return_value={path: previous.encode()}):
                changed_target = definition.replace("guide.md", "other.md")
                changed_title = definition.replace("User guide", "Changed title")
                history_error = "conflicting published reference for 1.0.0"
                for invalid, diagnostic in (
                    ("", history_error),
                    (changed_target, history_error),
                    (changed_title, history_error),
                    (f"{definition}\n\n{changed_target}", "Conflicting reference definitions for 'guide'"),
                ):
                    with self.subTest(invalid=invalid), patch.object(changelog, "_run_cliff", return_value=f"{rendered}\n{invalid}\n"):
                        with self.assertRaisesRegex(ValueError, diagnostic):
                            changelog.generate(settings)
                        self.assertEqual(path.read_bytes(), previous.encode())
                        self.assertFalse(archive.exists())
                for candidate in (f"{rendered}\n{definition}\n", rendered.replace("# Changelog\n", f"# Changelog\n\n{definition}\n")):
                    with patch.object(changelog, "_run_cliff", return_value=candidate):
                        preview = changelog.generate(settings, dry_run=True)
                        self.assertEqual(changelog.generate(settings), preview)
                        notes = changelog.notes(settings, "v1.0.0")[0]
                        self.assertIn("- Follow the [guide].", notes)
                        self.assertIn(definition.replace("docs/guide.md", "../../../docs/guide.md"), notes)

    def test_cr_only_reviewed_history_accepts_an_lf_checkout_and_retains_its_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            archive = root / "docs/archives/changelog/1.0.md"
            archive.parent.mkdir(parents=True)
            current = b"# Changelog\n\n## [1.1.0]\n\n- Reviewed prose.\n"
            older = b"# Archived notes\n\n## [1.0.0]\n\n- Earlier prose.\n"
            path.write_bytes(current)
            archive.write_bytes(older)
            settings = reviewed_changelog(root)
            reviewed = {p: p.read_bytes().replace(b"\n", b"\r") for p in (path, archive)}
            rendered = "# Changelog\n\n## [1.1.1]\n\n- Latest.\n\n## [1.1.0]\n\n- Regenerated.\n\n## [1.0.0]\n\n- Older rendering.\n"
            with patch("research_repo_tools.changelog_history._reviewed", return_value=reviewed), patch.object(changelog, "_run_cliff", return_value=rendered):
                result = changelog.generate(settings).encode()
                self.assertIn(b"## [1.1.0]\n\n- Reviewed prose.\n", result)
                self.assertEqual(path.read_bytes(), result)
                self.assertEqual(archive.read_bytes(), older)

    def test_preserved_final_paragraph_stays_separate_from_a_following_release(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            original = b"# Changelog\n\n## [1.0.1]\n\n- Reviewed paragraph."
            path.write_bytes(original)
            settings = reviewed_changelog(root)
            older = "## [1.0.0]\n\n- Earlier history.\n"
            generated = original.decode().replace("Reviewed paragraph.", "Updated rendering.") + "\n" + older
            with (
                patch("research_repo_tools.changelog_history._reviewed", return_value={path: original}),
                patch.object(changelog, "_run_cliff", return_value=generated),
            ):
                preview = changelog.generate(settings, dry_run=True)
                self.assertEqual(path.read_bytes(), original)
                self.assertIn("- Reviewed paragraph.\n\n" + older, preview)
                for _ in range(2):
                    self.assertEqual(changelog.generate(settings), preview)
                    self.assertEqual(path.read_bytes(), preview.encode())
                    self.assertIn("Earlier history.", changelog.notes(settings, "v1.0.0")[0])

    def test_history_compares_heading_destinations_and_ignores_code_examples(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            prose = "- Reviewed `[manual]`.\n\n```text\n[fenced]\n```\n"
            previous = "# Changelog\n\n## [v1.1.0] - 2026-01-08\n\n" + prose
            path.write_bytes(previous.encode())
            settings = reviewed_changelog(root)
            generated = (
                "# Changelog\n\n## [1.1.1] - 2026-01-09\n\n- Use [manual] and [fenced].\n\n## [1.1.0] - 2026-01-08\n\n- Rewritten.\n\n"
                "[manual]: docs/manual.md\n[fenced]: docs/example.md\n"
            )
            with patch("research_repo_tools.changelog_history._reviewed", return_value={path: previous.encode()}):
                with patch.object(changelog, "_run_cliff", return_value=generated):
                    result = changelog.generate(settings, dry_run=True)
                    self.assertIn("## [v1.1.0] - 2026-01-08\n\n" + prose, result)
                    self.assertIn("[manual]: docs/manual.md", result)
                for target in ("[1.1.0](https://example.org/edited)", "[1.1.0]"):
                    incoming = generated.replace("## [1.1.0]", "## " + target)
                    if target == "[1.1.0]":
                        incoming += "[1.1.0]: https://example.org/edited\n"
                    with self.subTest(target=target), patch.object(changelog, "_run_cliff", return_value=incoming):
                        with self.assertRaisesRegex(ValueError, "conflicting published heading"):
                            changelog.generate(settings)
                        self.assertEqual(path.read_bytes(), previous.encode())

    def test_changed_preamble_reference_cannot_redirect_published_notes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            published = "# Changelog\n\n[manual]: https://example.org/original\n\n## [1.1.0]\n\n- See [manual].\n"
            edited = published.replace("/original", "/edited")
            settings = reviewed_changelog(root)
            with patch("research_repo_tools.changelog_history._reviewed", return_value={path: published.encode()}):
                for retained, rendered in ((edited, published), (published, edited)):
                    path.write_bytes(retained.encode())
                    with self.subTest(retained=retained), patch.object(changelog, "_run_cliff", return_value=rendered):
                        with self.assertRaisesRegex(ValueError, "conflicting (retained release|published reference)"):
                            changelog.generate(settings)
                        self.assertEqual(path.read_bytes(), retained.encode())

    def test_generation_preserves_undefined_references_in_reviewed_headings_and_prose(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root / "CHANGELOG.md"
            original = b"# Changelog\n\n## [1.1.0] - 2026-01-08\n\n- Reviewed [manual].\n"
            path.write_bytes(original)
            settings = reviewed_changelog(root)
            generated = (
                "# Changelog\n\n## [1.1.1] - 2026-01-10\n\n- See [manual] and [new guide].\n\n"
                "## [1.1.0] - 2026-01-08\n\n- Rendered prose.\n\n[new guide]: https://example.org/guide\n"
            )
            with patch("research_repo_tools.changelog_history._reviewed", return_value={path: original}):
                for label in ("1.1.0", "manual"):
                    candidate = generated + f"[{label}]: https://example.org/changed\n"
                    with self.subTest(label=label), patch.object(changelog, "_run_cliff", return_value=candidate):
                        for preview in (True, False):
                            with self.assertRaisesRegex(ValueError, "conflicting published reference for 1.1.0"):
                                changelog.generate(settings, dry_run=preview)
                            self.assertEqual(path.read_bytes(), original)
                with patch.object(changelog, "_run_cliff", return_value=generated):
                    preview = changelog.generate(settings, dry_run=True).encode()
                    self.assertEqual(path.read_bytes(), original)
                    self.assertIn(b"- Reviewed [manual].", preview)
                    self.assertIn(b"[new guide]: https://example.org/guide", preview)
                    for _ in range(2):
                        self.assertEqual(changelog.generate(settings).encode(), preview)
                        self.assertEqual(path.read_bytes(), preview)

    @unittest.skipIf(os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1", "disposable Git mutations disabled")
    def test_published_history_checks_real_ancestor_and_preserves_checkout_bytes(self):
        environment = git_environment()
        with tempfile.TemporaryDirectory(prefix="changelog café ") as temporary:
            root = Path(temporary).resolve()

            def git(*args: str) -> bytes:
                return run_git_bytes(
                    ["--no-pager", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *args],
                    cwd=root,
                    env=environment,
                ).stdout

            git("init", "--template=", "--object-format=sha1")
            (root / ".gitattributes").write_bytes(b"*.md text eol=crlf filter=changelog\n")
            path = root / "CHANGELOG.md"
            archive = root / "docs/archives/changelog/1.0.md"
            archive.parent.mkdir(parents=True)
            body = b"## [1.1.0] - 2026-01-08\n\n- Reviewed [guide](README.md).\n"
            root_blob = b"# Changelog\n\n" + body
            archive_blob = b"# Archived notes\n\n## [1.0.0] - 2025-12-30\n\n- Archived text.\n"
            path.write_bytes(root_blob)
            archive.write_bytes(archive_blob)
            git("add", ".")
            git("commit", "-m", "Published notes")
            reviewed = git("rev-parse", "HEAD").decode("ascii").strip()
            git("commit", "--allow-empty", "-m", "Next release")
            divergent = git("commit-tree", "HEAD^{tree}", "-m", "Independent history").decode("ascii").strip()
            for target, blob in ((path, root_blob), (archive, archive_blob)):
                name = target.relative_to(root).as_posix()
                self.assertEqual(git("cat-file", "blob", f"{reviewed}:{name}"), blob)
                target.unlink()
                git("checkout-index", "--", name)
                self.assertEqual(target.read_bytes(), blob.replace(b"\n", b"\r\n"))
            # Preview and publication must read stored blobs without executing checkout filters.
            git("config", "filter.changelog.required", "true")
            git("config", "filter.changelog.smudge", "false")
            (root / "cliff.toml").write_bytes(b"[changelog]\n")
            settings = config.parse({"changelog": {"cliff-config": "cliff.toml", "published-history": reviewed}}, root=root)
            generated = (
                "# Changelog\n\n## [1.1.1] - 2026-01-10\n\n- New work.\n\n## [1.1.0] - 2026-01-08\n\n- New rendering.\n\n"
                "## [1.0.0] - 2025-12-30\n\n- New archive rendering.\n"
            )
            with patch.object(changelog, "_run_cliff", return_value=generated):
                before = {target: target.read_bytes() for target in (path, archive)}
                preview = changelog.generate(settings, dry_run=True).encode()
                self.assertIn(body.replace(b"\n", b"\r\n"), preview)
                self.assertIn(b"- New work.", preview)
                self.assertEqual({target: target.read_bytes() for target in before}, before)
                self.assertEqual(changelog.generate(settings).encode(), preview)
                self.assertEqual(path.read_bytes(), preview)
                self.assertEqual(archive.read_bytes(), before[archive])

                edited = preview.replace(b"- Reviewed", b"- Edited")
                path.write_bytes(edited)
                with self.assertRaisesRegex(ValueError, "conflicting retained release 1.1.0"):
                    changelog.generate(settings)
                self.assertEqual(path.read_bytes(), edited)
                path.write_bytes(preview)
                unrelated = config.parse({"changelog": {"cliff-config": "cliff.toml", "published-history": divergent}}, root=root)
                with self.assertRaisesRegex(ValueError, "must be an ancestor of HEAD"):
                    changelog.generate(unrelated)
                self.assertEqual(path.read_bytes(), preview)
                self.assertEqual(archive.read_bytes(), before[archive])

    def test_generation_rechecks_concurrent_edits_when_candidates_are_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = config.parse({"changelog": {"cliff-config": "cliff.toml"}}, root=root)
            (root / "cliff.toml").write_bytes(b"[changelog]\n")
            path = root / "CHANGELOG.md"
            generated = "# Changelog\n\n## [1.2.0]\n\n- Original.\n"
            with patch.object(changelog, "_run_cliff", return_value=generated):
                retained = changelog.generate(settings, dry_run=True).encode()
            edited = retained.replace(b"- Original.", b"- Concurrent edit.")
            self.assertNotEqual(edited, retained)

            def render(*args, **kwargs):
                path.write_bytes(edited)
                return generated

            for dry_run in (False, True):
                path.write_bytes(retained)
                with patch.object(changelog, "_run_cliff", side_effect=render), self.assertRaisesRegex(ValueError, "changed during generation"):
                    changelog.generate(settings, dry_run=dry_run)
                self.assertEqual(path.read_bytes(), edited)

    def test_rebuild_reviews_changes_before_replacing_retained_history(self):
        from research_repo_tools import files

        self.enterContext(patch.object(changelog, "run_git_command", return_value=subprocess.CompletedProcess([], 0, "false\n")))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            policy = root / "research.toml"
            policy.write_bytes(b'[changelog]\ncliff-config="cliff.toml"\n')
            (root / "cliff.toml").write_bytes(b"[changelog]\n")
            args = ["--config", str(policy), "changelog"]
            settings = config.load(root=root, path=policy)
            path = root / "CHANGELOG.md"
            path.write_bytes(b"# Changelog\r\r## [1.2.0] - 2020-04-01\r\r- New.\r")
            archives = root / "docs/archives/changelog"
            archives.mkdir(parents=True)
            old = archives / "1.0.md"
            old.write_bytes(b"# Archive\n\n## [1.0.0] - 2019-01-01\n\n- Truncated.\n")
            obsolete = archives / "1.2.md"
            obsolete.write_bytes(b"# Obsolete archive\n")
            # Only ASCII numeric filenames belong to the generated archive inventory.
            notes = archives / "1.2\N{ARABIC-INDIC DIGIT THREE}.md"
            notes.write_bytes(b"# Maintainer notes\n")
            generated = "# Changelog\n\n## [1.2.0] - 2022-01-01\n\n- New.\n\n## [1.1.0] - 2019-08-09\n\n- Middle.\n\n## [1.0.0] - 2018-01-01\n\n- Complete continuation.\n"

            def snapshot():
                return {target: target.read_bytes() for target in (path, *archives.glob("*.md"))}

            before = snapshot()
            for prospective in (False, True):
                with (
                    patch("research_repo_tools.changelog._run_cliff", return_value=generated),
                    self.assertRaisesRegex(ValueError, "conflicting retained release"),
                ):
                    changelog.generate(settings, tag="v1.2.0" if prospective else None, released="2020-04-01" if prospective else None)
            with patch("research_repo_tools.changelog._run_cliff", return_value=generated):
                preview = io.StringIO()
                with redirect_stdout(preview):
                    self.assertEqual(cli.main([*args, "rebuild"]), 0)
                diff = preview.getvalue()
                self.assertIn("a/CHANGELOG.md", diff)
                self.assertIn("--- /dev/null\n+++ b/docs/archives/changelog/1.1.md", diff)
                self.assertIn("--- a/docs/archives/changelog/1.2.md\n+++ /dev/null", diff)
                self.assertIn("-- Truncated.", diff)
                self.assertIn("+- Complete continuation.", diff)
                self.assertEqual(snapshot(), before)
                replace_path = files._replace_path

                def interrupt_archive(source, destination):
                    if destination == old.resolve():
                        self.assertFalse(obsolete.exists())
                        raise OSError("publication interrupted")
                    replace_path(source, destination)

                with patch.object(files, "_replace_path", side_effect=interrupt_archive), self.assertRaisesRegex(OSError, "interrupted"):
                    changelog.rebuild(settings, apply=True)
                self.assertEqual(snapshot(), before)
                self.assertEqual(changelog.rebuild(settings, apply=True), diff)
                self.assertFalse(obsolete.exists())
                self.assertEqual(notes.read_bytes(), before[notes])
                self.assertIn(b"2019-01-01", old.read_bytes())
                self.assertIn(b"2020-04-01", path.read_bytes())
                self.assertEqual(changelog.rebuild(settings), "")
            published = snapshot()
            for damaged, error in (
                (generated.split("## [1.0.0]")[0], "drops retained releases"),
                (generated + "\n## [1.0.0]\n", "Duplicate release"),
            ):
                with patch("research_repo_tools.changelog._run_cliff", return_value=damaged), self.assertRaisesRegex(ValueError, error):
                    changelog.rebuild(settings, apply=True)
                self.assertEqual(snapshot(), published)

    def test_rebuild_preserves_a_concurrent_edit_while_replacements_are_staged(self):
        from research_repo_tools import files

        self.enterContext(patch.object(changelog, "run_git_command", return_value=subprocess.CompletedProcess([], 0, "false\n")))
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = config.parse({"changelog": {"cliff-config": "cliff.toml"}}, root=root)
            (root / "cliff.toml").write_bytes(b"[changelog]\n")
            path = root / "CHANGELOG.md"
            path.write_bytes(b"# Changelog\n\n## [1.2.0]\n\n- Original.\n")
            obsolete = root / "docs/archives/changelog/1.2.md"
            obsolete.parent.mkdir(parents=True)
            obsolete.write_bytes(b"# Obsolete\n")
            edit = b"# Changelog\n\n## [1.2.0]\n\n- Concurrent edit.\n"
            stage = files._stage_writes

            def stage_and_edit(writes):
                result = stage(writes)
                path.write_bytes(edit)
                return result

            with (
                patch.object(changelog, "_run_cliff", return_value="# Changelog\n\n## [1.2.0]\n\n- Generated.\n"),
                patch.object(files, "_stage_writes", side_effect=stage_and_edit),
                self.assertRaisesRegex(ValueError, "changed during rebuild"),
            ):
                changelog.rebuild(settings, apply=True)
            self.assertEqual(path.read_bytes(), edit)
            self.assertEqual(obsolete.read_bytes(), b"# Obsolete\n")

    def test_shallow_rebuild_refuses_preview_and_apply_before_rendering(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "pyproject.toml").write_bytes(b'[tool.research-repo-tools.changelog]\nowner="example"\nrepository="fixture"\n')
            path = root / "CHANGELOG.md"
            original = b"# Changelog\n\n## [1.2.0]\n\n- Retained history.\n"
            path.write_bytes(original)
            for flags in ([], ["--apply"]):
                with (
                    self.subTest(flags=flags),
                    patch.object(changelog, "run_git_command", return_value=subprocess.CompletedProcess([], 0, "true\n")) as git,
                    patch.object(changelog, "_run_cliff", side_effect=AssertionError("shallow history reached the renderer")),
                    redirect_stderr(io.StringIO()) as errors,
                ):
                    self.assertEqual(cli.main(["--root", str(root), "changelog", "rebuild", *flags]), 1)
                    self.assertIn("full Git history", errors.getvalue())
                    git.assert_called_once_with(["rev-parse", "--is-shallow-repository"], cwd=root.resolve())
                    self.assertEqual(path.read_bytes(), original)

    def test_cli_preview_and_failure_use_same_policy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "research.toml").write_bytes(b'[changelog]\nowner="example"\nrepository="test"\ndate-source="citation"\n')
            (root / "CITATION.cff").write_bytes(b"version: 1.2.3\ndate-released: 2024-02-29\n")
            path = root / "CHANGELOG.md"
            path.write_bytes(b"# Changelog\n\n## [Unreleased]\n\n- Original.\n")
            args = ["--config", str(root / "research.toml"), "changelog", "generate", "--tag", "v1.2.3"]
            generated = "# Changelog\n\n## [1.2.3] - 2000-01-01\n\n- New.\n"
            before = path.read_bytes()
            with (
                patch("research_repo_tools.changelog.run_safe_command", return_value=subprocess.CompletedProcess([], 0, generated)),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cli.main([*args, "--dry-run"]), 0)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(cli.main(args), 0)
                published = path.read_bytes()
                self.assertIn(b"2024-02-29", published)
                self.assertEqual(cli.main(args), 0)
                self.assertEqual(path.read_bytes(), published)
                (root / "CITATION.cff").write_bytes(b"version: 1.2.3\ndate-released: 2024-03-01\n")
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(cli.main(args), 1)
                self.assertEqual(path.read_bytes(), published)


if __name__ == "__main__":
    unittest.main()
