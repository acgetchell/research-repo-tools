"""Execute the shared approval workflow against a fake GitHub API."""

import json
import os
import re
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/dependabot-approve.yml"
SHA = "a" * 40
BASE_SHA = "b" * 40
ORIGINAL_SHA = "d" * 40
EARLIER_BASE_SHA = "c" * 40
DEPENDENCY = {
    "dependencyName": "pytest",
    "packageEcosystem": "uv",
    "updateType": "version-update:semver-patch",
    "prevVersion": "9.1.0",
    "newVersion": "9.1.1",
}
POLICY = {
    "uv": {"files": ["pyproject.toml", "uv.lock"]},
    "cargo": {"files": ["Cargo.toml", "Cargo.lock"]},
    "github_actions": {
        "files": [".github/workflows/codecov.yml", ".github/workflows/codeql.yml"],
    },
}
FAKE_GH = r"""
# Keep the Ubuntu workflow's LF transport when Git Bash invokes native jq.exe.
# jq 1.7 on POSIX accepts -b as a no-op but rejects the long --binary option.
jq() { native_jq -b "$@"; }

# Model platform-specific jq behavior without changing OS identity.
native_jq() {
  # Model native-process stdin forwarding consuming a script fed to Bash -s.
  if [[ "$SCENARIO" == stdin-reading-jq && " $* " == *" -rn "* ]]; then
    cat > /dev/null
  fi
  if [[ "$SCENARIO" == posix-jq && "$1" == --binary ]]; then
    echo 'jq: Unknown option --binary' >&2
    return 2
  fi
  if [[ "$SCENARIO" == windows-jq && "$1" != -b ]]; then
    # Emit CRLF with Bash builtins, without a platform-dependent text filter.
    command jq -b "$@" | while IFS= read -r line; do
      printf '%s\r\n' "$line"
    done
  else
    command jq "$@"
  fi
}

api_failure() {
  echo "fixture gh failure: $SCENARIO" >&2
  return 23
}

gh() {
  case "$*" in
    "api repos/owner/repo/pulls/1") cat "$TEST_DIR/pr.json" ;;
    "api repos/owner/repo/pulls/1 --jq "*)
      if [[ "$SCENARIO" == head-api-error ]]; then api_failure; return; fi
      if [[ "$SCENARIO" == changed ]]; then
        jq -r '.head.sha = "changed" | [.head.sha, .base.sha, .base.ref, .base.repo.full_name, .state, .draft] | @json' "$TEST_DIR/pr.json"
      elif [[ "$SCENARIO" == retargeted ]]; then
        jq -r '.base.ref = "other" | [.head.sha, .base.sha, .base.ref, .base.repo.full_name, .state, .draft] | @json' "$TEST_DIR/pr.json"
      else
        jq -r '[.head.sha, .base.sha, .base.ref, .base.repo.full_name, .state, .draft] | @json' "$TEST_DIR/pr.json"
      fi ;;
    *"/rules/branches/main?per_page=100")
      if [[ "$SCENARIO" == rules-api-error ]]; then api_failure; return; fi
      cat "$TEST_DIR/rules.json" ;;
    *"/commits?per_page=100")
      if [[ "$SCENARIO" == commits-api-error ]]; then api_failure; return; fi
      cat "$TEST_DIR/commits.json" ;;
    *"repos/owner/repo/compare/"*)
      if [[ "$SCENARIO" == compare-api-error ]]; then api_failure; return; fi
      printf '%s\n' "$*" >> "$TEST_DIR/comparisons"
      jq -ce --arg pair "${2##*/}" '.[$pair] // error("unexpected comparison")' "$TEST_DIR/comparison.json" ;;
    *"repos/owner/repo/commits/"*)
      if [[ "$SCENARIO" == original-api-error ]]; then api_failure; return; fi
      cat "$TEST_DIR/original.json" ;;
    *"/files?per_page=100")
      if [[ "$SCENARIO" == files-api-error ]]; then api_failure; return; fi
      cat "$TEST_DIR/files.json" ;;
    *"/reviews?per_page=100")
      if [[ "$SCENARIO" == reviews-api-error ]]; then api_failure; return; fi
      cat "$TEST_DIR/reviews.json" ;;
    "api --method POST "*)
      if [[ "$SCENARIO" == post-api-error ]]; then api_failure; return; fi
      printf '%s\n' "$@" > "$TEST_DIR/review-request" ;;
    "pr merge "*)
      if [[ "$SCENARIO" == merge-api-error ]]; then api_failure; return; fi
      printf '%s\n' "$*" > "$TEST_DIR/merge-request" ;;
    *) echo "Unexpected gh invocation: $*" >&2; return 99 ;;
  esac
}
"""


