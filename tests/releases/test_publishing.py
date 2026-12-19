"""Publication evidence rejects incomplete/ambiguous state without live uploads."""

import copy
import json
import re
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from research_repo_tools import changelog, cli, config
from research_repo_tools import release_assets as assets
from research_repo_tools import release_publishing as publishing
from research_repo_tools.release_assets import GitHubRelease
from tests.doubles import Recorder, expected_call, returns

SHA = "a" * 40
CHECKS = (publishing.RequiredCheck("native package", 15368),)


def event():
    return {
        "action": "published",
        "repository": {"full_name": "example/project"},
        "release": {"id": 9, "tag_name": "v1.2.3", "draft": False, "prerelease": False},
    }


def pages():
    return [
        {
            "total_count": 1,
            "check_runs": [{"id": 7, "name": "native package", "app": {"id": 15368}, "head_sha": SHA, "status": "completed", "conclusion": "success"}],
        }
    ]


@pytest.fixture
def consumer(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text('[project]\nname="sample"\nversion="1.2.3"\n', encoding="utf-8", newline="\n")
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## [1.2.3] - 2026-09-01\n\n- Authored notes.\n", encoding="utf-8", newline="\n")
    settings = config.parse(
        {
            "publishing": {
                "registry": "pypi",
                "package": "sample",
                "repository": "example/project",
                "required-checks": [{"name": "native package", "app-id": 15368}],
                "required-assets": ["sample-{version}.tgz"],
            }
        },
        root=tmp_path,
    )
    monkeypatch.setattr(publishing, "run_git_command", lambda args, **kwargs: subprocess.CompletedProcess(args, 0, "" if "status" in args else SHA + "\n", ""))

    def checkout_git(command, args, **kwargs):
        assert Path(command).is_absolute()
        return subprocess.CompletedProcess([str(command), *args], 0, SHA.encode() if "rev-parse" in args else b"", b"")

    monkeypatch.setattr(assets, "run_command_bytes", checkout_git)
    evidence = {
        "": {"full_name": "example/project", "default_branch": "main"},
        "git/ref/tags/v1.2.3": {"ref": "refs/tags/v1.2.3", "object": {"type": "tag", "sha": "b" * 40}},
        "git/tags/" + "b" * 40: {"sha": "b" * 40, "object": {"type": "commit", "sha": SHA}},
        "branches/main": {"name": "main", "protected": True},
        f"compare/{SHA}...main": {"status": "ahead"},
        f"commits/{SHA}/check-runs?filter=latest&per_page=100": pages(),
    }
    monkeypatch.setattr(publishing, "_api", lambda root, repo, endpoint, **kwargs: evidence[endpoint])
    monkeypatch.setattr(assets, "_gh", lambda root, args: json.dumps(evidence[args[-1].removeprefix("repos/example/project/")]).encode())
    release = GitHubRelease("example/project", "v1.2.3", 9, False, False, False, (("sample-1.2.3.tgz", 3, 42, None),), asset_states=((3, "uploaded"),))
    monkeypatch.setattr(publishing, "lookup_release", lambda *args: release)
    return settings, evidence, release


def test_gate_reuses_metadata_and_binds_annotated_tag_to_event(consumer):
    settings, _, release = consumer
    before = {path.name: path.read_bytes() for path in settings.root.iterdir()}
    reviewed = publishing.validate_event(event(), "example/project", SHA, "refs/tags/v1.2.3")
    assert publishing.check_reviewed_release(settings, "v1.2.3", event=reviewed) == release
    assert {path.name: path.read_bytes() for path in settings.root.iterdir()} == before


@pytest.mark.parametrize("field,value", [("action", "created"), ("repository", {}), ("release", {})])
def test_event_rejects_wrong_trigger_or_identity(field, value):
    data = event()
    data[field] = value
    with pytest.raises(ValueError):
        publishing.validate_event(data, "example/project", SHA, "refs/tags/v1.2.3")


@pytest.mark.parametrize(
    "field,value", [("draft", True), ("prerelease", True), ("id", True), ("tag_name", "v1.2.3-rc.1"), ("tag_name", "1.2.3"), ("tag_name", "v1.2.3+build")]
)
def test_event_rejects_unpublishable_release(field, value):
    data = event()
    data["release"][field] = value
    with pytest.raises(ValueError):
        publishing.validate_event(data, "example/project", SHA, "refs/tags/v1.2.3")


@pytest.mark.parametrize(
    "field,value",
    [
        ("status", "in_progress"),
        ("conclusion", "failure"),
        ("conclusion", "skipped"),
        ("conclusion", None),
        ("head_sha", "b" * 40),
        ("app", {"id": 8}),
        ("name", "different"),
    ],
)
def test_required_checks_fail_closed(field, value):
    data = pages()
    data[0]["check_runs"][0][field] = value
    with pytest.raises(ValueError):
        publishing.require_checks(data, SHA, CHECKS)


@pytest.mark.parametrize("provider", [15368.0, True, 0, None])
def test_checks_require_integer_provider_identity(provider):
    data = pages()
    data[0]["check_runs"][0]["app"]["id"] = provider
    checks = (publishing.RequiredCheck("native package", 1 if provider is True else 15368),)
    with pytest.raises(ValueError):
        publishing.require_checks(data, SHA, checks)


@pytest.mark.parametrize(
    "payload",
    [
        '{"status":"diverged","status":"ahead"}',
        '{"status":"ahead","extra":Infinity}',
        "[" * (sys.getrecursionlimit() + 100) + "]" * (sys.getrecursionlimit() + 100),
    ],
    ids=["duplicate", "nonfinite", "deep"],
)
def test_github_evidence_rejects_ambiguous_nonfinite_or_deep_json(tmp_path, monkeypatch, payload):
    monkeypatch.setattr(publishing, "run_safe_command", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, payload, ""))
    with pytest.raises(ValueError):
        publishing._api(tmp_path, "example/project", "compare")


