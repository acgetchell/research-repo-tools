"""Shared postprocess changelog behavior and regression cases."""

import os
import stat
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never

import pytest

from research_repo_tools import files
from research_repo_tools import postprocess_changelog as postprocess_changelog
from research_repo_tools.postprocess_changelog import (
    _CodeFence,
    _compact_entry,
    _inject_summary_sections,
    _is_isolated_body_heading,
    _max_pr_number,
    _normalize_list_continuation_indent,
    _normalize_squash_heading,
    _process_code_fence,
    _reflow_line,
    _squash_heading_parts,
    _strip_dependabot_metadata,
    main,
    normalize_entry_headings_text,
    postprocess,
    postprocess_text,
)
from tests.doubles import attribute, raises, substitute

_OWNER_REPO = "example/consumer"
_PR_URL = f"https://github.com/{_OWNER_REPO}/pull"
_COMMIT_URL = f"https://github.com/{_OWNER_REPO}/commit"
if TYPE_CHECKING:
    from pathlib import Path


def _pr(n: int) -> str:
    """
    Return a Markdown-formatted pull request link for a given pull request number.

    Parameters:
        n (int): Pull request number.

    Returns:
        str: Markdown link in the form "[#<n>](<PR_URL>/<n>)".
    """
    return f"[#{n}]({_PR_URL}/{n})"


def _commit(short: str = "abc1234", full: str = "abc1234deadbeef0123456789") -> str:
    """
    Format a markdown link that references a commit using a short hash as link text and the full hash in the URL.

    Parameters:
        short (str): Short commit identifier used as the link text (rendered in backticks).
        full (str): Full commit hash used to construct the target URL.

    Returns:
        commit_link (str): Markdown link of the form [`<short>`](<commit_url>/<full>).
    """
    return f"[`{short}`]({_COMMIT_URL}/{full})"


def _merged_pr_summary_block(text: str) -> str:
    """Return the injected merged-PR summary block."""
    start = text.index("### Merged Pull Requests")
    end = text.find("\n### ", start + len("### Merged Pull Requests"))
    return text[start:] if end == -1 else text[start:end]


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_prose_escaping_preserves_code_across_section_boundaries(fence: str) -> None:
    code = f"{fence}rust\nfn solve<T>() -> Result<T, Error>;\n### Changed\n{fence}"
    content = (
        "# Changelog\n\n## [Unreleased]\n\n### ⚠️ Breaking Changes\n\n"
        "- Replace <Old> with ``Vector<T>`` and `Result<T, E>`; retain &lt;Literal&gt;.\n\n"
        f"{code}\n\n- Adopt <New>.\n\n### Changed\n\n- Preserve existing <Other> prose.\n"
    )
    result = postprocess_text(content)
    assert "- Replace &lt;Old&gt; with ``Vector<T>`` and `Result<T, E>`; retain &lt;Literal&gt;." in result
    assert code in result
    assert "- Adopt &lt;New&gt;." in result
    assert "- Preserve existing &lt;Other&gt; prose." in result
    assert postprocess_text(result) == result


def test_wildcards_in_link_destinations_are_preserved() -> None:
    link = "[lookup](https://example.org/search?q=foo*)"
    result = postprocess_text(f"# Changelog\n\n## [Unreleased]\n\n- {link} supports foo*\n")
    assert f"{link} supports `foo*`" in result
    assert postprocess_text(result) == result


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("Use foo*\r\rUse bar*\r", "Use `foo*`\r\rUse `bar*`\r"),
        ("## Use foo*\r\n\rUse bar*\n\nLast baz*", "#### Use `foo*`\r\n\rUse `bar*`\n\nLast `baz*`"),
    ],
)
def test_archive_wildcards_preserve_physical_line_endings(source: str, expected: str) -> None:
    assert normalize_entry_headings_text(source) == expected
    assert normalize_entry_headings_text(expected) == expected


@pytest.mark.parametrize("normalize", [postprocess_text, normalize_entry_headings_text])
def test_wildcard_next_to_unmatched_backticks(normalize) -> None:
    source = "`foo*"
    assert normalize(source).removesuffix("\n") == source
    assert normalize(source + "\n\nUse bar*\n") == source + "\n\nUse `bar*`\n"


@pytest.mark.parametrize("normalize", [postprocess_text, normalize_entry_headings_text])
def test_wildcard_after_a_fenced_table_example(normalize) -> None:
    example = "~~~text\n| Pattern |\n| --- |\n~~~\n"
    result = normalize(example + "Use foo*\n")
    assert result.startswith(example)
    assert result.endswith("Use `foo*`\n")
    assert normalize(result) == result


def test_code_delimiters_cannot_span_paragraphs_to_hide_angle_escaping() -> None:
    source = "`start\n\n<Old> and `end\n"
    assert postprocess_text(source) == "`start\n\n&lt;Old&gt; and `end\n"


@pytest.mark.parametrize("normalize", [postprocess_text, normalize_entry_headings_text])
def test_wildcards_beside_emphasis_with_code_and_an_autolink(normalize) -> None:
    protected = "*Use `value* name` inside* and <https://example.org/?q=foo*>"
    assert normalize(f"{protected} with bar*\n") == f"{protected} with `bar*`\n"


def test_wildcard_in_prose_exposed_by_angle_escaping() -> None:
    result = postprocess_text("<Old>\nfoo*\n")
    assert result == "&lt;Old&gt;\n`foo*`\n"
    assert postprocess_text(result) == result


@pytest.mark.parametrize("normalize", [postprocess_text, normalize_entry_headings_text])
def test_wildcard_in_prose_immediately_before_a_table(normalize) -> None:
    table = "| Pattern |\n| --- |\n| bar* |\n"
    result = normalize(f"Use foo*\n{table}")
    assert result == f"Use `foo*`\n{table}"
    assert normalize(result) == result


@pytest.mark.parametrize("normalize", [postprocess_text, normalize_entry_headings_text])
def test_wildcard_inside_link_code_with_a_closing_bracket(normalize) -> None:
    from markdown_it import MarkdownIt

    source = "See [the command `echo ']' foo* bar`](guide) and foo*\n"
    result = normalize(source)
    assert result == "See [the command `echo ']' foo* bar`](guide) and `foo*`\n"
    rendered = MarkdownIt("commonmark").render(result)
    assert "<a href=\"guide\">the command <code>echo ']' foo* bar</code></a> and <code>foo*</code>" in rendered
    assert normalize(result) == result


@pytest.mark.parametrize("normalize", [postprocess_text, normalize_entry_headings_text])
@pytest.mark.parametrize("usage", ["[lookup][foo*]", "[foo*][]", "[foo*]", "![lookup][FOO*]"])
def test_wildcard_reference_labels_still_resolve_beside_bare_identifiers(normalize, usage: str) -> None:
    from markdown_it import MarkdownIt

    definition = "[foo*]: https://example.org/"
    source = f"# Changelog\n\n## [Unreleased]\n\n- {usage} supports foo*\n\n{definition}\n"
    result = normalize(source)
    assert f"{usage} supports `foo*`" in result
    assert definition in result
    targets = [
        token.attrGet("src" if token.type == "image" else "href")
        for block in MarkdownIt("commonmark").parse(result)
        for token in block.children or ()
        if token.type in {"link_open", "image"}
    ]
    assert targets == ["https://example.org/"]
    assert normalize(result) == result


@pytest.mark.parametrize("normalize", [postprocess_text, normalize_entry_headings_text])
@pytest.mark.parametrize(
    ("usage", "definition"),
    [("[lookup][foo*\nbar]", "[foo* bar]"), ("[foo* bar][]", "[foo*\nbar]")],
)
def test_wildcard_reference_across_soft_breaks(normalize, usage: str, definition: str) -> None:
    from markdown_it import MarkdownIt

    source = f"Use {usage} and foo*\n\n{definition}: https://example.org/\n"
    parser = MarkdownIt("commonmark")
    link = '<a href="https://example.org/">'
    assert link in parser.render(source)
    result = normalize(source)
    assert result == source.replace("and foo*", "and `foo*`")
    assert link in parser.render(result)
    assert normalize(result) == result


@pytest.mark.parametrize("normalize", [postprocess_text, normalize_entry_headings_text])
def test_wildcard_query_in_reference_destination(normalize) -> None:
    from markdown_it import MarkdownIt

    definition = "[guide]: https://example.org/search?q=foo*"
    source = f"See [guide] for foo*\n\n{definition}\n"
    result = normalize(source)
    assert "for `foo*`" in result
    assert definition in result
    assert '<a href="https://example.org/search?q=foo*">guide</a>' in MarkdownIt("commonmark").render(result)
    assert normalize(result) == result


@pytest.mark.parametrize("normalize", [postprocess_text, normalize_entry_headings_text])
def test_wildcard_query_after_a_multiline_definition(normalize) -> None:
    from markdown_it import MarkdownIt

    source = "See [a] and [b].\n\n[a]:\n  /one\n[b]: https://example.org/?q=foo*\n"
    parser = MarkdownIt("commonmark")
    assert '<a href="/one">a</a> and <a href="https://example.org/?q=foo*">b</a>' in parser.render(source)
    result = normalize(source)
    assert result == source
    assert normalize(result) == result