@pytest.fixture
def payloads():
    return {
        "pr": {
            "state": "open",
            "draft": False,
            "user": {"login": "dependabot[bot]"},
            "head": {"sha": SHA, "repo": {"full_name": "owner/repo"}},
            "base": {"ref": "main", "sha": BASE_SHA, "repo": {"full_name": "owner/repo"}},
            "commits": 1,
            "changed_files": 2,
        },
        "commits": [
            [
                {
                    "sha": SHA,
                    "author": {"login": "dependabot[bot]"},
                    "committer": {"login": "web-flow"},
                    "commit": {"verification": {"verified": True}},
                    "parents": [{"sha": BASE_SHA}],
                }
            ]
        ],
        "files": [[{"filename": "pyproject.toml", "status": "modified", "sha": "c" * 40}], [{"filename": "uv.lock", "status": "modified", "sha": "e" * 40}]],
        "rules": [
            [
                {
                    "type": "pull_request",
                    "parameters": {
                        "required_approving_review_count": 1,
                        "dismiss_stale_reviews_on_push": True,
                        "required_review_thread_resolution": True,
                    },
                },
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "strict_required_status_checks_policy": True,
                        "required_status_checks": [{"context": "CI", "integration_id": 15368}],
                    },
                },
            ]
        ],
        "reviews": [[]],
    }


@pytest.fixture
def run_script(tmp_path, run_workflow_step):
    def run(script, scenario="fresh", extra_env=None):
        return run_workflow_step(
            FAKE_GH + script,
            cwd=tmp_path,
            env=os.environ | {"TEST_DIR": tmp_path.as_posix(), "SCENARIO": scenario} | (extra_env or {}),
            timeout=10,
        )

    return run


@pytest.fixture
def run_step(tmp_path, run_script):
    def run(payloads, dependencies=None, scenario="fresh", step=1):
        for name, value in payloads.items():
            (tmp_path / f"{name}.json").write_text(json.dumps(value), encoding="utf-8", newline="\n")
        script = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["approve"]["steps"][step]["run"]
        result = run_script(
            script,
            scenario,
            extra_env={
                "GH_TOKEN": "test-token",
                "REPOSITORY": "owner/repo",
                "DEFAULT_BRANCH": "main",
                "PR_NUMBER": "1",
                "PR_HEAD_SHA": SHA,
                "DEPENDENCIES": json.dumps([DEPENDENCY] if dependencies is None else dependencies),
                "POLICY": json.dumps(POLICY),
                "GITHUB_OUTPUT": (tmp_path / "outputs").as_posix(),
            },
        )
        return subprocess.CompletedProcess(result.args, result.returncode, result.stdout.decode("utf-8"), result.stderr.decode("utf-8"))

    return run


def assert_no_approval(tmp_path, result, *, status, diagnostic):
    assert result.returncode == status, result.stdout + result.stderr
    assert diagnostic in result.stdout
    assert not (tmp_path / "review-request").exists()
    assert not (tmp_path / "outputs").exists()