@pytest.mark.parametrize("damage", ["missing", "truncated", "duplicate-id", "duplicate-name", "changing-count", "malformed"])
def test_checks_reject_absent_ambiguous_or_incomplete_pages(damage):
    data = pages()
    if damage == "missing":
        data = [{"total_count": 0, "check_runs": []}]
    elif damage == "truncated":
        data[0]["total_count"] = 2
    elif damage in {"duplicate-id", "duplicate-name"}:
        other = copy.deepcopy(data[0]["check_runs"][0])
        if damage == "duplicate-name":
            other["id"] += 1
        data[0]["total_count"] = 2
        data[0]["check_runs"].append(other)
    elif damage == "changing-count":
        data.append({"total_count": 2, "check_runs": []})
    else:
        data = [{}]
    with pytest.raises(ValueError):
        publishing.require_checks(data, SHA, CHECKS)


def test_complete_paginated_checks_match_each_required_provider():
    first = pages()[0]["check_runs"][0]
    second = {**first, "id": 8, "name": "package install", "app": {"id": 27}}
    checks = (*CHECKS, publishing.RequiredCheck("package install", 27))
    publishing.require_checks([{"total_count": 2, "check_runs": [first]}, {"total_count": 2, "check_runs": [second]}], SHA, checks)
    second["app"]["id"] = 15368
    with pytest.raises(ValueError, match="package install"):
        publishing.require_checks([{"total_count": 2, "check_runs": [first]}, {"total_count": 2, "check_runs": [second]}], SHA, checks)


@pytest.mark.parametrize("damage", ["tag", "unprotected", "unrelated", "wrong-repository", "missing-checks"])
def test_remote_evidence_rejects_wrong_identity_and_policy(consumer, damage):
    settings, evidence, _ = consumer
    if damage == "tag":
        evidence["git/tags/" + "b" * 40]["object"]["sha"] = "c" * 40
    elif damage == "unprotected":
        evidence["branches/main"]["protected"] = False
    elif damage == "unrelated":
        evidence[f"compare/{SHA}...main"]["status"] = "diverged"
    elif damage == "wrong-repository":
        evidence[""]["full_name"] = "other/project"
    else:
        evidence[f"commits/{SHA}/check-runs?filter=latest&per_page=100"] = []
    with pytest.raises(ValueError):
        publishing.check_reviewed_release(settings, "v1.2.3")