def test_prose_escaping_preserves_markdown_syntax_and_literal_code() -> None:
    source = (
        "# Changelog\n\n## [Unreleased]\n\n### Added\n\n"
        "- Replace <Old> with `Result<T>`; keep `&lt;T&gt;`.\n\n"
        "  > Read <https://example.com/guide> or <dev@example.com>.\n\n"
        "  [<Guide>](<docs/a b.md>) and [reference].\n\n"
        "  Escape \\<Literal\\>.\n\n"
        "[reference]: <docs/a b.md>\n"
    )
    result = postprocess_text(source)
    assert "- Replace &lt;Old&gt; with `Result<T>`; keep `&lt;T&gt;`." in result
    assert "> Read <https://example.com/guide> or <dev@example.com>." in result
    assert "[&lt;Guide&gt;](<docs/a b.md>)" in result
    assert "Escape \\<Literal\\>." in result
    assert "[reference]: <docs/a b.md>" in result
    assert postprocess_text(result) == result


class TestStripTrailingBlanks:
    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            pytest.param("# Changelog\n\n- Item\n\n\n\n", "# Changelog\n\n- Item\n", id="extra-trailing-lines"),
            pytest.param("# Changelog\n\n- Item\n", "# Changelog\n\n- Item\n", id="single-trailing-newline"),
            pytest.param("# Changelog\n\n- Item", "# Changelog\n\n- Item\n", id="missing-newline"),
            pytest.param(
                "# Changelog\n\n## [1.0.0]\n\n### Added\n\n- Item\n\n\n\n", "# Changelog\n\n## [1.0.0]\n\n### Added\n\n- Item\n", id="internal-blanks"
            ),
            pytest.param("\n", "\n", id="newline-only"),
            pytest.param("", "\n", id="empty"),
        ],
    )
    def test_trailing_newline(self, tmp_path: Path, content: str, expected: str) -> None:
        path = tmp_path / "CHANGELOG.md"
        path.write_text(content, encoding="utf-8", newline="\n")
        postprocess(path)
        assert path.read_text(encoding="utf-8") == expected

    @pytest.mark.parametrize("failure_point", ["stage", "fsync", "replace"])
    def test_atomic_write_failure_preserves_original(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_point: str) -> None:
        f = tmp_path / "CHANGELOG.md"
        original = b"# Changelog\n\n- Item\n\n\n"
        f.write_bytes(original)

        def fail(*_args: object, **_kwargs: object) -> Never:
            msg = f"simulated {failure_point} failure"
            raise OSError(msg)

        if failure_point == "stage":
            monkeypatch.setattr(files.os, "open", fail)
        elif failure_point == "fsync":
            monkeypatch.setattr(files.os, "fsync", fail)
        else:
            monkeypatch.setattr(Path, "replace", fail)
        with pytest.raises(OSError, match=f"simulated {failure_point} failure"):
            postprocess(f)
        assert f.read_bytes() == original
        assert not list(tmp_path.glob(".CHANGELOG.md.*.tmp"))


class TestDependabotMetadata:
    def test_strips_yaml_footer_from_commit_body(self) -> None:
        content = "- Update setuptools [`abcdef0`](https://example.com/commit/abcdef0)\n\n  Updates setuptools to 83.0.0\n\n---\n\n  updated-dependencies:\n\n- dependency-name: setuptools\n  dependency-version: 83.0.0\n  dependency-type: direct:development\n  ...\n- Next entry\n"
        assert (
            _strip_dependabot_metadata(content)
            == "- Update setuptools [`abcdef0`](https://example.com/commit/abcdef0)\n\n  Updates setuptools to 83.0.0\n\n- Next entry\n"
        )

    def test_preserves_unrelated_thematic_break(self) -> None:
        content = "- Entry\n\n---\n\nAdditional context\n"
        assert _strip_dependabot_metadata(content) == content

    def test_postprocess_text_strips_dependabot_footer(self) -> None:
        content = "- Update setuptools\n\n---\n\nupdated-dependencies:\n- dependency-name: setuptools\n  dependency-version: 83.0.0\n...\n\n- Next entry\n"
        result = postprocess_text(content)
        assert "updated-dependencies:" not in result
        assert result == "- Update setuptools\n- Next entry\n"

    def test_postprocess_text_preserves_dependabot_markers_inside_yaml_fence(self) -> None:
        fenced_example = "```yaml\n---\nupdated-dependencies:\n- dependency-name: setuptools\n...\n```"
        result = postprocess_text(f"Example metadata:\n\n{fenced_example}\n")
        assert fenced_example in result