def assert_api_failure(result, scenario):
    assert result.returncode == 23, result.stdout + result.stderr
    assert f"fixture gh failure: {scenario}" in result.stderr


@pytest.mark.parametrize(
    "binary,substitute,expected",
    [
        (False, False, b"first\r\nsecond\r\n"),
        (True, False, b"first\nsecond\n"),
        # Git for Windows Bash strips a trailing CR when assigning a variable.
        (False, True, b"first\r\nsecond" if os.name == "nt" else b"first\r\nsecond\r"),
        (True, True, b"first\nsecond"),
    ],
    ids=["crlf-output", "lf-output", "crlf-substitution", "lf-substitution"],
)
@pytest.mark.parametrize("text_filter_normalizes_crlf", [False, True], ids=["default-tools", "normalizing-filter"])
def test_jq_model_preserves_exact_bytes(tmp_path, monkeypatch, binary, substitute, expected, text_filter_normalizes_crlf, run_script):
    if text_filter_normalizes_crlf:
        # Model a platform text filter removing CR; the fixture must not rely on it.
        normalizing_filter = r"""sed() { command sed "$@" | tr -d '\r'; }""" + "\n"
        monkeypatch.setitem(globals(), "FAKE_GH", normalizing_filter + FAKE_GH)
    # Exercise the actual adapter, so dropping its -b fails the byte assertions
    # even when the host shell hides a trailing CR during variable assignment.
    command = ("jq " if binary else "native_jq ") + '-nr \'"first", "second"\''
    script = f'value="$({command})"\nprintf "%s" "$value"\n' if substitute else command + "\n"
    result = run_script(script, scenario="windows-jq")
    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    assert result.stdout == expected


@pytest.mark.parametrize("ecosystem", ["uv", "cargo", "github_actions"])
def test_approval_is_bound_to_verified_head(tmp_path, payloads, ecosystem, run_step):
    dependency = dict(DEPENDENCY, packageEcosystem=ecosystem)
    if ecosystem == "cargo":
        dependency["dependencyName"] = "serde"
        payloads["files"] = [[{"filename": file, "status": "modified"} for file in ["Cargo.toml", "Cargo.lock"]]]
    elif ecosystem == "github_actions":
        dependency["dependencyName"] = "codecov/codecov-action"
        payloads["files"] = [[{"filename": file, "status": "modified"} for file in POLICY[ecosystem]["files"]]]
    result = run_step(payloads, [dependency])
    assert result.returncode == 0, result.stderr
    request = (tmp_path / "review-request").read_text(encoding="utf-8").splitlines()
    assert f"commit_id={SHA}" in request
    assert "event=APPROVE" in request
    assert (tmp_path / "outputs").read_text(encoding="utf-8") == "eligible=true\n"


def test_native_jq_cannot_consume_the_workflow_script(tmp_path, payloads, run_step):
    result = run_step(payloads, scenario="stdin-reading-jq")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "review-request").exists()
    assert (tmp_path / "outputs").read_bytes() == b"eligible=true\n"


def test_posix_jq_model_rejects_long_binary_option(tmp_path, payloads, monkeypatch, run_step):
    monkeypatch.setitem(globals(), "FAKE_GH", FAKE_GH.replace('native_jq -b "$@"', 'native_jq --binary "$@"'))
    failure = run_step(payloads, scenario="posix-jq")
    assert failure.returncode != 0
    assert "jq: Unknown option --binary" in failure.stderr
    assert not (tmp_path / "review-request").exists()


@pytest.mark.parametrize("scenario", ["posix-jq", "windows-jq"])
def test_native_jq_models_preserve_workflow_decisions(tmp_path, payloads, scenario, run_step):
    result = run_step(payloads, scenario=scenario)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "review-request").exists()
    assert (tmp_path / "outputs").read_bytes() == b"eligible=true\n"