@pytest.mark.parametrize("damage", ["dirty", "event-commit", "event-tag", "release-id", "draft", "prerelease", "missing-asset", "version", "package"])
def test_gate_rejects_checkout_event_lifecycle_and_package_mismatches(consumer, monkeypatch, damage):
    settings, _, release = consumer
    reviewed = publishing.ReviewedRelease("v1.2.3", SHA, 9)
    if damage == "dirty":
        monkeypatch.setattr(
            assets,
            "run_command_bytes",
            lambda command, args, **kwargs: subprocess.CompletedProcess(
                [str(command), *args], 0, b"?? unexpected\0" if "status" in args else SHA.encode() if "rev-parse" in args else b"", b""
            ),
        )
    elif damage in {"event-commit", "event-tag"}:
        reviewed = replace(reviewed, **({"commit": "b" * 40} if damage == "event-commit" else {"tag": "v1.2.4"}))
    elif damage in {"version", "package"}:
        path = settings.root / "pyproject.toml"
        path.write_bytes(path.read_bytes().replace(b"1.2.3", b"1.2.4") if damage == "version" else path.read_bytes().replace(b"sample", b"other"))
    else:
        fields = {"release-id": {"identifier": 10}, "draft": {"draft": True}, "prerelease": {"prerelease": True}, "missing-asset": {"assets": ()}}
        monkeypatch.setattr(publishing, "lookup_release", lambda *args: replace(release, **fields[damage]))
    with pytest.raises(ValueError):
        publishing.check_reviewed_release(settings, "v1.2.3", event=reviewed)


def test_explicit_draft_publication_rechecks_before_one_lifecycle_mutation(consumer, monkeypatch, capsys):
    settings, _, release = consumer
    monkeypatch.setattr("research_repo_tools.release_workflow._released_workflow_policy", lambda root, commit: None)
    monkeypatch.setattr(publishing, "lookup_release", lambda *args: replace(release, draft=True))
    commands = []
    monkeypatch.setattr(assets, "_release_by_id", lambda *args: replace(release, draft=True))
    gh = assets._gh

    def response(root, args):
        if "PATCH" not in args:
            return gh(root, args)
        metadata = "Release metadata is synchronized at 1.2.3."
        assert capsys.readouterr().out.splitlines() == [
            "Running initial checks on release metadata, CI results, and the GitHub draft.",
            metadata,
            "Running final checks before publishing the GitHub release.",
            metadata,
        ]
        commands.append(("gh", args))
        return json.dumps(
            {
                "url": "https://api.github.com/repos/example/project/releases/9",
                "id": 9,
                "tag_name": "v1.2.3",
                "name": None,
                "draft": False,
                "prerelease": False,
                "immutable": False,
                "assets": [{"name": "sample-1.2.3.tgz", "id": 3, "size": 42, "digest": None, "state": "uploaded"}],
            }
        ).encode()

    monkeypatch.setattr(assets, "_gh", response)
    publishing.publish_reviewed_release(settings, "v1.2.3")
    assert commands == [("gh", ["api", "--method", "PATCH", "repos/example/project/releases/9", "--field", "draft=false"])]
    monkeypatch.setattr(publishing, "lookup_release", lambda *args: release)
    with pytest.raises(ValueError):
        publishing.publish_reviewed_release(settings, "v1.2.3")
    assert len(commands) == 1


@pytest.mark.parametrize("damage", ["identity", "immutable"])
def test_changed_draft_blocks_publication_without_external_mutation(consumer, monkeypatch, damage):
    settings, _, release = consumer
    changed = replace(release, draft=True, **({"identifier": 10} if damage == "identity" else {"immutable": True}))
    values = iter([replace(release, draft=True), changed])
    monkeypatch.setattr(publishing, "lookup_release", lambda *args: next(values))
    commands = []
    original_gh = assets._gh

    def gh(root, args):
        if "--method" in args:
            commands.append(args)
            raise AssertionError("unexpected release mutation")
        return original_gh(root, args)

    monkeypatch.setattr(assets, "_gh", gh)
    with pytest.raises(ValueError, match="identity changed" if damage == "identity" else "mutable stable draft"):
        publishing.publish_reviewed_release(settings, "v1.2.3")
    assert commands == []