class TestRumdlCompatibility:
    def test_interleaved_sibling_titles_keep_their_own_details_and_references(self) -> None:
        content = (
            f"# Changelog\n\n## [1.0.0]\n\n### Added\n\n- One {_commit()}\n\n"
            "#### Verify\n\n- First check.\n\n#### Publish\n\nFirst upload.\n\n"
            f"- Two {_commit('def1234', 'def1234deadbeef')}\n\n"
            "#### Verify ####\n\n- Second check.\n\n#### Publish\n\nSecond upload.\n\n"
            "### Fixed\n\n#### Verify\n\nIndependent check.\n\n[1.0.0]: https://example.com/releases/1\n"
        )
        result = postprocess_text(content)
        assert result.count("#### Verify") == 1
        assert result.count("- **Verify**") == result.count("- **Publish**") == 2
        assert "- **Publish**\n\n  First upload.\n\n---\n\n- Two" in result
        assert "- **Verify**\n\n  - Second check.\n\n- **Publish**\n\n  Second upload." in result
        assert "### Fixed\n\n#### Verify\n\nIndependent check.\n\n[1.0.0]:" in result
        assert postprocess_text(result) == result

    def test_subsection_list_preserves_literals_and_does_not_add_a_pr_summary(self) -> None:
        content = (
            f"# Changelog\n\n## [1.0.0]\n\n### Changed\n\n- Ship tools {_commit()}\n\n"
            f"  * feat: support exports\n\n  - See {_pr(24)} for  context.\n"
            "    Keep `a  b`.\n\n    ```text\n      indented  literal\n    ```\n"
            f"  - Second detail.\n\n- Follow up {_commit('def1234', 'def1234deadbeef')}\n"
        )
        result = postprocess_text(content)
        assert f"#### feat: support exports\n\n- See {_pr(24)} for context.\n  Keep `a  b`." in result
        assert "\n\n  ```text\n    indented  literal\n  ```\n\n- Second detail." in result
        assert "### Merged Pull Requests" not in result
        assert postprocess_text(result) == result

    def test_removes_blank_between_peer_list_items(self) -> None:
        content = "# Changelog\n\n## [1.0.0] - 2026-01-01\n\n### Added\n\n- First item\n  [`1111111`](https://github.com/example/consumer/commit/1111111111111111111111111111111111111111)\n\n- Second item\n"
        result = postprocess_text(content)
        assert "\n\n- Second item\n" not in result
        assert "\n- Second item\n" in result

    @pytest.mark.parametrize("wrap", [" ", "\n    "])
    def test_authored_commit_citation_stays_in_its_subsection(self, wrap: str) -> None:
        from markdown_it import MarkdownIt

        first, cited, last = _commit(), _commit("bbbbbbb", "b" * 40), _commit("ccccccc", "c" * 40)
        source = (
            f"# Changelog\n\n## [Unreleased]\n\n### Changed\n\n- First {first}\n\n  #### Details\n\n  - Refer to {_pr(24)} at{wrap}{cited}\n\n- Next {last}\n"
        )
        result = postprocess_text(source)
        assert "### Merged Pull Requests" not in result
        assert result.count("\n---\n") == 1
        assert f"\n---\n\n- Next {last}" in result
        assert _pr(24) in result
        hrefs = [t.attrGet("href") for block in MarkdownIt("commonmark").parse(result) for t in block.children or () if t.type == "link_open"]
        assert hrefs.count(f"{_COMMIT_URL}/{'b' * 40}") == 1
        assert postprocess_text(result) == result

    def test_body_citation_preserves_literal_link_markup(self) -> None:
        cited = _commit()
        source = (
            f"# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- First {cited}\n\n  #### Details\n\n"
            f"  - See {_pr(24)} and ``the literal {cited}\n    without following it``.\n\n- Next {cited}\n"
        )
        result = postprocess_text(source)
        assert f"``the literal {cited}\n" in result
        assert "### Merged Pull Requests" not in result
        assert result.count("\n---\n") == 1
        assert f"\n---\n\n- Next {cited}" in result
        assert postprocess_text(result) == result

    @pytest.mark.parametrize(("bullet", "code_indent"), [("", "      "), ("  ", "        "), ("  ", "\t\t")])
    def test_indented_code_example_moves_with_its_list(self, bullet: str, code_indent: str) -> None:
        from markdown_it import MarkdownIt

        literal = "```text\n\tindented\n\n  end\n```\n"
        example = "\n".join(code_indent + row if row else "" for row in literal.split("\n"))
        source = f"# Changelog\n\n## [Unreleased]\n\n### Changed\n\n- Parent {_commit()}\n\n#### Details\n\n{bullet}- Item\n\n{example}"
        result = postprocess_text(source)
        for document in (source, result):
            tokens = MarkdownIt("commonmark").parse(document)
            assert [token.content for token in tokens if token.type == "code_block"] == [literal]
        if not bullet:
            assert example in result
        assert postprocess_text(result) == result

    def test_preserves_blank_after_nested_body_before_top_level_peer(self) -> None:
        content = "# Changelog\n\n## [1.0.0] - 2026-01-01\n\n### Added\n\n- First item\n\n  - Body point\n  - Body point\n\n- Second item\n"
        result = postprocess_text(content)
        assert "\n\n- Second item\n" in result

    def test_preserves_blank_before_first_nested_item_after_parent_item(self) -> None:
        content = "# Changelog\n\n## [1.0.0] - 2026-01-01\n\n### Added\n\n- Parent item\n\n  - First nested detail\n"
        result = postprocess_text(content)
        assert "- Parent item\n\n  - First nested detail\n" in result

    def test_spaces_all_peers_when_a_later_item_has_a_body(self) -> None:
        content = "# Changelog\n\n## [1.0.0] - 2026-01-01\n\n### Added\n\n- Simple item [`1111111`](https://github.com/example/consumer/commit/1111111111111111111111111111111111111111)\n- Item with body [`2222222`](https://github.com/example/consumer/commit/2222222222222222222222222222222222222222)\n\n  Body paragraph.\n"
        result = postprocess_text(content)
        assert "\n- Simple item" in result
        assert "\n\n- Item with body" in result

    def test_normalizes_git_cliff_escaped_email_autolink(self) -> None:
        source = "Co-Authored-By: Oz &lt;oz-agent@warp.dev&gt;\n"
        assert postprocess_text(source) == "Co-Authored-By: Oz <oz-agent@warp.dev>\n"

    @pytest.mark.parametrize(
        "literal",
        [
            "`&lt;code@example.com&gt;`",
            "``&lt;code@example.com&gt; and `nested` ``",
            "```&lt;code@example.com&gt; and ``nested`` ```",
            "`&lt;code@example.com&gt;\nand &lt;other@example.com&gt;`",
            "``&lt;code@example.com&gt;\nand `nested` &lt;other@example.com&gt;``",
        ],
        ids=["single", "double", "triple", "multiline-single", "multiline-double"],
    )
    def test_email_normalization_preserves_literal_code_fences_and_tables(self, literal: str) -> None:
        source = (
            "# Changelog\n\n## [Unreleased]\n\n### Changed\n\n"
            "Co-Authored-By: Before &lt;before@example.com&gt;\n\n"
            f"- Keep {literal} and `&lt;T&gt;`.\n\n"
            "```text\nCo-Authored-By: Code &lt;fenced@example.com&gt;\n```\n\n"
            "| Literal |\n| --- |\n| &lt;table@example.com&gt; |\n\n"
            "Co-Authored-By: After &lt;after@example.com&gt;\n"
        )
        expected = source.replace("&lt;before@example.com&gt;", "<before@example.com>").replace("&lt;after@example.com&gt;", "<after@example.com>")
        assert postprocess_text(source) == expected
        assert postprocess_text(expected) == expected

    def test_escaped_and_unmatched_backticks_do_not_hide_prose_email_autolinks(self) -> None:
        source = "Escaped \\`&lt;escaped@example.com&gt;\\` and unmatched `` &lt;plain@example.com&gt;.\n\n`&lt;code@example.com&gt;`\n"
        expected = "Escaped \\`<escaped@example.com>\\` and unmatched `` <plain@example.com>.\n\n`&lt;code@example.com&gt;`\n"
        assert postprocess_text(source) == expected
        assert postprocess_text(expected) == expected

    def test_preserves_blank_after_mixed_body_before_top_level_peer(self) -> None:
        content = "# Changelog\n\n## [1.0.0] - 2026-01-01\n\n### Changed\n\n- First item\n\n  Body paragraph.\n\n  - Body point\n  - Body point\n\n  More body prose.\n\n- Second item\n"
        result = postprocess_text(content)
        assert "\n\n- Second item\n" in result

    def test_preserves_blank_before_list_item_body(self) -> None:
        content = "# Changelog\n\n## [1.0.0] - 2026-01-01\n\n### Added\n\n- First item\n\n  Body paragraph.\n"
        result = postprocess_text(content)
        assert "- First item\n\n  Body paragraph.\n" in result


class TestReflowLine:
    @pytest.mark.parametrize("indent", ["", "  "])
    @pytest.mark.parametrize("borders", [False, True])
    def test_normalization_preserves_pipe_tables(self, indent: str, borders: bool) -> None:
        rows = ["Case | Description", ":--- | ---:", "A | " + "ordinary words " * 20, r"B | A code span `a\|b` and a [link](docs/a.md)"]
        table = "\n".join(indent + (f"| {row} |" if borders else row) for row in rows)
        text = "# Changelog\n\n## [Unreleased]\n\n### Changed\n\n- Results\n\n" + table + "\n"
        normalized = postprocess_text(text)
        assert table in normalized
        assert postprocess_text(normalized) == normalized

    def test_table_preservation_ends_at_blank_or_heading(self) -> None:
        row = "a single cell " * 20
        table = "| Description |\n| --- |\n" + row
        long_prose = "ordinary prose " * 20
        for boundary in ("\n\n", "\n### Changed\n\n"):
            result = postprocess_text(table + boundary + long_prose + "\n")
            assert table in result
            assert long_prose not in result
            assert " ".join(result.split()).endswith(long_prose.strip())

    def test_short_line_unchanged(self) -> None:
        line = "- Short line `abc1234`"
        assert _reflow_line(line, max_width=160) == line

    def test_wraps_plain_text(self) -> None:
        line = "  " + "word " * 40
        result = _reflow_line(line.rstrip(), max_width=80)
        for part in result.split("\n"):
            assert len(part) <= 80

    def test_preserves_markdown_link(self) -> None:
        link = "[#235](https://github.com/example/consumer/pull/235)"
        line = f"- Description text here {link}"
        result = _reflow_line(line, max_width=40)
        assert any((link in part for part in result.split("\n")))

    @pytest.mark.parametrize("token", ["[API](https://example.com),", "`is_valid()`,"])
    def test_preserves_punctuation_attached_to_atomic_markdown(self, token: str) -> None:
        line = f"- Read {token} then continue with enough text to force the line to wrap"
        result = _reflow_line(line, max_width=40)
        assert token in result
        assert token.replace(",", " ,") not in result

    def test_preserves_code_span(self) -> None:
        span = "`orientation_from_matrix()`"
        line = f"  Use {span} for exact sign classification on finite inputs and more text padding"
        result = _reflow_line(line, max_width=60)
        assert any((span in part for part in result.split("\n")))

    def test_list_item_continuation_indent(self) -> None:
        line = "- " + "word " * 40
        result = _reflow_line(line.rstrip(), max_width=80)
        parts = result.split("\n")
        assert parts[0].startswith("- ")
        for cont in parts[1:]:
            assert cont.startswith("  ")

    def test_star_list_item(self) -> None:
        line = "* " + "word " * 40
        result = _reflow_line(line.rstrip(), max_width=80)
        parts = result.split("\n")
        assert parts[0].startswith("* ")
        for cont in parts[1:]:
            assert cont.startswith("  ")

    def test_indented_body_text(self) -> None:
        line = "  " + "word " * 40
        result = _reflow_line(line.rstrip(), max_width=80)
        parts = result.split("\n")
        for part in parts:
            assert part.startswith("  ")

    def test_single_long_token_kept(self) -> None:
        url = "https://github.com/example/consumer/commit/" + "a" * 40
        line = f"- See [{url}]({url})"
        result = _reflow_line(line, max_width=80)
        assert url in result

    def test_commit_link_with_backticks(self) -> None:
        link = "[`a62437f`](https://github.com/example/consumer/commit/a62437f25c27259f145d3c193ce149ee14b421c7)"
        pr1 = "[#235](https://github.com/example/consumer/pull/235)"
        pr2 = "[#236](https://github.com/example/consumer/pull/236)"
        line = f"- Use exact arithmetic for orientation predicates {pr1} {pr2} {link}"
        result = _reflow_line(line, max_width=160)
        parts = result.split("\n")
        for cont in parts[1:]:
            assert cont.startswith("  ")
        assert link in result

    def test_preserves_link_with_balanced_destination_parentheses(self) -> None:
        link = "[API](https://example.com/search(function(arg(nested))))"
        line = f"- Read the detailed publication API notes before continuing with the release process {link}"
        result = _reflow_line(line, max_width=60)
        assert link in result

    def test_preserves_multi_backtick_code_span(self) -> None:
        span = "``expected_call(`inner`, value)``"
        line = f"- Use {span} when documenting the generated command and all of its arguments"
        result = _reflow_line(line, max_width=45)
        assert span in result


