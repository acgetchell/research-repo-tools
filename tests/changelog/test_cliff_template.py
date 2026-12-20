"""Render packaged release summaries with the real, read-only git-cliff CLI."""

import json
import shutil
from pathlib import Path

import pytest
from markdown_it import MarkdownIt

from research_repo_tools import changelog_issues
from research_repo_tools.changelog import template
from research_repo_tools.postprocess_changelog import postprocess_text
from research_repo_tools.process import run_git_command, run_safe_command
from tests.fixture_environment import git_base_environment

pytestmark = pytest.mark.skipif(shutil.which("git-cliff") is None, reason="external git-cliff is required for template rendering")


def render(tmp_path: Path, message: str, *, dependency_bodies: str = "concise", with_issue_links: bool = False) -> str:
    # An empty range reads the existing checkout; --with-commit only adds
    # messages to git-cliff's input and never creates Git objects or refs.
    root = Path(__file__).resolve().parents[2]
    if not (root / ".git").exists() or shutil.which("git") is None:
        pytest.skip("custom commit parsing requires an existing Git checkout")
    environment = git_base_environment()
    head = run_git_command(["--no-pager", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=root, env=environment, check=False)
    if head.returncode == 1:
        pytest.skip("custom commit parsing requires an existing HEAD")
    head.check_returncode()
    configuration = tmp_path / "cliff.toml"
    configuration.write_text(
        template("cliff.toml", owner="example", repository="consumer", dependency_bodies=dependency_bodies), encoding="utf-8", newline="\n"
    )
    arguments = ["--offline", "--no-exec", "--config", str(configuration)]
    arguments += ["--with-commit", message, "--with-commit", "fix: retain linked entry (#987)", "HEAD..HEAD"]
    if with_issue_links:
        # --with-commit has no Git objects. Supply identities for the real
        # parser's records so enrichment can match each body to its own note.
        releases = json.loads(run_safe_command("git-cliff", [*arguments, "--context"], cwd=root, env=environment).stdout)
        notes = {}
        for index, commit in enumerate(releases[0]["commits"], start=1):
            commit["id"] = f"{index:040x}"
            # git-cliff stores preprocessed text in raw_message. The generator
            # obtains the unmodified message separately from the Git object.
            links = changelog_issues._closing_links(message, "example/consumer") if not commit["conventional"] else []
            if links:
                notes[commit["id"]] = "  Closes " + ", ".join(links) + "."
        context = tmp_path / "context.json"
        context.write_text(json.dumps(releases), encoding="utf-8", newline="\n")
        raw = run_safe_command(
            "git-cliff", ["--offline", "--no-exec", "--config", str(configuration), "--from-context", str(context)], cwd=root, env=environment
        ).stdout
        cleaned = changelog_issues.strip_linked_directives(raw, notes, "example/consumer")
        return postprocess_text(changelog_issues.add_closing_notes(cleaned, notes, "example/consumer"))
    return postprocess_text(run_safe_command("git-cliff", arguments, cwd=root, env=environment).stdout)


@pytest.mark.parametrize(
    "message,expected",
    [
        pytest.param(
            "perf!: tune kernels\n\nKeep arithmetic unchanged.\n\nBREAKING CHANGE: Require compiler 2.0.",
            "- Require compiler 2.0.",
            id="compiler-footer",
        ),
        pytest.param(
            "fix: change result storage\n\nBREAKING CHANGE: Return `Result<T>`.\nUse `convert()` for old storage.\n\nKeep explicit conversions.",
            "- Return `Result<T>`.\n  Use `convert()` for old storage.\n\n  Keep explicit conversions.",
            id="multiline-footer",
        ),
        pytest.param(
            "refactor!: remove legacy API",
            "- Remove legacy API",
            id="bang-only",
        ),
        pytest.param(
            "chore(deps): bump toolkit\n\nBREAKING CHANGE: Require a newer runtime.",
            "- Require a newer runtime.",
            id="dependency-footer",
        ),
        pytest.param(
            "refactor!: change generic API\n\nBREAKING CHANGE: Replace <Old> with ``Vector<T>`` and `Result<T, E>`.",
            "- Replace &lt;Old&gt; with ``Vector<T>`` and `Result<T, E>`.",
            id="code-spans",
        ),
        pytest.param(
            "refactor!: replace <Old> with `Vector<T>`",
            "- Replace &lt;Old&gt; with `Vector<T>`",
            id="bang-only-code-span",
        ),
        pytest.param(
            "refactor!: change generic API\n\nBREAKING CHANGE: Use this signature:\n\n```rust\nfn solve<T>() -> Result<T, Error>;\n```",
            "- Use this signature:\n\n  ```rust\n  fn solve<T>() -> Result<T, Error>;\n  ```",
            id="backtick-fenced-code",
        ),
        pytest.param(
            "refactor!: change generic API\n\nBREAKING CHANGE: Use this signature:\n\n~~~~rust\nfn solve<T>() -> Result<T, Error>;\n~~~~",
            "- Use this signature:\n\n  ~~~~rust\n  fn solve<T>() -> Result<T, Error>;\n  ~~~~",
            id="tilde-fenced-code",
        ),
    ],
)
def test_template_retains_full_breaking_descriptions(tmp_path: Path, message: str, expected: str) -> None:
    result = render(tmp_path, message)
    summary = result.split("### ⚠️ Breaking Changes\n\n", 1)[1].split("\n### ", 1)[0].strip()
    assert summary == expected
    assert result.count("### ⚠️ Breaking Changes") == result.count("### Merged Pull Requests") == 1
    assert result.index("### ⚠️ Breaking Changes") < result.index("### Merged Pull Requests")
    pr_summary = result.split("### Merged Pull Requests\n\n", 1)[1].split("\n### ", 1)[0]
    assert "- Retain linked entry [#987](https://github.com/example/consumer/pull/987)" in pr_summary
    assert postprocess_text(result) == result


def test_ordinary_commit_does_not_create_a_breaking_summary(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "absent"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "malformed")
    result = render(tmp_path, "fix: preserve result storage")
    assert "### ⚠️ Breaking Changes" not in result
    assert "### Merged Pull Requests" in result
    assert ">Unreleased</a></h2>" in MarkdownIt("commonmark").render(result)


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_plain_squash_title_keeps_feature_details_under_its_entry(tmp_path: Path, newline: str) -> None:
    message = (
        "Ship the reporting workflow (#42)\n\n"
        "* feat(export): add a CSV report\n\n"
        "- Write one row per observation.\n\n"
        "Closes #31\nCloses #32\n\n"
        "* fix(import): retain Unicode labels\n\n"
        "Keep labels such as café in `Result<T>`.\n\n"
        "A literal ``first\nCloses #77\nlast`` continues here.\n\n"
        "```text\nExample commit text:\n\nCloses #99\n\nCloses~23\nCloses~~24\n* fix: literal example\n```"
    )
    result = render(tmp_path, message.replace("\n", newline), with_issue_links=True)
    summary, entry = result.split("### Changed\n\n", 1)
    title = "Ship the reporting workflow [#42](https://github.com/example/consumer/pull/42)"
    assert title in summary and entry.startswith(f"- {title}")
    assert "\n\n#### feat(export): add a CSV report\n\n- Write one row per observation.\n\n#### fix(import):" in entry
    for detail in (
        "#### feat(export): add a CSV report",
        "- Write one row per observation.",
        "#### fix(import): retain Unicode labels",
        "Keep labels such as café in `Result<T>`.",
    ):
        assert detail in entry and result.count(detail) == 1
    assert "Closes #31" not in result and "Closes #32" not in result
    assert "A literal ``first\n  Closes #77\n  last`` continues here." in entry
    assert "  Closes #99\n\n  Closes~23\n  Closes~~24\n  * fix: literal example" in entry
    assert postprocess_text(result) == result


@pytest.mark.parametrize("subject", ["Closes~123", "Closes~~123", "Closes #123", "closes~123"])
def test_plain_subject_preserves_marker_spellings(tmp_path: Path, subject: str) -> None:
    result = render(tmp_path, subject + "\n\nOrdinary body.")
    assert f"- {subject[0].upper() + subject[1:]} [`" in result
    assert "Ordinary body." in result


def test_plain_dependency_bump_respects_body_policy(tmp_path: Path) -> None:
    message = "Bump toolkit from 1 to 2\n\nSee the [migration guide](https://example.com/migration)."
    concise = render(tmp_path, message)
    assert "### Dependencies\n\n- Bump toolkit from 1 to 2" in concise
    assert "migration guide" not in concise
    assert "See the [migration guide](https://example.com/migration)." in render(tmp_path, message, dependency_bodies="preserve")


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("marker", ["BREAKING CHANGE", "BREAKING-CHANGE"])
def test_namespace_paths_continue_breaking_footer_but_real_trailers_do_not(tmp_path: Path, newline: str, marker: str) -> None:
    description = (
        "The source fields in\n"
        "ConversionError::Failed, QualityError::EdgeLength,\n"
        "RandomError::Vector and\n"
        "AngleError::Failed now contain Box<LaError>.\n"
        "Dereference the boxed source or downcast Error::source() to Box<LaError>.\n"
        "Existing From<LaError> conversions remain available."
    )
    message = f"refactor!: box error sources\n\n{marker}: {description}\n\nRefs #42\nReview-Note: :keep separate\nOther::unrelated trailer"
    result = render(tmp_path, message.replace("\n", newline))
    summary = result.split("### ⚠️ Breaking Changes\n\n", 1)[1].split("\n### ", 1)[0].strip()
    escaped = description.replace("<", "&lt;").replace(">", "&gt;")
    assert summary == "- " + escaped.replace("\n", "\n  ")
    assert postprocess_text(result) == result


def test_colon_prefixed_trailer_value_is_not_a_namespace_continuation(tmp_path: Path) -> None:
    result = render(tmp_path, "fix!: change contract\n\nBREAKING CHANGE: Migrate explicitly.\nNote: :separate value\nOther::separate trailer")
    summary = result.split("### ⚠️ Breaking Changes\n\n", 1)[1].split("\n### ", 1)[0].strip()
    assert summary == "- Migrate explicitly."


def test_recovered_description_is_not_replaced_by_matching_subject(tmp_path: Path) -> None:
    result = render(tmp_path, "refactor!: Change source fields\n\nBREAKING CHANGE: Change source fields\nError::Failed now boxes its source.\n\nRefs #42")
    summary = result.split("### ⚠️ Breaking Changes\n\n", 1)[1].split("\n### ", 1)[0].strip()
    assert summary == "- Change source fields\n  Error::Failed now boxes its source."


def test_recovered_namespace_paths_keep_fenced_code_contents(tmp_path: Path) -> None:
    result = render(tmp_path, 'refactor!: change API\n\nBREAKING CHANGE: Use this exact literal:\n\n```rust\nlet text = "\nError::Failed\n";\n```\n\nRefs #42')
    summary = result.split("### ⚠️ Breaking Changes\n\n", 1)[1].split("\n### ", 1)[0].strip()
    assert summary == '- Use this exact literal:\n\n  ```rust\n  let text = "\n  Error::Failed\n  ";\n  ```'


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_ordinary_entries_preserve_rust_code_and_escape_prose(tmp_path: Path, fence: str) -> None:
    result = render(
        tmp_path,
        "feat: return `Result<T>` instead of <Legacy>\n\n"
        "Use ``Vec<T>``; keep literal `&lt;T&gt;`.\n\n"
        f"{fence}rust\nfn value<T>() -> Result<T, Error>;\n{fence}",
    )
    assert "Return `Result<T>` instead of &lt;Legacy&gt;" in result
    assert "Use ``Vec<T>``; keep literal `&lt;T&gt;`." in result
    assert f"{fence}rust\n  fn value<T>() -> Result<T, Error>;\n  {fence}" in result
    assert postprocess_text(result) == result


@pytest.mark.parametrize("scope", ["deps", "deps-dev", "deps-ci"])
def test_dependency_scopes_share_one_category(tmp_path: Path, scope: str) -> None:
    result = render(tmp_path, f"chore({scope}): bump pytest from 9.0 to 9.1\n\nDependency release details.")
    dependencies = result.split("### Dependencies\n\n", 1)[1].split("\n### ", 1)[0]
    assert "Bump pytest from 9.0 to 9.1" in dependencies
    assert "Dependency release details." not in result
    assert "### Maintenance" not in result


@pytest.mark.parametrize("scope", ["deps", "deps-dev", "deps-ci"])
def test_preserved_dependency_bodies_keep_authored_links_and_code(tmp_path: Path, scope: str) -> None:
    body = (
        "Ruff [release notes](https://github.com/astral-sh/ruff/releases/tag/0.16.9).\n"
        "Ty [comparison](https://github.com/astral-sh/ty/compare/0.0.83...0.0.84).\n"
        "setuptools [changelog](https://setuptools.pypa.io/en/latest/history.html).\n\n"
        "Use `Result<T>` instead of <Legacy>.\n\n```rust\nfn value<T>() -> Result<T, E>;\n```"
    )
    message = f"chore({scope}): bump authored tools\n\n{body}"
    result = render(tmp_path, message, dependency_bodies="preserve")
    assert "### Dependencies" in result and "### Maintenance" not in result
    assert "Ruff [release notes]" in result and "Ty [comparison]" in result and "setuptools [changelog]" in result
    assert "Use `Result<T>` instead of &lt;Legacy&gt;." in result
    assert "fn value<T>() -> Result<T, E>;" in result
    assert result == render(tmp_path, message, dependency_bodies="preserve")


def test_preserve_policy_retains_grouped_update_detail_and_empty_bodies(tmp_path: Path) -> None:
    message = "chore(deps): bump the tooling group with 2 updates\n\nRetain both authored comparisons:\n- [first](https://example.com/compare/1...2)\n- [second](https://example.com/releases/2)"
    assert "Retain both authored comparisons" in render(tmp_path, message, dependency_bodies="preserve")
    assert "Retain both authored comparisons" not in render(tmp_path, message)
    assert "Bump empty tool" in render(tmp_path, "chore(deps-dev): bump empty tool", dependency_bodies="preserve")


def test_preserve_policy_keeps_full_breaking_descriptions(tmp_path: Path) -> None:
    result = render(
        tmp_path,
        "chore(deps-dev)!: bump toolkit\n\n[Notes](https://example.com/releases/2)\n\nBREAKING CHANGE: Return `Result<T>`.\nMigrate explicitly.",
        dependency_bodies="preserve",
    )
    assert "### ⚠️ Breaking Changes\n\n- Return `Result<T>`.\n  Migrate explicitly." in result
    assert "[Notes](https://example.com/releases/2)" in result


def test_breaking_dependency_scope_retains_migration_instructions(tmp_path: Path) -> None:
    result = render(tmp_path, "chore(deps-dev)!: bump toolkit\n\nBREAKING CHANGE: Require compiler 2.0.")
    assert "### Dependencies" in result
    assert "### ⚠️ Breaking Changes\n\n- Require compiler 2.0." in result


@pytest.mark.parametrize(
    "version,previous,expected",
    [
        (None, None, "[Unreleased]: https://github.com/example/consumer/commits/HEAD"),
        (None, "v1.0.0", "[Unreleased]: https://github.com/example/consumer/compare/v1.0.0...HEAD"),
        ("v1.0.0", None, "[1.0.0]: https://github.com/example/consumer/tree/v1.0.0"),
        ("v1.1.0", "v1.0.0", "[1.1.0]: https://github.com/example/consumer/compare/v1.0.0...v1.1.0"),
    ],
    ids=["unreleased-before-first-tag", "unreleased-after-tag", "first-release", "subsequent-release"],
)
def test_template_release_links(tmp_path: Path, version: str | None, previous: str | None, expected: str) -> None:
    configuration = tmp_path / "cliff.toml"
    configuration.write_text(template("cliff.toml", owner="example", repository="consumer"), encoding="utf-8", newline="\n")
    empty_release = {
        "commits": [],
        "timestamp": 0,
        "submodule_commits": {},
        **{host: {"contributors": []} for host in ("github", "gitlab", "gitea", "bitbucket", "azure_devops")},
    }
    release = {**empty_release, "version": version, "previous": None}
    if previous is not None:
        release["previous"] = {**empty_release, "version": previous}
    context = tmp_path / "context.json"
    context.write_text(json.dumps([release]), encoding="utf-8", newline="\n")
    result = run_safe_command(
        "git-cliff", ["--offline", "--no-exec", "--config", str(configuration), "--from-context", str(context)], cwd=tmp_path, check=False
    )
    assert result.returncode == 0, result.stderr
    normalized = postprocess_text(result.stdout)
    assert expected in normalized
    label, destination = expected.removeprefix("[").split("]: ")
    assert f'<a href="{destination}">{label}</a>' in MarkdownIt("commonmark").render(normalized)