def test_registry_cli_blocks_existing_versions_and_unavailable_evidence(consumer, monkeypatch):
    from research_repo_tools import registry

    settings, _, _ = consumer
    args = cli.parser().parse_args(["release", "registry", "v1.2.3", "--expect", "absent"])
    visible = registry.RegistryVersion(package="sample", version="1.2.3", status="published-pypi")
    monkeypatch.setattr(registry, "lookup_version", lambda *args: visible)
    with pytest.raises(ValueError, match="already present"):
        cli.run(args, settings)
    monkeypatch.setattr(registry, "lookup_version", lambda *args: replace(visible, status=registry.AbsentVersion("pypi")))
    assert cli.run(args, settings) == 0

    def unavailable(*args):
        raise registry.RegistryLookupError("rate limited")

    monkeypatch.setattr(registry, "lookup_version", unavailable)
    with pytest.raises(registry.RegistryLookupError):
        cli.run(args, settings)


@pytest.mark.parametrize(
    ("declaration", "diagnostic"),
    [
        ('unknown="field"', "unsupported release workflow configuration"),
        ('benchmark-job="verify"', "benchmark-job must be a display name for a configured benchmark workflow"),
        ('benchmark-asset="archive.tgz"\nbenchmark-workflow="verify.yml"\nbenchmark-step=""', "benchmark-step must be a display name"),
        ('benchmark-asset="archive.tgz"\nbenchmark-workflow="subdir/verify.yml"', "benchmark workflow must be a workflow filename"),
    ],
)
def test_invalid_benchmark_verifier_policy_stops_the_release_workflow(consumer, declaration, diagnostic):
    from research_repo_tools.release_workflow import run_workflow

    settings, _, _ = consumer
    tooling = settings.root / "tooling"
    tooling.mkdir()
    (tooling / "release-workflow.toml").write_text(f"schema=1\n{declaration}\n", encoding="utf-8", newline="\n")
    args = cli.parser().parse_args(["release", "workflow", "review", "v1.2.3"])
    with pytest.raises(ValueError, match=diagnostic):
        run_workflow(settings, args)


@pytest.mark.parametrize("mode,size", [(b"120000", 5), (b"100644", 65537)])
def test_released_workflow_policy_rejects_links_and_oversized_blobs_before_reading(consumer, monkeypatch, mode, size):

    from research_repo_tools.release_workflow import _configuration

    settings, _, _ = consumer
    listing = Recorder(returns(b" ".join([mode, b"blob", str(size).encode(), b"a" * 40]) + b"\n"))
    monkeypatch.setattr("research_repo_tools.source_exports._git", listing)
    with pytest.raises(ValueError, match="released workflow policy must be a regular file"):
        _configuration(settings, commit=SHA)
    assert len(listing.calls) == 1


def test_staging_uses_the_released_asset_policy_with_a_local_only_benchmark(consumer, monkeypatch):
    from research_repo_tools import release_workflow

    settings, _, _ = consumer
    tooling = settings.root / "tooling"
    tooling.mkdir()
    (tooling / "release-workflow.toml").write_bytes(b'schema=1\nbenchmark-asset="local.tgz"\nbenchmark-workflow="local.yml"\n')
    state = settings.root / "handoff"
    target = assets.ReleaseTarget("example/project", "v1.2.3", 9, SHA)

    def native_evidence(settings, path, *, require_saved, collect_files):
        collect_files["archive.whl"] = b"native artifact"
        return state / "evidence", b"selection"

    monkeypatch.setattr(release_workflow, "_released_workflow_policy", lambda root, commit: None)
    monkeypatch.setattr("research_repo_tools.release_backup.accept_native_evidence", native_evidence)
    monkeypatch.setattr(release_workflow, "_run", lambda *args: None)
    monkeypatch.setattr(release_workflow, "_read_target", lambda path: target)
    assert release_workflow._collect(settings, target.tag, target.commit, state) == (target, {"archive.whl": b"native artifact"})


