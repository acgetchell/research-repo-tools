# Releasing research-repo-tools

<!-- rumdl-configure-file { "MD033": { "allowed-elements": ["a"] } } -->

Land library and tool updates in a separate maintenance PR **before release preparation**. Run `just update` there. Use the reviewed libraries,
lockfiles and pinned `uv` throughout the release.
[Recover after an unintended update or mid-release uv change](RECOVERING_RELEASES.md#recover-after-an-unintended-update).

## Contents

| [Step 1. Prepare the release PR](#step-1-prepare-the-release-pr) | [Step 2. Publish after the PR is merged](#step-2-publish-after-the-pr-is-merged) |
| --- | --- |
| [1.1 Start the release branch](#11-start-the-release-branch) | [2.1 Check CI and Gitleaks before accepting signed evidence](#21-check-ci-and-gitleaks-before-accepting-signed-evidence) |
| [1.2 Verify metadata and dependencies](#12-verify-metadata-and-dependencies) | [2.2 Tag the reviewed commit](#22-tag-the-reviewed-commit) |
| [1.3 Inspect the candidate changes](#13-inspect-the-candidate-changes) | [2.3 Verify the original draft](#23-verify-the-original-draft) |
| [1.4 Review and commit the candidate](#14-review-and-commit-the-candidate) | [2.4 Stage and verify the assets](#24-stage-and-verify-the-assets) |
| [1.5 Run the push gates](#15-run-the-push-gates) | [2.5 Review and publish on GitHub](#25-review-and-publish-on-github) |
| [1.6 Open and merge the release PR](#16-open-and-merge-the-release-pr) | [2.6 Request registry publication](#26-request-registry-publication) |
|  | [2.7 Approve and watch the upload](#27-approve-and-watch-the-upload) |
|  | [2.8 Check the published package](#28-check-the-published-package) |
|  | [2.9 Complete the release](#29-complete-the-release) |

## Step 1: Prepare the release PR

### 1.1 Start the release branch

<a id="11-prepare-the-environment"></a>

Start from a clean, current `main`. In Bash or zsh, set the intended tag and check access.

```bash
TAG=vX.Y.Z
just setup
gh auth status
```

<a id="12-create-the-release-branch"></a>

```bash
git switch -c "release/$TAG"
```

[Recover step 1.1](RECOVERING_RELEASES.md#11-start-the-release-branch).

### 1.2 Verify metadata and dependencies

<a id="13-update-the-release-metadata"></a>

For the first stable release, use `just release-first "$TAG" YYYY-MM-DD` in place of the version update below.

```bash
just update-version "$TAG"
```

Review the package version, lockfile and citation date.
Check `pyproject.toml`, `uv.lock`, `CITATION.cff`, the README quickstart and the [upgrade examples](UPDATING_DEPENDENCIES.md#shared-python-adoption).

<a id="14-generate-the-release-notes"></a>

```bash
just changelog-release "$TAG"
```

Review the entry and any rotated changelog archives against the changes included in this release.

<a id="15-build-dependency-receipts"></a>

Build receipts from the reviewed dependency sources, verify the published dependencies, then check the release version and date.

```bash
just release-dependency-builds
```

<a id="16-verify-the-published-dependencies"></a>

```bash
just release-dependencies
```

<a id="17-check-the-release-version-and-date"></a>

```bash
just release-version-check
```

[Recover step 1.2](RECOVERING_RELEASES.md#12-verify-metadata-and-dependencies).

### 1.3 Inspect the candidate changes

<a id="18-inspect-the-candidate-changes"></a>

From the repository root, list all changed paths, including new files and deletions. Inspect unstaged changes and the contents of each new file.

```bash
git --no-pager status --short --untracked-files=all
git --no-pager diff
```

[Recover step 1.3](RECOVERING_RELEASES.md#13-inspect-the-candidate-changes).

### 1.4 Review and commit the candidate

<a id="19-stage-the-reviewed-paths"></a>

Stage the exact paths from the inventory. For example, stage the following files if you reviewed every change in them.

```bash
git add -- pyproject.toml uv.lock CITATION.cff CHANGELOG.md
```

Repeat `git add --` with the paths of any other reviewed files, including new or deleted changelog archives.
Use `git add -p -- PATH` for mixed tracked files. Keep unrelated changes out of the index.

<a id="110-review-the-staged-diff"></a>

```bash
git --no-pager diff --cached --check
git --no-pager diff --cached
```

Resolve any diagnostics and compare the full staged diff with the reviewed inventory, including new files and deletions.

<a id="111-commit-the-candidate"></a>

Commit once the index matches the intended release. Keep this subject so the changelog generator recognizes the preparation commit.

```bash
git commit -m "chore(release): prepare $TAG"
```

For a correction, follow [preparation corrections](RECOVERING_RELEASES.md#preparation-corrections).

[Recover step 1.4](RECOVERING_RELEASES.md#14-review-and-commit-the-candidate).

### 1.5 Run the push gates

<a id="112-run-the-security-checks"></a>

Run each push gate on the same final candidate, including any corrective changes.

```bash
just security
```

<a id="113-run-local-ci"></a>

```bash
just ci
```

This checks package metadata and archive contents and exercises isolated wheel and sdist installations.

<a id="114-review-the-outgoing-changes"></a>

```bash
just review origin/main
```

[Recover step 1.5](RECOVERING_RELEASES.md#15-run-the-push-gates).

### 1.6 Open and merge the release PR

<a id="115-push-the-release-branch"></a>

When all three gates pass on the outgoing commit, push it.

```bash
git push -u origin "release/$TAG"
```

<a id="116-open-the-release-pr"></a>

```bash
gh pr create --base main --head "release/$TAG" --title "chore(release): release $TAG"
```

Include the release tracker and the local gate results in the PR.

<a id="117-wait-for-hosted-checks-and-reviews"></a>

Set `PR_NUMBER` from the URL returned above. Check the base and head against `main` and the reviewed commit.

```bash
git --no-pager rev-parse HEAD
gh pr view "$PR_NUMBER" --json baseRefName,headRefOid,state,reviewDecision
gh pr checks "$PR_NUMBER" --watch
```

Wait for all required jobs, separate security results and reviews to pass on this head. If pending, keep watching the same PR.
On failure, collect the complete results before correcting the branch. A changed head requires fresh gates and reviews.

<a id="118-merge-the-release-pr"></a>

Merge the reviewed PR on GitHub. Confirm the result by number, even if GitHub deleted the branch.

```bash
gh pr view "$PR_NUMBER" --json state,baseRefName,headRefOid,mergeCommit
```

Require `MERGED` into `main`. Record the PR number, `headRefOid` as `MERGED_PR_HEAD` and `mergeCommit.oid` as `MERGE_SHA`.
Use the full SHAs and set these variables for the remaining steps.

[Recover step 1.6](RECOVERING_RELEASES.md#16-open-and-merge-the-release-pr).

## Step 2: Publish after the PR is merged

### 2.1 Check CI and Gitleaks before accepting signed evidence

<a id="21-check-out-the-release-commit"></a>

Synchronize a clean checkout. If already detached at the verified merge commit, skip the first line.

```bash
git switch main && git pull --ff-only origin main
git --no-pager rev-parse HEAD
git --no-pager status --short --untracked-files=all
```

Require an empty status and the exact `MERGE_SHA` recorded in 1.6.
If `main` advanced, [select the merge commit](RECOVERING_RELEASES.md#check-out-the-release-commit).

<a id="22-wait-for-ci-on-the-merge-commit"></a>

Find the **Package checks** run for the push to `main` from 1.6.

```bash
gh run list --workflow ci.yml --event push --branch main --commit "$MERGE_SHA" --json workflowName,databaseId,attempt,status,conclusion
```

Set `CI_RUN_ID` to its `databaseId` and `CI_ATTEMPT` to the selected attempt.

```bash
gh run view "$CI_RUN_ID" --attempt "$CI_ATTEMPT" --json headSha,attempt,status,conclusion,jobs
```

Wait for one complete successful attempt with Linux, macOS and Windows, signed artifacts and passing security results.
Check security findings separately. While pending, inspect the same run again. Stop on failure, missing signatures or mixed attempts.

Run Gitleaks locally on that same clean merge commit.

```bash
just security-secrets
```

Retain the redacted history and working-tree reports (JSON and SARIF) with the full merge SHA.
Accept evidence only when hosted CI and the local scan both succeed for that SHA.

<a id="23-accept-the-release-evidence"></a>

```bash
just release-evidence
```

Check the commit, workflow run and attempt, required signer and artifact identities.
The recipe writes a summary and mirrors it to a matching open release tracker when available.

<a id="24-back-up-the-accepted-evidence"></a>

Locate the commit directory.

```bash
just release-status
```

Copy it to an independent backup, preserving the directory layout.
Keep `../release-handoffs/research-repo-tools/<tag>/<commit>/evidence/` intact with its signed validation ZIP, distribution ZIP, `selection.json` and
`acceptance.json`.

[Recover step 2.1](RECOVERING_RELEASES.md#21-check-ci-and-gitleaks-before-accepting-signed-evidence).

### 2.2 Tag the reviewed commit

<a id="25-create-the-annotated-tag"></a>

```bash
just tag "$TAG"
```

The command rechecks the saved evidence, creates the local annotated tag and verifies its peeled commit.
Compare the printed SHA and annotation with the reviewed release. Stop if the command fails.

<a id="26-push-the-annotated-tag"></a>

```bash
git push origin "refs/tags/$TAG"
```

[Recover step 2.2](RECOVERING_RELEASES.md#22-tag-the-reviewed-commit).

### 2.3 Verify the original draft

<a id="27-wait-for-draft-preparation"></a>

Find the original draft writer started by the tag push in 2.2. Match the tag and peeled commit. Set `WRITER_RUN_ID` to its `databaseId`.

```bash
gh run list --workflow prepare-release.yml --event push --branch "$TAG" --commit "$MERGE_SHA" --json databaseId,attempt,status,conclusion
```

Set `WRITER_ATTEMPT` to the original attempt (1) or the attempt selected during [preparation recovery](RECOVERING_RELEASES.md#recover-draft-preparation).

```bash
gh run view "$WRITER_RUN_ID" --attempt "$WRITER_ATTEMPT" --json headBranch,headSha,attempt,status,conclusion,jobs
```

Wait for successful `preflight` and `stage` jobs on the original run. Check the wheel, sdist and promotion attestation against the signed selection.
While pending, check the same run again. If missing, ambiguous or failed, reconcile the original writer before staging.
Never push the tag again to start another run.

[Recover step 2.3](RECOVERING_RELEASES.md#23-verify-the-original-draft).

### 2.4 Stage and verify the assets

<a id="28-stage-the-prepared-draft"></a>

```bash
just release-stage
```

Keep the draft URL and complete staged transfer in the original handoff.
RRT stages the wheel, sdist and `release-attestation.json`. Its publishing configuration has no release benchmark workflow.

[Recover step 2.4](RECOVERING_RELEASES.md#24-stage-and-verify-the-assets).

### 2.5 Review and publish on GitHub

<a id="29-inspect-the-draft"></a>

```bash
just release-inspect "$TAG"
```

Open the draft URL. Check the release ID, tag and commit. Read its title and notes against the changelog, and compare each asset's provider ID, size
and SHA-256 digest with the reviewed evidence.
Match the wheel and sdist to the signed distribution evidence and `release-attestation.json` to their promotion.

<a id="210-record-the-draft-review"></a>

Once all draft-writing jobs have finished, keep exclusive control of the draft and its assets through publication verification.
GitHub accepts the publish request without an asset-inventory precondition.

```bash
just release-review "$TAG"
```

Confirm that the reviewed release ID and asset IDs, sizes and digests match the draft you inspected.

<a id="211-publish-the-github-release"></a>

Publish the reviewed draft from the same session.

```bash
just release-publish "$TAG"
```

<a id="212-verify-the-published-event"></a>

Find the original `release.published` event triggered by publication in 2.5.

```bash
gh run list --workflow verify-release.yml --event release --branch "$TAG" --commit "$MERGE_SHA" \
  --json databaseId,attempt,status,conclusion
```

Set `PUBLISHED_EVENT_RUN` to the matching `databaseId`.

```bash
gh run view "$PUBLISHED_EVENT_RUN" --attempt 1 --json headBranch,headSha,attempt,status,conclusion,jobs
```

Wait for `published-release` to succeed on attempt 1. Retain the verified receipt for the immutable release ID, tag and commit.
If pending, keep watching that run. On failure or missing evidence, hold dispatch and
[recover the event](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).
A later attempt cannot supply the original receipt.

[Recover step 2.5](RECOVERING_RELEASES.md#25-review-and-publish-on-github).

### 2.6 Request registry publication

<a id="213-confirm-trusted-publishing"></a>

In the PyPI settings for `research-repo-tools`, verify that the trusted publisher names `acgetchell/research-repo-tools`, workflow `publish.yml` and
environment `pypi`.

<a id="214-dispatch-the-registry-workflow"></a>

```bash
just release-upload "$TAG"
```

If the command verified an already published version, go to [2.8](#28-check-the-published-package).
Otherwise use the returned run, including any existing pending deployment. Set `REGISTRY_RUN_ID` from the **Publish to PyPI** URL.

```bash
gh run view "$REGISTRY_RUN_ID" --json workflowName,event,headBranch,headSha,attempt,status,conclusion,jobs
```

Match `workflow_dispatch`, workflow, tag, commit, reviewed transfer and event receipt. Save the attempt as `REGISTRY_ATTEMPT`.
Wait for `verify` to succeed on that attempt. Keep the original run while pending. On failure or a lost response, recover before retrying.

[Recover step 2.6](RECOVERING_RELEASES.md#26-request-registry-publication).

### 2.7 Approve and watch the upload

<a id="215-approve-the-protected-deployment"></a>

Check the run from 2.6 and its pending environments immediately before approval.

```bash
gh run view "$REGISTRY_RUN_ID" --json headBranch,headSha,attempt,status,conclusion,jobs
gh api "repos/{owner}/{repo}/actions/runs/$REGISTRY_RUN_ID/pending_deployments" --jq '.[].environment.name'
```

Require the selected attempt, successful `verify` and the expected pending environment for this release.
Only then, on that run, choose **Review deployments**, select **pypi** and choose **Approve and deploy** once.
If verification is pending, wait. If already approved or publishing, observe completion without approving again.
Stop if the attempt, commit or environment differs.

<a id="216-wait-for-the-registry-upload"></a>

Watch the approved run and check the selected attempt.

```bash
gh run watch "$REGISTRY_RUN_ID" --exit-status
gh run view "$REGISTRY_RUN_ID" --attempt "$REGISTRY_ATTEMPT" --json headSha,attempt,status,conclusion,jobs
```

Wait until `verify` and `publish` both succeed on the same attempt. Save the run ID and attempt with the handoff.
On failure, a changed attempt or an uncertain upload, check registry visibility before any retry.

[Recover step 2.7](RECOVERING_RELEASES.md#27-approve-and-watch-the-upload).

### 2.8 Check the published package

<a id="217-verify-the-registry-files"></a>

```bash
just release-verify "$TAG"
```

Compare **both** PyPI filenames and SHA-256 digests with the approved wheel and sdist.

<a id="218-test-the-published-package-in-a-fresh-consumer"></a>

From outside the checkout, install the exact version from public PyPI in an empty project and exercise the installed CLI. Use the
[fresh install commands](RECOVERING_RELEASES.md#verify-pypi-files-and-a-fresh-install) and run the smoke checks listed in the release tracker.

[Recover step 2.8](RECOVERING_RELEASES.md#28-check-the-published-package).

### 2.9 Complete the release

<a id="219-check-the-zenodo-record-if-enabled"></a>

If the release is archived in Zenodo, wait for its version record and compare the version-specific date, authors, ORCID, license and DOI with `CITATION.cff`.

<a id="220-record-release-verification"></a>

Record the immutable release URL, verified filenames and digests, run and attempt, and consumer results applicable to this release. Close the release
tracker once its acceptance criteria pass.

<a id="221-remove-the-merged-local-branch"></a>

Switch to `main`. Compare the local and remote branch tips with `MERGED_PR_HEAD` from 1.6.

```bash
git switch main
git --no-pager branch -v --no-abbrev
git --no-pager ls-remote --heads origin "refs/heads/release/$TAG"
```

Skip absent branches and preserve any changed tip for review. Remove the matching local branch.

```bash
git branch -d "release/$TAG"
```

<a id="222-remove-the-merged-remote-branch"></a>

If GitHub retained the release branch, set `MERGED_PR_HEAD` to the full PR head SHA recorded at merge. The explicit lease rejects deletion if the
remote branch has advanced.

```bash
release_ref="refs/heads/release/${TAG:?}"
git push --force-with-lease="$release_ref:${MERGED_PR_HEAD:?}" origin ":$release_ref"
```

[Recover step 2.9](RECOVERING_RELEASES.md#29-complete-the-release).

## Reusable CI evidence

The complete main-push attempt signs the distributions and native validation records. Tag preparation signs promotion of the same files.
PyPI verification checks both signatures and the live artifact identities before approval. [Evidence contracts](VERIFYING_RELEASE_EVIDENCE.md)