@pytest.mark.parametrize(
    "change",
    [
        {"updateType": "version-update:semver-minor"},
        {"updateType": "version-update:semver-major"},
        {"updateType": ""},
        {"dependencyName": "unlisted"},
        {"prevVersion": ""},
        {"prevVersion": None},
        {"newVersion": ""},
        {"newVersion": "9.1.1rc1"},
        {"newVersion": "9.1.0"},
        {"prevVersion": "9.1.2"},
        {"newVersion": "10.1.1"},
        {"newVersion": "9.2.1"},
    ],
)
def test_dependabot_configuration_owns_version_and_dependency_policy(tmp_path, payloads, change, run_step):
    result = run_step(payloads, [DEPENDENCY, dict(DEPENDENCY, **change)])
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "review-request").exists()
    assert (tmp_path / "outputs").read_bytes() == b"eligible=true\n"


@pytest.mark.parametrize(
    "change",
    [
        {"packageEcosystem": "github_actions"},
        {"packageEcosystem": "npm"},
        {"packageEcosystem": ""},
        {"packageEcosystem": None},
        {"dependencyName": ""},
        {"dependencyName": None},
    ],
)
def test_one_invalid_group_member_prevents_approval(tmp_path, payloads, change, run_step):
    result = run_step(payloads, [DEPENDENCY, dict(DEPENDENCY, **change)])
    assert_no_approval(tmp_path, result, status=0, diagnostic="missing metadata or unsupported dependency ecosystem")


def test_empty_metadata_cannot_approve(tmp_path, payloads, run_step):
    result = run_step(payloads, [])
    assert_no_approval(tmp_path, result, status=0, diagnostic="missing metadata or unsupported dependency ecosystem")


@pytest.mark.parametrize(
    "field,value", [("filename", ".github/workflows/ci.yml"), ("filename", "src/policy.py"), ("status", "renamed"), ("status", "added"), ("status", "removed")]
)
def test_unexpected_file_on_later_page_prevents_approval(tmp_path, payloads, field, value, run_step):
    payloads["files"][1][0][field] = value
    result = run_step(payloads)
    assert_no_approval(tmp_path, result, status=0, diagnostic="changed files are outside the dependency file policy")


def test_truncated_file_list_cannot_approve(tmp_path, payloads, run_step):
    payloads["pr"]["changed_files"] = 3
    result = run_step(payloads)
    assert_no_approval(tmp_path, result, status=0, diagnostic="changed files are outside the dependency file policy")


@pytest.mark.parametrize("case", ["human", "fork", "base", "closed", "draft", "stale", "unsigned", "human-commit", "wrong-commit"])
def test_untrusted_or_stale_pr_cannot_approve(tmp_path, payloads, case, run_step):
    pr = payloads["pr"]
    commit = payloads["commits"][0][0]
    if case == "human":
        pr["user"]["login"] = "owner"
    elif case == "fork":
        pr["head"]["repo"]["full_name"] = "intruder/repo"
    elif case == "base":
        pr["base"]["ref"] = "other"
    elif case == "closed":
        pr["state"] = "closed"
    elif case == "draft":
        pr["draft"] = True
    elif case == "stale":
        pr["head"]["sha"] = "stale"
    elif case == "unsigned":
        commit["commit"]["verification"]["verified"] = False
    elif case == "human-commit":
        commit["author"]["login"] = "owner"
    else:
        commit["sha"] = "stale"
    result = run_step(payloads)
    diagnostic = (
        "Expected a complete GitHub-signed Dependabot commit chain"
        if case in {"unsigned", "human-commit", "wrong-commit"}
        else "PR identity, target, or head changed"
    )
    assert_no_approval(tmp_path, result, status=1, diagnostic=diagnostic)


def test_additional_commit_cannot_inherit_first_commit_metadata(tmp_path, payloads, run_step):
    payloads["pr"]["commits"] = 2
    payloads["commits"][0].append(deepcopy(payloads["commits"][0][0]))
    result = run_step(payloads)
    assert_no_approval(tmp_path, result, status=0, diagnostic="additional commits are not base merges")