class TestCompactEntry:
    def test_strips_commit_hash_link(self) -> None:
        line = f"- Some feature {_commit()}"
        assert _compact_entry(line) == "- Some feature"

    def test_strips_breaking_prefix(self) -> None:
        line = f"- [**breaking**] Some change {_commit()}"
        assert _compact_entry(line, strip_breaking=True) == "- Some change"

    def test_preserves_pr_links(self) -> None:
        line = f"- Feature {_pr(42)} {_commit()}"
        assert _compact_entry(line) == f"- Feature {_pr(42)}"

    def test_keeps_breaking_when_not_stripped(self) -> None:
        line = f"- [**breaking**] Change {_commit()}"
        assert _compact_entry(line) == "- [**breaking**] Change"


class TestMaxPrNumber:
    def test_single_pr(self) -> None:
        assert _max_pr_number(f"- Feature {_pr(42)}") == 42

    def test_multiple_prs(self) -> None:
        assert _max_pr_number(f"- Feature {_pr(10)} {_pr(99)}") == 99

    def test_no_prs(self) -> None:
        assert _max_pr_number("- Plain entry") == 0


class TestSummarySections:
    @staticmethod
    def _changelog(entries: str) -> str:
        """
        Create a sample changelog file containing a header, a 1.0.0 release section dated
        2026-01-01, and an "Added" subsection populated with the provided entries.

        Parameters:
            entries (str): Markdown content to place under the "Added" subsection (should include any list markers or paragraphs).

        Returns:
            str: The full changelog content as a string.
        """
        return f"# Changelog\n\n## [1.0.0] - 2026-01-01\n\n### Added\n\n{entries}\n"

    def test_injects_pr_summary(self) -> None:
        content = self._changelog(f"- Feature A {_pr(10)} {_commit()}\n- Plain commit {_commit('def5678', 'def5678deadbeef')}")
        result = _inject_summary_sections(content)
        summary_block = _merged_pr_summary_block(result)
        assert "### Merged Pull Requests" in summary_block
        assert f"- Feature A {_pr(10)}" in summary_block
        assert "- Plain commit" not in summary_block
        plain_lines = [ln for ln in result.split("\n") if ln.startswith("- Plain commit")]
        assert len(plain_lines) == 1

    def test_injects_breaking_summary(self) -> None:
        content = self._changelog(f"- [**breaking**] Big change {_pr(5)} {_commit()}")
        result = _inject_summary_sections(content)
        assert "### ⚠️ Breaking Changes" in result
        assert "### Merged Pull Requests" in result
        assert result.index("### ⚠️ Breaking Changes") < result.index("### Merged Pull Requests")

    def test_injects_breaking_summary_from_marker_variants(self) -> None:
        content = self._changelog(f"- **BREAKING** Big change {_pr(5)} {_commit()}")
        result = _inject_summary_sections(content)
        assert "### ⚠️ Breaking Changes" in result
        assert f"- Big change {_pr(5)}" in result

    def test_injects_summary_from_star_bullets(self) -> None:
        content = self._changelog(f"* [**breaking**] Star change {_pr(7)} {_commit()}")
        result = _inject_summary_sections(content)
        assert "### ⚠️ Breaking Changes" in result
        assert "### Merged Pull Requests" in result
        assert f"* Star change {_pr(7)}" in result

    def test_pr_sorted_descending(self) -> None:
        """
        Verifies that PRs in the injected "Merged Pull Requests" summary are sorted in descending order by PR number.

        Constructs a changelog with three entries containing PR links and confirms the summary lists them in order: highest PR number first.
        """
        content = self._changelog(
            f"- First {_pr(5)} {_commit('aaa1111', 'aaa1111deadbeef')}\n- Second {_pr(20)} {_commit('bbb2222', 'bbb2222deadbeef')}\n- Third {_pr(10)} {_commit('ccc3333', 'ccc3333deadbeef')}"
        )
        result = _inject_summary_sections(content)
        lines = result.split("\n")
        pr_idx = next((i for i, ln in enumerate(lines) if "### Merged Pull Requests" in ln))
        pr_lines = [ln for ln in lines[pr_idx + 1 :] if ln.startswith("- ")][:3]
        assert "#20" in pr_lines[0]
        assert "#10" in pr_lines[1]
        assert "#5" in pr_lines[2]

    def test_no_summary_without_prs(self) -> None:
        content = self._changelog(f"- Plain commit {_commit()}")
        result = _inject_summary_sections(content)
        assert "### Merged Pull Requests" not in result

    def test_idempotent(self) -> None:
        content = self._changelog(f"- Feature {_pr(10)} {_commit()}")
        first = _inject_summary_sections(content)
        second = _inject_summary_sections(first)
        assert first == second

    def test_idempotent_breaking_only(self) -> None:
        """Breaking-only sections (no PR links) must not be double-injected."""
        content = self._changelog(f"- [**breaking**] Remove old API {_commit()}")
        first = _inject_summary_sections(content)
        assert "### ⚠️ Breaking Changes" in first
        assert "### Merged Pull Requests" not in first
        second = _inject_summary_sections(first)
        assert first == second

    def test_ignores_indented_sub_items(self) -> None:
        content = self._changelog(f"- Feature {_commit()}\n  - Sub-item {_pr(99)}")
        result = _inject_summary_sections(content)
        assert "### Merged Pull Requests" not in result

    def test_multiple_pr_links_preserved(self) -> None:
        content = self._changelog(f"- Feature {_pr(10)} {_pr(20)} {_commit()}")
        result = _inject_summary_sections(content)
        summary_block = _merged_pr_summary_block(result)
        assert f"- Feature {_pr(10)} {_pr(20)}" in summary_block

    def test_duplicate_summary_entries_are_collapsed(self) -> None:
        entry = f"- Feature A {_pr(10)} {_commit()}"
        content = self._changelog(f"{entry}\n{entry}")
        result = _inject_summary_sections(content)
        summary_block = _merged_pr_summary_block(result)
        assert summary_block.count(f"- Feature A {_pr(10)}") == 1

    def test_existing_breaking_description_does_not_block_or_pollute_pr_summary(self) -> None:
        description = f"- Require a new runtime; migration guide {_pr(99)}.\n\n  Keep explicit conversions."
        content = f"# Changelog\n\n## [1.0.0]\n\n### ⚠️ Breaking Changes\n\n{description}\n\n### Changed\n\n- [**breaking**] Update API {_pr(5)} {_commit()}\n"
        result = postprocess_text(content)
        assert description in result
        assert f"- Update API {_pr(5)}" in _merged_pr_summary_block(result)
        assert _pr(99) not in _merged_pr_summary_block(result)
        assert result.index("### ⚠️ Breaking Changes") < result.index("### Merged Pull Requests") < result.index("### Changed")
        assert postprocess_text(result) == result

    def test_existing_pr_summary_does_not_block_missing_breaking_summary(self) -> None:
        content = (
            f"# Changelog\n\n## [1.0.0]\n\n### Merged Pull Requests\n\n- Update API {_pr(5)}\n\n"
            f"### Changed\n\n- [**breaking**] Update API {_pr(5)} {_commit()}\n"
        )
        result = _inject_summary_sections(content)
        assert result.count("### Merged Pull Requests") == 1
        assert result.count("### ⚠️ Breaking Changes") == 1
        assert result.index("### ⚠️ Breaking Changes") < result.index("### Merged Pull Requests")
        assert _inject_summary_sections(result) == result