def test_registry_verification_excludes_the_rendered_benchmark_from_python_distributions(consumer, monkeypatch):

    from research_repo_tools import registry, release_workflow

    settings, _, _ = consumer
    policy = b'schema=1\nbenchmark-asset="{package}-{version}-benchmarks.tar.gz"\nbenchmark-workflow="release-benchmarks.yml"\n'
    monkeypatch.setattr(release_workflow, "_released_workflow_policy", lambda root, commit: policy)
    target = assets.ReleaseTarget("example/project", "v1.2.3", 9, SHA)
    distributions = {"sample-1.2.3.tar.gz": "a" * 64, "sample-1.2.3-py3-none-any.whl": "b" * 64}
    inventory = {**distributions, "sample-1.2.3-benchmarks.tar.gz": "c" * 64}
    monkeypatch.setattr(release_workflow, "_published", lambda *_: inventory)
    monkeypatch.setattr(release_workflow, "verify_publication", lambda *args, **kwargs: None)
    verify = Recorder()
    monkeypatch.setattr(registry, "verify_published_distributions", verify)
    release_workflow._verify(settings, target, settings.root, attempts=1, interval=0)
    assert verify.calls == [expected_call("sample", "1.2.3", distributions)]


def test_workflow_template_keeps_authentication_and_native_upload_in_approved_job():
    import yaml

    from research_repo_tools.published_event import _render_asset_name

    data = yaml.safe_load(changelog.template("publish-crates.yml", owner="example", repository="project"))
    verifier = yaml.safe_load(changelog.template("verify-release-crates.yml", owner="example", repository="project"))
    assert verifier[True] == {"release": {"types": ["published"]}}
    assert set(verifier["jobs"]) == {"published-release"}
    assert set(data[True]) == {"workflow_dispatch"}
    receipt = verifier["jobs"]["published-release"]
    assert receipt["if"].split(" && ") == [
        "github.repository == 'example/project'",
        "github.event_name == 'release'",
        "!github.event.release.draft",
        "!github.event.release.prerelease",
    ]
    guide = (Path(__file__).resolve().parents[2] / "docs/publishing-api.md").read_text(encoding="utf-8")
    examples = [tomllib.loads(block.split("\n```", 1)[0]) for block in guide.split("```toml\n")[1:]]
    event_policy = next(example for example in examples if "display-title" in example)
    benchmark = next(example for example in examples if "benchmark-workflow" in example)
    assert event_policy["benchmark-asset"] == benchmark["benchmark-asset"]
    assert _render_asset_name(benchmark["benchmark-asset"], "example", "v1.2.3") == "example-1.2.3-benchmarks.tar.gz"
    job = event_policy["jobs"][0]
    assert job["name"] == "published-release" and job["runner-labels"] == [receipt["runs-on"]]
    assert set(job["steps"]) <= {step.get("name") for step in receipt["steps"]}
    assert set(data[True]["workflow_dispatch"]["inputs"]) == {"tag", "transfer", "proof"}
    assert data["concurrency"]["cancel-in-progress"] is False
    verify, publish = data["jobs"]["verify"], data["jobs"]["publish"]
    assert "id-token" not in verify["permissions"]
    assert "workflow_dispatch" in verify["if"] and publish["needs"] == "verify"
    commands = [step["run"] for step in verify["steps"] if "run" in step]
    dry_run = next(i for i, command in enumerate(commands) if "cargo publish --dry-run" in command)
    assert "--locked" in commands[dry_run] and "--no-verify" not in commands[dry_run]
    assert "workflow check-dispatch" in commands[dry_run + 1]
    assert all('--target-dir "$RUNNER_TEMP/candidate"' in command for command in commands[dry_run : dry_run + 2])
    assert publish["environment"] == "crates-io" and publish["permissions"]["id-token"] == "write"
    steps = publish["steps"]
    auth = next(index for index, step in enumerate(steps) if step.get("id") == "auth")
    assert "workflow check-dispatch" in steps[auth - 1]["run"]
    assert "cargo package --no-verify --locked" in steps[auth - 2]["run"]
    assert steps[auth + 1]["env"]["CARGO_REGISTRY_TOKEN"] == "${{ steps.auth.outputs.token }}"
    assert "cargo publish --locked --no-verify --registry crates-io" in steps[auth + 1]["run"]
    assert steps[auth + 2]["if"] == "${{ !cancelled() && steps.auth.outcome == 'success' }}"
    assert 'release verify "$RELEASE_TAG" --attempts 7 --interval 10 --require-crate-asset --publication-only' in steps[auth + 2]["run"]
    assert "continue-on-error" not in steps[auth + 1]
    for job in (verify, publish):
        for step in job["steps"]:
            if "uses" in step:
                assert len(step["uses"].split("@")[1]) == 40
            assert "--allow-dirty" not in step.get("run", "")
            if job is verify:
                assert "--no-verify" not in step.get("run", "")