@pytest.fixture
def base_merge(payloads):
    original = payloads["commits"][0][0]
    original["sha"] = ORIGINAL_SHA
    update = deepcopy(original)
    update.update(sha=SHA, author={"login": "maintainer"}, parents=[{"sha": ORIGINAL_SHA}, {"sha": BASE_SHA}])
    payloads["commits"].append([update])
    payloads["pr"]["commits"] = 2
    payloads["comparison"] = {f"{BASE_SHA}...{BASE_SHA}": {"status": "identical", "merge_base_commit": {"sha": BASE_SHA}}}
    payloads["original"] = [{"sha": ORIGINAL_SHA, "files": deepcopy(page)} for page in payloads["files"]]
    return payloads


@pytest.mark.parametrize("scenario", ["fresh", "windows-jq", "posix-jq", "stdin-reading-jq"])
@pytest.mark.parametrize("status", ["identical", "ahead"])
def test_verified_base_merge_preserves_dependabot_update(tmp_path, base_merge, scenario, status, run_step):
    parent = EARLIER_BASE_SHA if status == "ahead" else BASE_SHA
    base_merge["commits"][1][0]["parents"][1]["sha"] = parent
    base_merge["comparison"] = {f"{parent}...{BASE_SHA}": {"status": status, "merge_base_commit": {"sha": parent}}}
    result = run_step(base_merge, scenario=scenario)
    assert result.returncode == 0, result.stderr
    request = (tmp_path / "review-request").read_text(encoding="utf-8")
    assert f"commit_id={SHA}" in request
    assert (tmp_path / "outputs").read_bytes() == b"eligible=true\n"
    assert (tmp_path / "comparisons").read_text(encoding="utf-8").splitlines() == [f"api repos/owner/repo/compare/{parent}...{BASE_SHA}"]


@pytest.mark.parametrize(
    "case,status,diagnostic",
    [
        ("linear", 0, "additional commits are not base merges"),
        ("wrong-first-parent", 0, "additional commits are not base merges"),
        ("extra-parent", 0, "additional commits are not base merges"),
        ("unsigned", 1, "Expected a complete GitHub-signed Dependabot commit chain"),
        ("non-github", 1, "Expected a complete GitHub-signed Dependabot commit chain"),
        ("truncated-commits", 1, "Expected a complete GitHub-signed Dependabot commit chain"),
        ("unrelated-base", 0, "merged parent is not on the current base branch"),
        ("diverged", 0, "merged parent is not on the current base branch"),
        ("behind", 0, "merged parent is not on the current base branch"),
        ("changed-blob", 0, "base merges changed the original Dependabot update"),
        ("missing-blob", 0, "base merges changed the original Dependabot update"),
        ("missing-file", 0, "base merges changed the original Dependabot update"),
        ("wrong-original", 0, "base merges changed the original Dependabot update"),
    ],
)
def test_untrusted_base_updates_do_not_approve(tmp_path, base_merge, case, status, diagnostic, run_step):
    merge = base_merge["commits"][1][0]
    if case == "linear":
        merge["parents"].pop()
    elif case == "wrong-first-parent":
        merge["parents"][0]["sha"] = "f" * 40
    elif case == "extra-parent":
        merge["parents"].append({"sha": "f" * 40})
    elif case == "unsigned":
        merge["commit"]["verification"]["verified"] = False
    elif case == "non-github":
        merge["committer"]["login"] = "maintainer"
    elif case == "unrelated-base":
        base_merge["comparison"][f"{BASE_SHA}...{BASE_SHA}"]["merge_base_commit"]["sha"] = "f" * 40
    elif case in {"diverged", "behind"}:
        base_merge["comparison"][f"{BASE_SHA}...{BASE_SHA}"]["status"] = case
    elif case == "changed-blob":
        base_merge["files"][1][0]["sha"] = "f" * 40
    elif case == "missing-blob":
        del base_merge["files"][1][0]["sha"]
        del base_merge["original"][1]["files"][0]["sha"]
    elif case == "missing-file":
        base_merge["original"].pop()
    elif case == "wrong-original":
        base_merge["original"][1]["sha"] = "f" * 40
    else:
        base_merge["pr"]["commits"] = 3
    result = run_step(base_merge)
    assert_no_approval(tmp_path, result, status=status, diagnostic=diagnostic)