class TestListMarkerNormalization:
    def test_star_to_dash_at_column_zero(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text("* item one\n* item two\n", encoding="utf-8", newline="\n")
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert "* item" not in result
        assert "- item one" in result
        assert "- item two" in result

    def test_star_to_dash_indented(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text("- parent item\n  * sub-item\n", encoding="utf-8", newline="\n")
        postprocess(f)
        assert "  - sub-item" in f.read_text(encoding="utf-8")

    def test_star_in_bold_not_changed(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text("Some **bold** text\n", encoding="utf-8", newline="\n")
        postprocess(f)
        assert "**bold**" in f.read_text(encoding="utf-8")

    def test_star_inside_code_block_not_changed(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text("```text\n* keep me\n```\n", encoding="utf-8", newline="\n")
        postprocess(f)
        assert "* keep me" in f.read_text(encoding="utf-8")


class TestBlankLineBeforeList:
    @pytest.mark.parametrize(
        ("original", "expected"),
        [
            pytest.param("Some prose.\n- list item\n", "Some prose.\n\n- list item\n", id="after-prose"),
            pytest.param("Some prose.\n\n- list item\n", "Some prose.\n\n- list item\n", id="existing-blank"),
            pytest.param("- one\n- two\n", "- one\n- two\n", id="consecutive-items"),
            pytest.param("### Added\n- item\n", "### Added\n\n- item\n", id="after-heading"),
        ],
    )
    def test_list_spacing(self, tmp_path: Path, original: str, expected: str) -> None:
        changelog = tmp_path / "CHANGELOG.md"
        changelog.write_text(original, encoding="utf-8", newline="\n")
        postprocess(changelog)
        assert changelog.read_text(encoding="utf-8") == expected


class TestIndentedHeadingNormalization:
    @pytest.mark.parametrize(
        ("line", "expected"),
        [
            ("  ## Correctness Fixes", "#### Correctness Fixes"),
            ("  ### API Design ###", "#### API Design"),
            ("### Added", "### Added"),
            ("  **Title**", "  **Title**"),
        ],
    )
    def test_indented_heading(self, line: str, expected: str) -> None:
        result = postprocess_text(line)
        assert result == f"{expected}\n"
        assert postprocess_text(result) == result

    @pytest.mark.parametrize(
        ("heading", "expected"),
        [
            ("## Duplicate Item Handling", "#### Duplicate Item Handling"),
            ("### Fixed", "### Fixed"),
            ("### Fixed ###", "### Fixed ###"),
            ("## Archives", "## Archives"),
            ("## [Notes]", "#### [Notes]"),
            ("## [1.2.3 Notes]", "#### [1.2.3 Notes]"),
            ("## [v1.2.3] - 2026-05-22", "## [v1.2.3] - 2026-05-22"),
            ("## [1.2.3-rc.1+build.7]", "## [1.2.3-rc.1+build.7]"),
            ("### Fixed: Add rollback", "#### Fixed: Add rollback"),
        ],
    )
    def test_archive_heading_with_and_without_parent(self, heading: str, expected: str) -> None:
        assert normalize_entry_headings_text(heading) == expected
        assert normalize_entry_headings_text(f"- Parent entry\n\n{heading}") == f"- Parent entry\n\n{expected}"

    def test_full_pipeline_normalizes_commit_body_headings(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text(
            "# Changelog\n\n## [1.0.0]\n\n### Performance\n\n- perf: improve Hilbert curve correctness\n\n  ## Correctness Fixes\n\n  - Add debug_assert guards\n\n  ## API Design\n\n  - Add HilbertError enum\n",
            encoding="utf-8",
            newline="\n",
        )
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert "  ## Correctness Fixes" not in result
        assert "  ## API Design" not in result
        assert "#### Correctness Fixes" in result
        assert "#### API Design" in result
        assert "### Performance" in result

    def test_full_pipeline_normalizes_unindented_commit_body_headings(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text(
            f"# Changelog\n\n## [1.0.0]\n\n### Fixed\n\n- Handle invalid inputs [#116](https://github.com/example/consumer/pull/116)\n  {_commit()}\n\n## Duplicate Item Handling\n\n  - Add duplicate item detection\n\n### Fixed: Add rollback on cell creation failure\n\n  Add rollback mechanisms when cell creation fails.\n",
            encoding="utf-8",
            newline="\n",
        )
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert "\n## Duplicate Item Handling" not in result
        assert "\n### Fixed: Add rollback on cell creation failure" not in result
        assert "#### Duplicate Item Handling" in result
        assert "#### Fixed: Add rollback on cell creation failure" in result
        assert "### Fixed" in result

    def test_full_pipeline_code_spans_wildcard_identifiers_in_headings(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text(
            "# Changelog\n\n## [1.0.0]\n\n### Documentation\n\n- Rename bounding-box helpers\n\n### Documentation: Rename saturating_* helpers to bbox_* and clarify float semantics\n",
            encoding="utf-8",
            newline="\n",
        )
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert "#### Documentation: Rename `saturating_*` helpers to `bbox_*` and clarify float semantics" in result

    def test_full_pipeline_code_spans_wildcard_api_names_in_prose(self) -> None:
        content = "# Changelog\n\n## [1.0.0]\n\n### Changed\n\n- Remove the legacy ExampleCollection::try_new* and try_with_* batch constructors.\n- Tolerate NFS .nfs* lock files.\n- Preserve [**breaking**], *emphasis*, and existing `already_*` markup.\n"
        result = postprocess_text(content)
        assert "Remove the legacy `ExampleCollection::try_new*` and `try_with_*` batch constructors." in result
        assert "Tolerate NFS `.nfs*` lock files." in result
        assert "Preserve [**breaking**], *emphasis*, and existing `already_*` markup." in result

    def test_full_pipeline_preserves_matching_run_code_spans(self) -> None:
        content = "# Changelog\n\n## [1.0.0]\n\n### Changed\n\n- Preserve ``foo`bar*`` and ``foo`bar*`baz`` while wrapping qux*.\n"
        result = postprocess_text(content)
        assert "Preserve ``foo`bar*`` and ``foo`bar*`baz`` while wrapping `qux*`." in result

    def test_full_pipeline_preserves_wildcard_like_emphasis(self) -> None:
        content = "# Changelog\n\n## [1.0.0]\n\n### Changed\n\n- Preserve *foo/bar* and *foo bar* while wrapping foo/bar* and qux*.\n"
        result = postprocess_text(content)
        assert "Preserve *foo/bar* and *foo bar* while wrapping `foo/bar*` and `qux*`." in result

    def test_full_pipeline_normalizes_indented_bold_entry_headings(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text(
            "# Changelog\n\n## [1.0.0]\n\n### Performance\n\n- Improve duplicate handling\n\n  **Performance Optimization**\n\n  - First set of changes\n\n  **Performance Optimization**\n\n  - Additional changes\n",
            encoding="utf-8",
            newline="\n",
        )
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert "  **Performance Optimization**" not in result
        assert result.count("- **Performance Optimization**") == 2
        assert "- **Performance Optimization**\n\n  - First set of changes" in result
        assert "- **Performance Optimization**\n\n  - Additional changes" in result

    def test_existing_archive_normalization_preserves_fenced_headings(self) -> None:
        text = "# Changelog - 0.5.x\n\n## [0.5.3] - 2025-10-31\n\n### Fixed\n\n```markdown\n## Example Heading\n### Fixed: Example\n```\n\n## Duplicate Item Handling\n"
        result = normalize_entry_headings_text(text)
        assert "```markdown\n## Example Heading\n### Fixed: Example\n```" in result
        assert "#### Duplicate Item Handling" in result

    def test_existing_archive_normalization_preserves_tilde_fenced_headings(self) -> None:
        text = "# Changelog - 0.5.x\n\n~~~markdown\n## Example Heading\n~~~\n\n## Duplicate Item Handling\n"
        result = normalize_entry_headings_text(text)
        assert "~~~markdown\n## Example Heading\n~~~" in result
        assert "#### Duplicate Item Handling" in result


class TestSquashHeadingNormalization:
    @pytest.mark.parametrize("summary", ["fix: Improve benchmark output", "[**breaking**] feat!: Remove old API", ""])
    def test_linked_entry_starts_a_body(self, summary: str) -> None:
        line = f"- {summary} {_pr(42)} {_commit()}"
        result = postprocess_text(f"# Changelog\n\n## [1.0.0]\n\n### Fixed\n\n{line}\n\n  **Detail heading**\n\n  - Detail body\n")
        assert _pr(42) in result and _commit() in result
        assert "\n#### Detail heading\n\n- Detail body\n" in result

    def test_squash_heading_parts_maps_kind_to_changelog_label(self) -> None:
        assert _squash_heading_parts("  - perf(core): speed up predicates") == ("  ", "perf(core)", "speed up predicates")

    def test_squash_heading_parts_ignores_commit_entries(self) -> None:
        assert _squash_heading_parts(f"- fix: actual commit {_commit()}") is None

    def test_conventional_squash_heading_becomes_bold_prose(self) -> None:
        assert _normalize_squash_heading("- fix: close the 4D retry collapse") == "#### fix: close the 4D retry collapse"

    def test_changed_squash_heading_preserves_wording(self) -> None:
        assert _normalize_squash_heading("- Changed: harden flip diagnostics") == "#### Changed: harden flip diagnostics"

    def test_commit_entry_is_preserved(self) -> None:
        line = f"- fix: actual commit {_commit()}"
        assert _normalize_squash_heading(line) == line

    def test_isolated_body_heading_requires_blank_neighbors(self) -> None:
        lines = ["- Parent entry", "", "- fix: child heading", "", "  - detail"]
        assert _is_isolated_body_heading(lines, 2)
        assert not _is_isolated_body_heading(lines, 4)

    def test_full_pipeline_preserves_repeated_squash_heading(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text(
            f"# Changelog\n\n## [1.0.0]\n\n### Added\n\n- Instrument large-scale 4D debugging {_commit('3af976e', '3af976ec2f7c33d49803b24ab8f1a7da598fea0b')}\n\n* feat: instrument large-scale 4D debugging\n\n  - Thread cavity-touched cells through insertion.\n\n* fix: close the 4D bulk repair retry collapse\n\n  - Raise the D>=4 per-insertion repair budget.\n",
            encoding="utf-8",
            newline="\n",
        )
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert "#### feat: instrument large-scale 4D debugging" in result
        assert "#### fix: close the 4D bulk repair retry collapse" in result
        assert "\n\n- Thread cavity-touched cells through insertion.\n" in result

    def test_repeated_subsections_keep_child_content_and_stop_at_wrapped_commits(self) -> None:
        wrapped = f"- Long release title\n  continued here\n  with final words {_commit()}"
        source = (
            "# Changelog\n\n## [Unreleased]\n\n### Added\n\n#### Verify\n\n##### Linux\n\nCheck the wheel.\n\n"
            "###### Source\n\n- Check the sdist.\n\n#### Verify\n\n- Then publish.\n\n" + wrapped + "\n"
        )
        result = postprocess_text(source)
        assert "- **Verify**\n\n  - **Linux**\n\n    Check the wheel.\n\n    - **Source**\n\n      - Check the sdist." in result
        assert f"- **Verify**\n\n  - Then publish.\n\n---\n\n{wrapped}\n" in result
        assert postprocess_text(result) == result

    def test_multiline_fragment_reference_preserves_navigable_headings(self) -> None:
        source = "# Changelog\n\n## [1.0.0]\n\n### Added\n\n[Jump][jump]\n\n#### Details\n\nFirst.\n\n#### Details\n\nSecond.\n\n[jump]:\n  #details\n"
        result = postprocess_text(source)
        assert "#### Details\n" in result
        assert "#### Details (1)\n" in result
        assert "[Jump][jump]" in result and "[jump]:\n  #details" in result
        assert postprocess_text(result) == result

    def test_repeated_subsection_keeps_prose_after_local_definitions_and_preserves_footer(self) -> None:
        source = (
            "# Changelog\n\n## [Unreleased]\n\n### Added\n\n#### Verify\n\nSee the [guide].\n\n"
            "[guide]: https://example.org/guide\n\nRead it before installing.\n\n"
            "#### Verify\n\nUse the [reference].\n\n[reference]: https://example.org/reference\n"
        )
        result = postprocess_text(source)
        assert "  See the [guide].\n\n  [guide]: https://example.org/guide\n\n  Read it before installing." in result
        assert result.endswith("- **Verify**\n\n  Use the [reference].\n\n[reference]: https://example.org/reference\n")
        assert postprocess_text(result) == result

    def test_full_pipeline_resets_parent_summary_at_version_heading(self, tmp_path: Path) -> None:
        """Version headings reset duplicate-squash tracking between releases."""
        f = tmp_path / "CHANGELOG.md"
        f.write_text(
            f"# Changelog\n\n## [1.0.0]\n\n### Added\n\n- Repeatable summary {_commit()}\n\n## [0.9.0]\n\n- fixed: repeatable summary\n\n  - Preserve this historical squash-body heading.\n",
            encoding="utf-8",
            newline="\n",
        )
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert "#### fixed: repeatable summary" in result
        assert "\n\n- Preserve this historical squash-body heading.\n" in result

    def test_full_pipeline_preserves_non_isolated_conventional_bullets(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text(
            f"# Changelog\n\n## [1.0.0]\n\n### Documentation\n\n- Update workflow docs {_commit()}\n\n  - Added: `just help-workflows` references throughout\n  - Expanded: Testing commands\n",
            encoding="utf-8",
            newline="\n",
        )
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert "  - Added: `just help-workflows` references throughout" in result
        assert "#### Added: `just help-workflows`" not in result
        assert "**Added: `just help-workflows`" not in result

    def test_full_pipeline_deindents_children_after_squash_heading(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Added\n\n- Identity-based item sorting {_pr(272)} {_commit('a125d98', 'a125d98deadbeef')}\n\n  - feat: Canonical item ordering details {_pr(266)}\n\n    - Add canonical_items module with sorted_items helpers\n"
        result = postprocess_text(content)
        assert f"#### feat: Canonical item ordering details {_pr(266)}" in result
        assert "\n\n- Add canonical_items module with sorted_items helpers\n" in result
        assert "\n    - Add canonical_items module" not in result

    def test_full_pipeline_keeps_squash_body_in_parent_section(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Maintenance\n\n- Replace Node markdown tooling with rumdl {_pr(394)} {_commit('5654d14', '5654d14deadbeef')}\n\n  * fix(tooling): align markdown lint policy\n\n    - Scope Codacy markdownlint to active Markdown docs.\n\n  * docs: refresh release guidance\n\n    - Document the changelog workflow.\n"
        result = postprocess_text(content)
        assert f"- Align markdown lint policy {_commit('5654d14', '5654d14deadbeef')}" not in result
        assert "\n\n- Scope Codacy markdownlint to active Markdown docs.\n" in result
        assert f"- Refresh release guidance {_commit('5654d14', '5654d14deadbeef')}" not in result
        assert "- Replace Node markdown tooling with rumdl" in result
        assert "#### fix(tooling): align markdown lint policy" in result
        assert "#### docs: refresh release guidance" in result

    def test_full_pipeline_keeps_squash_body_in_non_maintenance_section(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Changed\n\n- Refine insertion behavior {_commit('a6ec3fa', 'a6ec3fadeadbeef')}\n\n  * fix: add rollback on cell creation failure\n\n    - Keep failed insertions atomic.\n"
        result = postprocess_text(content)
        assert f"- Add rollback on cell creation failure {_commit('a6ec3fa', 'a6ec3fadeadbeef')}" not in result
        assert "#### fix: add rollback on cell creation failure" in result
        assert "\n\n- Keep failed insertions atomic.\n" in result

    def test_full_pipeline_stops_squash_children_at_star_top_level_entries(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Maintenance\n\n- Refresh tooling {_commit('1111111', '1111111deadbeef')}\n\n  * fix: align markdown lint policy\n\n    - Scope linting to active docs.\n\n* Bump helper tools {_commit('2222222', '2222222deadbeef')}\n\n  - Keep dependency updates as a separate generated entry.\n"
        result = postprocess_text(content)
        assert result.count("Bump helper tools") == 1
        assert "#### fix: align markdown lint policy" in result
        assert result.index("#### fix: align markdown lint policy") < result.index("- Bump helper tools")

    def test_full_pipeline_stops_squash_children_at_unicode_top_level_entries(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Maintenance\n\n- Refresh tooling {_commit('1111111', '1111111deadbeef')}\n\n  * docs: refresh release guidance\n\n    - Document the changelog workflow.\n\n• Update helper docs {_commit('3333333', '3333333deadbeef')}\n\n  - Keep the unicode-list entry separate.\n"
        result = postprocess_text(content)
        assert result.count("Update helper docs") == 1
        assert "#### docs: refresh release guidance" in result
        assert result.index("#### docs: refresh release guidance") < result.index("- Update helper docs")

    def test_full_pipeline_keeps_dependencies_heading_as_category_boundary(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Fixed\n\n- Fix parser boundaries {_commit('4444444', '4444444deadbeef')}\n\n### Dependencies\n\n- Bump helper crate {_commit('5555555', '5555555deadbeef')}\n"
        result = postprocess_text(content)
        assert "\n### Dependencies\n" in result
        assert "\n#### Dependencies\n" not in result

    def test_full_pipeline_does_not_mirror_duplicate_parent_heading(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Added\n\n- Instrument large-scale debugging {_commit('3af976e', '3af976edeadbeef')}\n\n  * feat: instrument large-scale debugging\n\n    - Keep this detail under the parent entry.\n"
        result = postprocess_text(content)
        assert result.count("- Instrument large-scale debugging") == 1
        assert "#### feat: instrument large-scale debugging" in result
        assert "\n\n- Keep this detail under the parent entry.\n" in result

    def test_full_pipeline_preserves_consumer_feature_names(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Fixed\n\n- Gate diagnostics behind test-debug {_commit('5d8a9ff', '5d8a9ffdeadbeef')}\n\n  - Replace profile-based public diagnostic exports with the documented test-debug feature.\n"
        result = postprocess_text(content)
        assert "Gate diagnostics behind test-debug" in result
        assert "documented test-debug feature" in result

    def test_feature_names_in_prose_code_spans_and_links_remain_distinct(self) -> None:
        content = (
            "# Changelog\n\n## [1.0.0]\n\n### Fixed\n\n"
            "- Preserve `test-debug` and [test-debug](docs/test-debug.md).\n\n"
            "- Preserve `diagnostics` and [diagnostics](docs/diagnostics.md).\n"
        )
        result = postprocess_text(content)
        assert "- Preserve `test-debug` and [test-debug](docs/test-debug.md)." in result
        assert "- Preserve `diagnostics` and [diagnostics](docs/diagnostics.md)." in result
        assert postprocess_text(result) == result

    def test_full_pipeline_preserves_contextual_squash_body_entry(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Changed\n\n- Avoid panic in stack-matrix dispatch {_commit('3ac8b11', '3ac8b11deadbeef')}\n\n  - Add StackMatrixDispatchError.\n\n### Performance\n\n- Migrate geometry predicates to consumer {_commit('3ac8b11', '3ac8b11deadbeef')}\n\n#### Fixed: Avoid panic in stack-matrix dispatch\n\n- Add StackMatrixDispatchError.\n"
        result = postprocess_text(content)
        assert result.count("Avoid panic in stack-matrix dispatch") == 2
        assert "#### Fixed: Avoid panic in stack-matrix dispatch" in result
        assert "### Changed\n\n### Performance" not in result

    def test_full_pipeline_keeps_distinct_entries_with_same_title(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Fixed\n\n- Clarify diagnostics {_commit('aaaaaaa', 'aaaaaaadeadbeef')}\n\n  - Keep the public docs wording.\n\n### Maintenance\n\n- Refresh release notes {_commit('aaaaaaa', 'aaaaaaadeadbeef')}\n\n#### Fixed: Clarify diagnostics\n\n- Keep the internal test comments aligned.\n"
        result = postprocess_text(content)
        assert result.count("Clarify diagnostics") == 2
        assert "Keep the public docs wording." in result
        assert "Keep the internal test comments aligned." in result

    def test_full_pipeline_preserves_authored_followup_suffix(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Changed\n\n- Improve insertion errors {_commit('a6ec3fa', 'a6ec3fadeadbeef')}\n\n#### Early Exit for Empty Input\n\n- Return a clear empty-handle error.\n\n### Fixed\n\n- Handle degenerate insertion {_commit('a6ec3fa', 'a6ec3fadeadbeef')}\n\n#### Changed: Improve insertion errors\n\n#### Early Exit for Empty Input - Follow-up\n\n- Return a clear empty-handle error.\n"
        result = postprocess_text(content)
        assert "- Improve insertion errors" in result
        assert "#### Early Exit for Empty Input - Follow-up" in result
        assert "#### Early Exit for Empty Input" in result

    def test_full_pipeline_preserves_distinct_followup_heading_without_duplicate_removal(self) -> None:
        content = f"# Changelog\n\n## [1.0.0]\n\n### Documentation\n\n- Refresh release notes {_commit('bbbbbbb', 'bbbbbbbdeadbeef')}\n\n#### Migration Guide - Follow-up\n\n- Clarify the manual release checklist.\n"
        result = postprocess_text(content)
        assert "#### Migration Guide - Follow-up" in result

    def test_full_pipeline_preserves_nested_contextual_excerpt(self) -> None:
        content = f"# Changelog\n\n## [0.6.0]\n\n### Changed\n\n- Reduce duplication and clarify tolerance/degeneracy docs {_commit('3ac8b11', '3ac8b11deadbeef')}\n\n  - Compute adaptive tolerance before consuming matrices for determinant evaluation.\n  - Clarify CoordinateConversionError::ConversionFailed coordinate_index semantics.\n\n### Fixed\n\n- Avoid panic in stack-matrix dispatch {_commit('3ac8b11', '3ac8b11deadbeef')}\n\n  - Add StackMatrixDispatchError (UnsupportedDim/La) and try_with_consumer_matrix! helper.\n  - Switch predicate/utility call sites to fallible dispatch.\n\n### Performance\n\n- Migrate geometry predicates to consumer {_commit('3ac8b11', '3ac8b11deadbeef')}\n\n  - Replace nalgebra-backed dynamic matrices with consumer fixed-size matrices.\n\n#### Fixed: Avoid panic in stack-matrix dispatch\n\n- Add StackMatrixDispatchError (UnsupportedDim/La) and try_with_consumer_matrix! helper.\n- Switch predicate/utility call sites to fallible dispatch.\n\n#### Changed: Reduce duplication and clarify tolerance/degeneracy docs\n\n- Compute adaptive tolerance before consuming matrices for determinant evaluation.\n- Clarify CoordinateConversionError::ConversionFailed coordinate_index semantics.\n"
        result = postprocess_text(content)
        assert result.count("Avoid panic in stack-matrix dispatch") == 2
        assert result.count("Reduce duplication and clarify tolerance/degeneracy docs") == 2
        assert "#### Fixed: Avoid panic in stack-matrix dispatch" in result
        assert "#### Changed: Reduce duplication and clarify tolerance/degeneracy docs" in result
        assert "\n### Changed\n" in result
        assert "\n### Fixed\n" in result


class TestCodeBlockLanguage:
    def test_process_code_fence_opens_and_tags_bare_fence(self) -> None:
        result: list[str] = []
        handled, active_fence = _process_code_fence("```", result, active_fence=None, next_line="let x = 1;")
        assert handled
        assert active_fence == _CodeFence(delimiter="`", length=3)
        assert result == ["```text"]

    def test_process_code_fence_closes_existing_block(self) -> None:
        result: list[str] = []
        handled, active_fence = _process_code_fence("```", result, active_fence=_CodeFence(delimiter="`", length=3), next_line=None)
        assert handled
        assert active_fence is None
        assert result == ["```"]

    def test_process_code_fence_adds_blank_after_closing_fence(self) -> None:
        result: list[str] = []
        handled, active_fence = _process_code_fence("```", result, active_fence=_CodeFence(delimiter="`", length=3), next_line="following prose")
        assert handled
        assert active_fence is None
        assert result == ["```", ""]

    def test_process_code_fence_ignores_regular_line(self) -> None:
        result: list[str] = []
        handled, active_fence = _process_code_fence("regular text", result, active_fence=None, next_line=None)
        assert not handled
        assert active_fence is None
        assert result == []

    def test_tilde_fence_is_supported_and_tagged(self) -> None:
        result: list[str] = []
        handled, active_fence = _process_code_fence("~~~~", result, active_fence=None, next_line="code")
        assert handled
        assert active_fence == _CodeFence(delimiter="~", length=4)
        assert result == ["~~~~text"]

    def test_shorter_or_different_delimiter_does_not_close_fence(self) -> None:
        active = _CodeFence(delimiter="`", length=4)
        handled_short, still_active = _process_code_fence("```", [], active_fence=active, next_line=None)
        handled_tilde, still_active = _process_code_fence("~~~~", [], active_fence=still_active, next_line=None)
        handled_close, closed = _process_code_fence("`````", [], active_fence=still_active, next_line=None)
        assert not handled_short
        assert not handled_tilde
        assert still_active == active
        assert handled_close
        assert closed is None

    def test_adds_language_to_bare_fence(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text("  ```\n  let x = 1;\n  ```\n", encoding="utf-8", newline="\n")
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert "```text" in result

    def test_preserves_existing_language(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text("```rust\nlet x = 1;\n```\n", encoding="utf-8", newline="\n")
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert "```rust" in result
        assert "```text" not in result

    def test_no_reflow_inside_code_block(self, tmp_path: Path) -> None:
        long_code = "  let very_long = " + "a" * 200 + ";"
        f = tmp_path / "CHANGELOG.md"
        f.write_text(f"```rust\n{long_code}\n```\n", encoding="utf-8", newline="\n")
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert long_code in result

    @pytest.mark.parametrize(
        "prefix",
        [
            pytest.param("# Changelog\n\n## [1.0.0]\n\n### Fixed\n\n- Parent entry\n\n", id="with-release"),
            pytest.param("", id="without-release"),
        ],
    )
    def test_no_reflow_or_heading_rewrite_inside_tilde_block(self, tmp_path: Path, prefix: str) -> None:
        long_code = "## " + ("code " * 50).rstrip()
        f = tmp_path / "CHANGELOG.md"
        f.write_text(f"{prefix}~~~markdown\n{long_code}\n~~~\n## Outside\n", encoding="utf-8", newline="\n")
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert long_code in result
        assert "~~~markdown" in result
        assert "#### Outside" in result

    def test_adds_blank_after_code_block_before_prose(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text("```text\ncode\n```\nfollowing prose\n", encoding="utf-8", newline="\n")
        postprocess(f)
        assert f.read_text(encoding="utf-8") == "```text\ncode\n```\n\nfollowing prose\n"


class TestIntegration:
    def test_atomic_replace_preserves_file_mode(self, tmp_path: Path) -> None:
        changelog = tmp_path / "CHANGELOG.md"
        changelog.write_text("# Changelog\n\n* Original entry\n", encoding="utf-8", newline="\n")
        changelog.chmod(416)
        original_mode = stat.S_IMODE(changelog.stat().st_mode)
        if os.name != "nt":
            assert original_mode == 416
        postprocess(changelog)
        assert stat.S_IMODE(changelog.stat().st_mode) == original_mode

    def test_cli_reports_malformed_utf8_without_traceback(self, tmp_path: Path, capsys) -> None:
        changelog = tmp_path / "CHANGELOG.md"
        changelog.write_bytes(b"# Changelog\n\xff\n")
        status = main([str(changelog)])
        captured = capsys.readouterr()
        assert status == 1
        assert captured.out == ""
        assert captured.err.startswith(f"postprocess-changelog: error: {changelog}:")
        assert "utf-8" in captured.err
        assert "Traceback" not in captured.err

    @pytest.mark.parametrize("operation", ["read", "temporary-file", "chmod", "replace"])
    def test_cli_reports_filesystem_failures_without_traceback(self, operation: str, tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
        changelog = tmp_path / "CHANGELOG.md"
        original = "# Changelog\n\n* Original entry\n"
        changelog.write_bytes(original.encode("utf-8"))
        message = f"simulated {operation} failure"

        def fail_path_operation(*_args: object, **_kwargs: object) -> None:
            raise OSError(message)

        if operation == "read":
            monkeypatch.setattr(Path, "read_text", fail_path_operation)
        elif operation == "temporary-file":
            monkeypatch.setattr(files.os, "open", fail_path_operation)
        elif operation == "chmod":
            monkeypatch.setattr(Path, "chmod", fail_path_operation)
        else:
            monkeypatch.setattr(Path, "replace", fail_path_operation)
        status = main([str(changelog)])
        captured = capsys.readouterr()
        assert status == 1
        assert captured.out == ""
        assert captured.err == f"postprocess-changelog: error: {changelog}: {message}\n"
        assert "Traceback" not in captured.err
        assert changelog.read_bytes().decode("utf-8") == original
        assert list(tmp_path.glob(".CHANGELOG.md.*.tmp")) == []

    def test_full_changelog_reflow(self, tmp_path: Path) -> None:
        """Simulate a realistic changelog snippet with long lines."""
        long_entry = "- Use exact arithmetic [#235](https://github.com/example/consumer/pull/235) [#236](https://github.com/example/consumer/pull/236) [`a62437f`](https://github.com/example/consumer/commit/a62437f25c27259f145d3c193ce149ee14b421c7)"
        long_body = "  " + "word " * 40
        content = f"# Changelog\n\n## [0.7.2]\n\n### Added\n\n{long_entry}\n\n{long_body.rstrip()}\n\n"
        f = tmp_path / "CHANGELOG.md"
        f.write_text(content, encoding="utf-8", newline="\n")
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        for line in result.split("\n"):
            if line.strip():
                assert len(line) <= 160 or "](" in line or "http" in line, f"Line too long ({len(line)}): {line[:80]}..."

    def test_summary_sections_in_full_pipeline(self, tmp_path: Path) -> None:
        """Summary sections are injected and survive reflow."""
        entry = f"- Feature {_pr(42)} {_commit()}"
        content = f"# Changelog\n\n## [1.0.0] - 2026-01-01\n\n### Added\n\n{entry}\n"
        f = tmp_path / "CHANGELOG.md"
        f.write_text(content, encoding="utf-8", newline="\n")
        postprocess(f)
        result = f.read_text(encoding="utf-8")
        assert "### Merged Pull Requests" in result
        assert "### Added" in result
        assert result.index("### Merged Pull Requests") < result.index("### Added")

    def test_full_pipeline_is_idempotent(self) -> None:
        content = "# Changelog\n\n## [1.0.0] - 2026-01-01\n\n### Fixed\n\n- fixed: preserve the generated body\n\n  - Historical detail.\n"
        once = postprocess_text(content)
        assert "\n\n- Historical detail.\n" in once
        assert postprocess_text(once) == once


class TestListContinuationIndent:
    def test_normalizes_over_indented_top_level_continuation(self) -> None:
        lines = ["- Replace the old parser", "", "      A deterministic replacement parser."]
        result = _normalize_list_continuation_indent(lines[2], lines, 2)
        assert result == "  A deterministic replacement parser."

    def test_preserves_nested_list_continuation_indent(self) -> None:
        lines = ["- Parent item", "", "  - Nested item", "    continued nested prose"]
        result = _normalize_list_continuation_indent(lines[3], lines, 3)
        assert result == "    continued nested prose"

    def test_full_postprocess_normalizes_git_cliff_continuation(self) -> None:
        content = "# Changelog\n\n## [1.0.0] - 2026-01-01\n\n### Performance\n\n- Faster data parsing\n  [`d422b25`](https://github.com/example/consumer/commit/d422b251ca86a914522f80285964d4513bca1817)\n\n    parse_data: 16x faster\n"
        result = postprocess_text(content)
        assert "\n  parse_data: 16x faster\n" in result
        assert "\n    parse_data: 16x faster\n" not in result


class TestPostprocess:
    @pytest.mark.parametrize("trailing", ["   \n\n", "\t \r\n\r\n"])
    def test_strips_whitespace_only_trailing_lines_and_invalid_trailing_spaces(self, tmp_path: Path, trailing: str) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_bytes(f"# Changelog\n\n- Item  \n{trailing}".encode())
        postprocess(f)
        assert f.read_bytes() == b"# Changelog\n\n- Item\n"

    @pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])
    def test_output_uses_lf_even_with_windows_text_file_defaults(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, newline: str) -> None:
        changelog = tmp_path / "CHANGELOG.md"
        changelog.write_bytes(f"# Changelog{newline}{newline}- Item  {newline}  {newline}".encode())
        original_fdopen = os.fdopen

        def windows_fdopen(*args: Any, **kwargs: Any) -> Any:
            mode = args[1] if len(args) > 1 else kwargs.get("mode", "r")
            if "b" not in mode and kwargs.get("newline") is None:
                kwargs["newline"] = "\r\n"
            return original_fdopen(*args, **kwargs)

        monkeypatch.setattr(os, "fdopen", windows_fdopen)
        postprocess(changelog)
        assert changelog.read_bytes() == b"# Changelog\n\n- Item\n"
        assert tuple(tmp_path.iterdir()) == (changelog,)

    def test_wraps_generated_markdown_to_the_configured_limit(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        f.write_text(f"# Changelog\n\n- {'release note ' * 20}\n", encoding="utf-8", newline="\n")
        postprocess(f)
        assert max(map(len, f.read_text(encoding="utf-8").splitlines())) <= 160

    def test_preserves_original_if_atomic_replace_fails(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        original = "# Changelog\n\n- Existing entry\n\n"
        f.write_text(original, encoding="utf-8", newline="\n")
        with attribute(type(f), "replace", raises(OSError("injected replace failure"))), pytest.raises(OSError, match="injected replace failure"):
            postprocess(f)
        assert f.read_text(encoding="utf-8") == original
        assert tuple(tmp_path.iterdir()) == (f,)

    def test_preserves_original_if_markdown_formatting_fails(self, tmp_path: Path) -> None:
        f = tmp_path / "CHANGELOG.md"
        original = "# Changelog\n\n- Existing entry\n\n"
        f.write_text(original, encoding="utf-8", newline="\n")
        rules = tmp_path / "rumdl.toml"
        rules.write_text("[global]\nline-length = 160\n", newline="\n")
        failure = subprocess.CalledProcessError(1, ["rumdl"], stderr="unfixable Markdown")
        with (
            substitute("research_repo_tools.postprocess_changelog.run_safe_command", raises(failure)),
            pytest.raises(postprocess_changelog.MarkdownFormatError, match="unfixable Markdown"),
        ):
            postprocess(f, formatter=rules)
        assert f.read_text(encoding="utf-8") == original
        assert set(tmp_path.iterdir()) == {f, rules}

    def test_main_reports_atomic_replace_failure_without_traceback(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        changelog = tmp_path / "CHANGELOG.md"
        changelog.write_text("# Changelog\n", encoding="utf-8", newline="\n")
        with substitute("research_repo_tools.postprocess_changelog.postprocess", raises(OSError("injected replace failure"))):
            result = postprocess_changelog.main([str(changelog)])
        captured = capsys.readouterr()
        assert result == 1
        assert captured.out == ""
        assert captured.err == f"postprocess-changelog: error: {changelog}: injected replace failure\n"
        assert "Traceback" not in captured.err


def test_authored_squash_structure_survives_without_inferred_release_entries() -> None:
    content = (
        f"# Changelog\n\n## [1.0.0]\n\n### Maintenance\n\n- chore: finalize release workflow {_pr(42)} {_commit()}\n\n"
        "  * fix: temporary workaround\n\n    - Abandoned in the final implementation.\n\n"
        "  * feat: alternate approach\n\n    - Replaced after review; retain this historical context.\n\n"
        "  **Repeated title**\n\n  - First context.\n\n  **Repeated title**\n\n  - Second context.\n\n"
        "  ```markdown\n  * fix: literal example\n  ```\n\n"
        f"- Finalize the release workflow {_pr(43)} {_commit('bbbbbbb', 'bbbbbbbdeadbeef')}\n"
    )
    result = postprocess_text(content)
    assert "### Fixed" not in result and "### Added" not in result
    assert result.count("#### fix: temporary workaround") == 1
    assert result.count("#### feat: alternate approach") == 1
    assert result.count("- **Repeated title**") == 2
    assert "- **Repeated title**\n\n  - First context." in result
    assert "- **Repeated title**\n\n  - Second context." in result
    assert "  * fix: literal example" in result
    assert "Abandoned in the final implementation." in result
    assert "Replaced after review; retain this historical context." in result
    assert "### Merged Pull Requests" in result
    assert "- chore: finalize release workflow" in result and "- Finalize the release workflow" in result
    assert postprocess_text(result) == result
