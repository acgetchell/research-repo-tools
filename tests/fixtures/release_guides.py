"""Shared checks for the maintainer and exported consumer release guides."""

import re

from research_repo_tools.release_tags import _heading_to_anchor


def _sections(guide: str) -> dict[str, str]:
    return dict(re.findall(r"^### (\d+\.\d+ [^\n]+)\n(.*?)(?=^#{1,3} |\Z)", guide, re.MULTILINE | re.DOTALL))


def _check_candidate_corrections(commit: str, recovery: str) -> None:
    assert "RECOVERING_RELEASES.md#amend-an-unpushed-candidate" in commit
    procedure = recovery.split("##### Amend an unpushed candidate", 1)[1]
    assert "](#recover-the-release-pr)" in procedure
    assert "REUSING_BENCHMARKS.md#release-recovery-decisions" in procedure
    assert "RELEASING.md#15-run-the-push-gates" in procedure
    commands = [
        "git --no-pager show ",
        "git --no-pager ls-remote ",
        "gh pr list ",
        "git add -- ",
        "git --no-pager diff --cached --check\n",
        "git --no-pager diff --cached\n",
        "git commit --amend --no-edit\n",
        "git --no-pager rev-parse HEAD\n",
        "git --no-pager status --short --untracked-files=all\n",
        "just release-preflight\n",
    ]
    position = 0
    for command in commands:
        position = procedure.index("\n" + command, position) + len(command)


def _check_commands(title: str, body: str) -> None:
    blocks = re.findall(r"^```(?:bash|sh)\n(.*?)^```$", body, re.MULTILINE | re.DOTALL)
    assert any(re.search(r"^(?:git|gh|just|cargo|uv) \S", code, re.MULTILINE) for code in blocks), f"Missing command for {title}"


def _check_handoffs(steps: dict[str, str], *, benchmarks: bool) -> None:
    inspections: dict[str, tuple[str, ...]] = {
        "1.6": ('gh pr checks "$PR_NUMBER" --watch', "headRefOid", "mergeCommit"),
        "2.1": ('gh run view "$CI_RUN_ID" --attempt "$CI_ATTEMPT"', 'push --branch main --commit "$MERGE_SHA"'),
        "2.3": ('gh run view "$WRITER_RUN_ID" --attempt', 'push --branch "$TAG" --commit "$MERGE_SHA"'),
        "2.5": ('gh run view "$PUBLISHED_EVENT_RUN" --attempt 1', "published-release", "receipt"),
        "2.6": ('gh run view "$REGISTRY_RUN_ID"', "workflow_dispatch"),
        "2.7": ("pending_deployments", "Review deployments", 'gh run watch "$REGISTRY_RUN_ID" --exit-status', '--attempt "$REGISTRY_ATTEMPT"'),
    }
    if benchmarks:
        inspections["2.4"] = ('gh run view "$BENCHMARK_RUN_ID" --attempt "$BENCHMARK_ATTEMPT"', "`verify`", "`confirm-draft`", "same attempt")
    for number, markers in inspections.items():
        body = steps[number]
        prose = re.sub(r"^```.*?^```$", "", body, flags=re.MULTILINE | re.DOTALL)
        assert re.search(r"\bwait (?:until|for) [^.]*\b(?:pass|succeed|successful)\b", prose, re.IGNORECASE), f"Missing wait condition for {number}"
        for marker in markers:
            assert marker in body, (number, marker)


def check_guide_pair(release: str, recovery: str, *, benchmarks: bool) -> None:
    """Check each navigation target, including pre-consolidation deep links."""
    guides = {"RELEASING.md": release, "RECOVERING_RELEASES.md": recovery}
    anchors = {}
    for name, guide in guides.items():
        prose = re.sub(r"^```[^\n]*\n.*?^```", "", guide, flags=re.MULTILINE | re.DOTALL)
        names = [_heading_to_anchor(title) for title in re.findall(r"^#{1,6} (.*)$", prose, re.MULTILINE)]
        names.extend(re.findall(r'<a id="([^"]+)"></a>', prose))
        assert len(set(names)) == len(names), name
        anchors[name] = set(names)
    for name, guide in guides.items():
        for target, fragment in re.findall(r"\]\((RELEASING\.md|RECOVERING_RELEASES\.md|)#([^)]+)\)", guide):
            assert fragment in anchors[target or name], (name, target, fragment)
    steps = _sections(release)
    recoveries = _sections(recovery)
    assert list(steps) == list(recoveries)
    expected = [f"{phase}.{number}" for phase, count in [(1, 6), (2, 9)] for number in range(1, count + 1)]
    assert re.findall(r"^### (\d+\.\d+) ", release, re.MULTILINE) == expected
    assert re.findall(r"^### (\d+\.\d+) ", recovery, re.MULTILINE) == expected
    contents = [guide.split("## Contents\n", 1)[1].split("\n## ", 1)[0].strip() for guide in guides.values()]
    assert contents[0] == contents[1]
    for title, body in steps.items():
        anchor = _heading_to_anchor(title)
        assert f"[{title}](#{anchor})" in contents[0]
        assert f"](RECOVERING_RELEASES.md#{anchor})" in body, f"Missing recovery link for {title}"
        assert f"](RELEASING.md#{anchor})" in recoveries[title], title
        _check_commands(title, body)
        _check_commands(title, recoveries[title])
    assert "recover-staging" in anchors["RECOVERING_RELEASES.md"]
    titles = dict(zip(expected, steps, strict=True))
    numbered = {number: steps[title] for number, title in titles.items()}
    _check_handoffs(numbered, benchmarks=benchmarks)
    if benchmarks:
        assert {"recover-the-committed-candidate", "recover-the-benchmark-acquisition"} <= anchors["RECOVERING_RELEASES.md"]
        assert {"11-prepare-the-environment", "118-commit-the-candidate", "23-accept-the-release-evidence"} <= anchors["RELEASING.md"]
        _check_candidate_corrections(numbered["1.4"], recoveries[titles["1.4"]])
    evidence = titles["2.1"]
    assert "CI" in evidence and "Gitleaks" in evidence
    body = steps[evidence]
    scan = body.index("```bash\njust security-secrets\n```")
    assert body.index("22-wait-for-ci-on-the-merge-commit") < scan < body.index("just release-evidence\n")
    assert "RELEASING.md#22-wait-for-ci-on-the-merge-commit" in recoveries[evidence]