@pytest.mark.parametrize("scenario", ["compare-api-error", "original-api-error"])
def test_base_merge_api_errors_fail_closed(tmp_path, base_merge, scenario, run_step):
    result = run_step(base_merge, scenario=scenario)
    assert_api_failure(result, scenario)
    assert not (tmp_path / "review-request").exists()
    assert not (tmp_path / "outputs").exists()


@pytest.mark.parametrize("merged", [False, True], ids=["direct-update", "base-merge"])
@pytest.mark.parametrize("scenario", ["changed", "retargeted"])
def test_change_before_approval_fails_closed(tmp_path, request, merged, scenario, run_step):
    payloads = request.getfixturevalue("base_merge" if merged else "payloads")
    result = run_step(payloads, scenario=scenario)
    assert_no_approval(tmp_path, result, status=1, diagnostic="PR head, base, or reviewability changed before approval")


@pytest.mark.parametrize("committer", [{"login": "collaborator"}, {"login": "dependabot[bot]"}, None])
def test_verified_signature_requires_github_committer(tmp_path, payloads, committer, run_step):
    commit = payloads["commits"][0][0]
    assert commit["author"]["login"] == "dependabot[bot]"
    assert commit["commit"]["verification"]["verified"] is True
    commit["committer"] = committer
    result = run_step(payloads)
    assert_no_approval(tmp_path, result, status=1, diagnostic="Expected a complete GitHub-signed Dependabot commit chain")


@pytest.mark.parametrize("scenario", ["head-api-error", "rules-api-error", "commits-api-error", "files-api-error", "reviews-api-error", "post-api-error"])
def test_api_failure_fails_closed(tmp_path, payloads, scenario, run_step):
    result = run_step(payloads, scenario=scenario)
    assert_api_failure(result, scenario)
    assert not (tmp_path / "review-request").exists()
    assert not (tmp_path / "outputs").exists()


@pytest.mark.parametrize(
    "state,sha,login,posts",
    [
        ("APPROVED", SHA, "github-actions[bot]", False),
        ("DISMISSED", SHA, "github-actions[bot]", True),
        ("APPROVED", "old", "github-actions[bot]", True),
        ("APPROVED", SHA, "intruder", True),
    ],
)
def test_only_current_bot_approval_suppresses_duplicate(tmp_path, payloads, state, sha, login, posts, run_step):
    payloads["reviews"] = [[{"id": 10, "commit_id": sha, "user": {"login": login}, "state": state}]]
    result = run_step(payloads)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "review-request").exists() is posts
    assert (tmp_path / "outputs").read_text(encoding="utf-8") == "eligible=true\n"


def test_auto_merge_uses_native_rules_and_head_guard(tmp_path, payloads, run_step):
    result = run_step(payloads, step=2)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "merge-request").read_text(encoding="utf-8") == f"pr merge 1 --repo owner/repo --auto --squash --match-head-commit {SHA}\n"


def test_auto_merge_api_errors_propagate(tmp_path, payloads, run_step):
    result = run_step(payloads, step=2, scenario="merge-api-error")
    assert_api_failure(result, "merge-api-error")
    assert not (tmp_path / "merge-request").exists()