def test_common_release_recipes_and_guides_share_argument_contracts(tmp_path):
    root = Path(__file__).resolve().parents[2]
    justfile = tmp_path / "justfile"
    justfile.write_text(changelog.template("justfile"), encoding="utf-8", newline="\n")
    from research_repo_tools.just_inspect import inspect_justfile

    maintained = inspect_justfile(root)
    packaged = inspect_justfile(tmp_path)
    for recipe, arguments, expected in [
        ("release-check", ["v1.2.3"], "release check"),
        ("release-first", ["v1.2.3", "2026-09-01"], "--first-release"),
        ("release-inspect", ["v1.2.3"], 'workflow inspect "$1"'),
        ("release-notes", ["v1.2.3"], "changelog notes"),
        ("release-publish", ["v1.2.3"], "--approve"),
        ("release-publish", ["v1.2.3", "--reuse-evidence", "saved approval.json"], '"$@" --approve'),
        ("release-reuse", [SHA, "--pull-request", "9", "--run-id", "123", "--attempt", "2", "--output", "saved approval.json"], "release reuse"),
        ("tag", ["v1.2.3"], "changelog tag"),
        ("tag-preview", ["v1.2.3"], "--dry-run"),
        ("update-version", ["v1.2.3"], 'release update "$@"'),
        ("update-version", ["v1.2.3", "--previous-release", "v1.2.2", "--date", "2026-09-01"], 'release update "$@"'),
        ("release-version-check", [], "release check --final-release"),
        ("release-verify", ["v1.2.3"], 'workflow verify "$@"'),
        ("release-verify", ["v1.2.3", "--attempts", "2", "--interval", "0"], 'workflow verify "$@"'),
    ]:
        for path in [root / "justfile", justfile]:
            result = publishing.run_safe_command("just", ["--justfile", str(path), "--dry-run", recipe, *arguments], cwd=tmp_path)
            assert expected in result.stderr
            if recipe in {"release-publish", "release-verify"}:
                action = recipe.removeprefix("release-")
                assert f'workflow {action} "$@"' in result.stderr
        assert maintained.recipes[recipe]["parameters"] == packaged.recipes[recipe]["parameters"]

    for inspected in [maintained, packaged]:
        assert not inspected.aliases
        assert not {"release-tag", "release-tag-preview", "release-update"}.intersection(inspected.recipes)

    # Both workflows consume the date prepared in their citation metadata,
    # including after UTC midnight. Explicit CLI date overrides remain available.
    maintained_settings = config.load(root=root)
    template_settings = tomllib.loads(changelog.template("research-repo-tools.toml"))
    consumer_settings = config.parse({key: template_settings[key] for key in ["changelog", "release"]}, root=tmp_path)
    for settings in [maintained_settings, consumer_settings]:
        assert settings.changelog.date_source == "citation"
        assert settings.release.date_policy == "declared"
    (tmp_path / "CITATION.cff").write_bytes(b"version: 1.2.3\ndate-released: 2026-09-01\n")
    assert changelog.resolve_date(consumer_settings, tag="v1.2.3") == "2026-09-01"
    assert changelog.resolve_date(consumer_settings, tag="v1.2.3", released="2026-09-02") == "2026-09-02"
    assert cli.main(["--root", str(root), "release", "check", "--final-release"]) == 0

    def commands(text):
        return [line for line in text.splitlines() if line.startswith("just ")]

    common = commands(changelog.template("RELEASING.md"))
    consumer_steps = [
        "just release-cargo-fetch",
        "just test-all --reuse",
        "just test-slow",
        "just performance-release",
        "just performance-readme --preview",
        "just performance-readme",
        "just release-preflight",
        "just publish-check",
        'just release-benchmarks "$TAG"',
    ]
    assert [command for command in common if command in consumer_steps] == consumer_steps
    for command in consumer_steps:
        assert command.split()[1] in packaged.recipes
    stage = common.index("just release-stage")
    assert common[stage : stage + 3] == ["just release-stage", 'just release-benchmarks "$TAG"', 'just release-inspect "$TAG"']
    # RRT has no release benchmark workflow. Both guides use the same
    # arguments and workflow order for every shared recipe.
    documented = commands((root / "docs/RELEASING.md").read_text(encoding="utf-8"))
    assert documented == [command for command in common if command not in consumer_steps]
    for command in documented:
        assert command.split()[1] in maintained.recipes and command.split()[1] in packaged.recipes