def test_privileged_workflow_cannot_run_pr_code_or_merge_ineligible_changes():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["approve"]
    assert "github.event_name == 'pull_request_target'" in job["if"]
    actions = [step["uses"] for step in job["steps"] if "uses" in step]
    assert len(actions) == 1
    assert re.fullmatch(r"dependabot/fetch-metadata@[0-9a-f]{40}", actions[0])
    assert job["steps"][0]["with"]["skip-verification"] is False
    assert job["steps"][0]["with"]["skip-commit-verification"] is False
    assert job["steps"][2]["if"] == "steps.approve.outputs.eligible == 'true'"


@pytest.mark.parametrize(
    "rule,key,value",
    [
        (0, "required_approving_review_count", 0),
        (0, "dismiss_stale_reviews_on_push", False),
        (0, "required_review_thread_resolution", False),
        (1, "strict_required_status_checks_policy", False),
        (1, "required_status_checks", []),
    ],
)
def test_weakened_rules_prevent_approval(tmp_path, payloads, rule, key, value, run_step):
    payloads["rules"][0][rule]["parameters"][key] = value
    result = run_step(payloads)
    assert_no_approval(tmp_path, result, status=1, diagnostic="Require active rulesets")


def test_absent_active_rules_prevent_approval(tmp_path, payloads, run_step):
    payloads["rules"] = [[]]
    result = run_step(payloads)
    assert_no_approval(tmp_path, result, status=1, diagnostic="Require active rulesets")


def test_mixed_version_group_can_be_approved(tmp_path, payloads, run_step):
    second = dict(DEPENDENCY, dependencyName="ruff", updateType="version-update:semver-minor", prevVersion="0.16.8", newVersion="0.17.0")
    result = run_step(payloads, [DEPENDENCY, second])
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "review-request").exists()


def test_repeated_verified_base_merges(tmp_path, base_merge, run_step):
    prior = base_merge["commits"][1][0]
    prior["sha"] = "f" * 40
    prior["parents"][1]["sha"] = EARLIER_BASE_SHA
    base_merge["comparison"][f"{EARLIER_BASE_SHA}...{BASE_SHA}"] = {"status": "ahead", "merge_base_commit": {"sha": EARLIER_BASE_SHA}}
    newest = deepcopy(prior)
    newest.update(sha=SHA, parents=[{"sha": prior["sha"]}, {"sha": BASE_SHA}])
    base_merge["commits"].append([newest])
    base_merge["pr"]["commits"] = 3
    result = run_step(base_merge)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "review-request").exists()
    assert (tmp_path / "comparisons").read_text(encoding="utf-8").splitlines() == [
        f"api repos/owner/repo/compare/{EARLIER_BASE_SHA}...{BASE_SHA}",
        f"api repos/owner/repo/compare/{BASE_SHA}...{BASE_SHA}",
    ]


def test_actions_base_merge_can_be_approved(tmp_path, base_merge, run_step):
    # A group of action/sub-action updates plus a GitHub base merge, as in #52.
    files = [{"filename": name, "status": "modified", "sha": "c" * 40} for name in POLICY["github_actions"]["files"]]
    base_merge["files"] = [files]
    base_merge["original"] = [{"sha": ORIGINAL_SHA, "files": files}]
    dependencies = [
        dict(DEPENDENCY, packageEcosystem="github_actions", dependencyName=name)
        for name in ["codecov/codecov-action", "github/codeql-action/init", "github/codeql-action/analyze"]
    ]
    result = run_step(base_merge, dependencies)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "review-request").exists()


def test_local_actions_policy_covers_repository_workflows():
    caller = yaml.safe_load((ROOT / ".github/workflows/dependabot-auto-merge.yml").read_text(encoding="utf-8"))
    policy = json.loads(caller["jobs"]["approve-and-enable-auto-merge"]["with"]["policy"])
    files = set(policy["github_actions"]["files"])
    assert files == {p.relative_to(ROOT).as_posix() for p in (ROOT / ".github/workflows").glob("*.yml")}