@pytest.mark.parametrize("directory", ["docs", "src/research_repo_tools/templates"])
def test_release_guides_link_numbered_steps_to_recovery_and_back(directory):
    from research_repo_tools.release_tags import _heading_to_anchor

    root = Path(__file__).resolve().parents[2] / directory
    sections = {}
    steps = []
    for name in ("RELEASING.md", "RECOVERING_RELEASES.md"):
        guide = (root / name).read_text(encoding="utf-8")
        prose = re.sub(r"^```[^\n]*\n.*?^```", "", guide, flags=re.MULTILINE | re.DOTALL)
        headings = re.findall(r"^#{1,6} ([^\n]+)\n(.*?)(?=^#{1,6} |\Z)", prose, flags=re.MULTILINE | re.DOTALL)
        sections[name] = {_heading_to_anchor(title): body for title, body in headings}
        if name == "RELEASING.md":
            steps = re.findall(r"^### (\d+)\.(\d+) (.+)$", prose, flags=re.MULTILINE)
            git_steps = [line for line in guide.splitlines() if line.startswith("git ")]
            stage = next(i for i, line in enumerate(git_steps) if line.startswith("git add -- "))
            assert "git --no-pager status --short --untracked-files=all" in git_steps[:stage]
            assert git_steps[stage + 1 : stage + 4] == [
                "git --no-pager diff --cached --check",
                "git --no-pager diff --cached",
                'git commit -m "chore(release): prepare $TAG"',
            ]

    for name, headings in sections.items():
        for body in headings.values():
            for target, fragment in re.findall(r"\]\((RELEASING\.md|RECOVERING_RELEASES\.md|)#([^)]+)\)", body):
                assert fragment in sections[target or name], (name, target, fragment)

    release = sections["RELEASING.md"]
    recover = sections["RECOVERING_RELEASES.md"]
    for phase in ("1", "2"):
        numbers = [int(number) for group, number, _ in steps if group == phase]
        assert numbers and numbers == list(range(1, len(numbers) + 1))
    for phase, number, title in steps:
        anchor = _heading_to_anchor(f"{phase}.{number} {title}")
        assert f"](#{anchor})" in release["contents"]
        targets = re.findall(r"\]\(RECOVERING_RELEASES\.md#([^)]+)\)", release[anchor])
        assert any(f"](RELEASING.md#{anchor})" in recover[target] for target in targets), anchor


def test_cli_release_gate_reads_current_event_and_rejects_wrong_tag(consumer, monkeypatch):
    settings, _, _ = consumer
    path = settings.root / "event.json"
    path.write_text(json.dumps(event()), encoding="utf-8", newline="\n")
    for name, value in {
        "GITHUB_EVENT_NAME": "release",
        "GITHUB_REPOSITORY": "example/project",
        "GITHUB_SHA": SHA,
        "GITHUB_REF": "refs/tags/v1.2.3",
        "GITHUB_EVENT_PATH": str(path),
    }.items():
        monkeypatch.setenv(name, value)
    args = cli.parser().parse_args(["release", "gate", "v1.2.3"])
    assert cli.run(args, settings) == 0
    args.tag = "v1.2.4"
    with pytest.raises(ValueError):
        cli.run(args, settings)
