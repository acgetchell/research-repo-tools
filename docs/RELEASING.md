# Releasing research-repo-tools

Land library and tool updates in a separate maintenance PR **before release preparation**. Run `just update` there. Use the reviewed libraries,
lockfiles and pinned `uv` throughout the release.
[Recover after an unintended update or mid-release uv change](RECOVERING_RELEASES.md#recover-after-an-unintended-update).

## Contents

| [Step 1. Prepare the release PR](#step-1-prepare-the-release-pr) | [Step 2. Publish after the PR is merged](#step-2-publish-after-the-pr-is-merged) |
| --- | --- |
| [1.1 Prepare the environment](#11-prepare-the-environment) | [2.1 Check out the release commit](#21-check-out-the-release-commit) |
| [1.2 Create the release branch](#12-create-the-release-branch) | [2.2 Wait for CI on the merge commit](#22-wait-for-ci-on-the-merge-commit) |
| [1.3 Update the release metadata](#13-update-the-release-metadata) | [2.3 Accept the release evidence](#23-accept-the-release-evidence) |
| [1.4 Generate the release notes](#14-generate-the-release-notes) | [2.4 Back up the accepted evidence](#24-back-up-the-accepted-evidence) |
| [1.5 Build dependency receipts](#15-build-dependency-receipts) | [2.5 Create the annotated tag](#25-create-the-annotated-tag) |
| [1.6 Verify the published dependencies](#16-verify-the-published-dependencies) | [2.6 Push the annotated tag](#26-push-the-annotated-tag) |
| [1.7 Check the release version and date](#17-check-the-release-version-and-date) | [2.7 Wait for draft preparation](#27-wait-for-draft-preparation) |
| [1.8 Inspect the candidate changes](#18-inspect-the-candidate-changes) | [2.8 Stage the prepared draft](#28-stage-the-prepared-draft) |
| [1.9 Stage the reviewed paths](#19-stage-the-reviewed-paths) | [2.9 Inspect the draft](#29-inspect-the-draft) |
| [1.10 Review the staged diff](#110-review-the-staged-diff) | [2.10 Record the draft review](#210-record-the-draft-review) |
| [1.11 Commit the candidate](#111-commit-the-candidate) | [2.11 Publish the GitHub Release](#211-publish-the-github-release) |
| [1.12 Run the security checks](#112-run-the-security-checks) | [2.12 Verify the published event](#212-verify-the-published-event) |
| [1.13 Run local CI](#113-run-local-ci) | [2.13 Confirm Trusted Publishing](#213-confirm-trusted-publishing) |
| [1.14 Review the outgoing changes](#114-review-the-outgoing-changes) | [2.14 Dispatch the registry workflow](#214-dispatch-the-registry-workflow) |
| [1.15 Push the release branch](#115-push-the-release-branch) | [2.15 Approve the protected deployment](#215-approve-the-protected-deployment) |
| [1.16 Open the release PR](#116-open-the-release-pr) | [2.16 Wait for the registry upload](#216-wait-for-the-registry-upload) |
| [1.17 Wait for hosted checks and reviews](#117-wait-for-hosted-checks-and-reviews) | [2.17 Verify the registry files](#217-verify-the-registry-files) |
| [1.18 Merge the release PR](#118-merge-the-release-pr) | [2.18 Test the published package in a fresh consumer](#218-test-the-published-package-in-a-fresh-consumer) |
|  | [2.19 Check the Zenodo record if enabled](#219-check-the-zenodo-record-if-enabled) |
|  | [2.20 Record release verification](#220-record-release-verification) |
|  | [2.21 Remove the merged local branch](#221-remove-the-merged-local-branch) |
|  | [2.22 Remove the merged remote branch](#222-remove-the-merged-remote-branch) |

[Reusable CI evidence](#reusable-ci-evidence)

## Step 1: Prepare the release PR

### 1.1 Prepare the environment

Start from a clean, current `main`. In Bash or zsh, set the intended tag and check access.

```bash
TAG=vX.Y.Z
just setup
gh auth status
```

[Restore the release environment](RECOVERING_RELEASES.md#recover-the-release-environment).

### 1.2 Create the release branch

```bash
git switch -c "release/$TAG"
```

[Check the release branch](RECOVERING_RELEASES.md#recover-metadata-and-notes).

### 1.3 Update the release metadata

```bash
just update-version "$TAG"
```

For the first stable release, use `just release-first "$TAG" YYYY-MM-DD` here. Review the package version, lockfile and citation date.
Check `pyproject.toml`, `uv.lock`, `CITATION.cff`, the README quickstart and the [upgrade examples](UPDATING_DEPENDENCIES.md#shared-python-adoption).

[Recover the prepared version and date](RECOVERING_RELEASES.md#recover-metadata-and-notes).

### 1.4 Generate the release notes

```bash
just changelog-release "$TAG"
```

Review the entry and any rotated changelog archives against the changes included in this release.

[Recover the release notes](RECOVERING_RELEASES.md#recover-metadata-and-notes).

### 1.5 Build dependency receipts

```bash
just release-dependency-builds
```

[Recover a dependency build](RECOVERING_RELEASES.md#recover-the-release-checks-and-candidate-commit).

### 1.6 Verify the published dependencies

```bash
just release-dependencies
```

[Recover dependency verification](RECOVERING_RELEASES.md#recover-the-release-checks-and-candidate-commit).

### 1.7 Check the release version and date

```bash
just release-version-check
```

[Recheck the release metadata](RECOVERING_RELEASES.md#recover-the-release-checks-and-candidate-commit).

### 1.8 Inspect the candidate changes

From the repository root, list all changed paths, including new files and deletions. Inspect unstaged changes and the contents of each new file.

```bash
git --no-pager status --short --untracked-files=all
git --no-pager diff
```

[Identify the intended candidate](RECOVERING_RELEASES.md#recover-candidate-staging-and-commit).

### 1.9 Stage the reviewed paths

Stage the exact paths from the inventory. For example, stage the following files if you reviewed every change in them.

```bash
git add -- pyproject.toml uv.lock CITATION.cff CHANGELOG.md
```

Repeat `git add --` with the paths of any other reviewed files, including new or deleted changelog archives.
Use `git add -p -- PATH` for mixed tracked files. Keep unrelated changes out of the index.

[Reconcile the index](RECOVERING_RELEASES.md#recover-candidate-staging-and-commit).

### 1.10 Review the staged diff

```bash
git --no-pager diff --cached --check
git --no-pager diff --cached
```

Resolve any diagnostics and compare the full staged diff with the reviewed inventory, including new files and deletions.

[Recheck the staged changes](RECOVERING_RELEASES.md#recover-candidate-staging-and-commit).

### 1.11 Commit the candidate

Commit once the index matches the intended release. Keep this subject so the changelog generator recognizes the preparation commit.

```bash
git commit -m "chore(release): prepare $TAG"
```

[Check whether the commit succeeded](RECOVERING_RELEASES.md#recover-candidate-staging-and-commit).

### 1.12 Run the security checks

Run each push gate on the same final candidate, including any corrective changes.

```bash
just security
```

[Recover the security check](RECOVERING_RELEASES.md#recover-the-push-gates).

### 1.13 Run local CI

```bash
just ci
```

This checks package metadata and archive contents and exercises isolated wheel and sdist installations.

[Recover local CI](RECOVERING_RELEASES.md#recover-the-push-gates).

### 1.14 Review the outgoing changes

```bash
just review origin/main
```

[Recover local review](RECOVERING_RELEASES.md#recover-the-push-gates).

### 1.15 Push the release branch

When all three gates pass on the outgoing commit, push it.

```bash
git push -u origin "release/$TAG"
```

[Reconcile the branch push](RECOVERING_RELEASES.md#recover-the-release-pr).

### 1.16 Open the release PR

```bash
gh pr create --base main --head "release/$TAG" --title "chore(release): release $TAG"
```

Include the release tracker and the local gate results in the PR.

[Find the release PR](RECOVERING_RELEASES.md#recover-the-release-pr).

### 1.17 Wait for hosted checks and reviews

Open the PR checks for the final head SHA. Wait for all required jobs, security results and reviews to pass.

[Check the hosted results](RECOVERING_RELEASES.md#recover-the-release-pr).

### 1.18 Merge the release PR

Merge the reviewed PR. Record its number, the full PR head SHA for branch cleanup, and the full merge commit SHA for release validation.

[Check whether the PR merged](RECOVERING_RELEASES.md#recover-the-release-pr).

## Step 2: Publish after the PR is merged

### 2.1 Check out the release commit

From a clean checkout, synchronize `main` and compare its SHA with the recorded merge commit. Continue on that exact commit.

```bash
git switch main && git pull --ff-only origin main && git rev-parse HEAD
```

[Locate the release PR merge commit](RECOVERING_RELEASES.md#check-out-the-release-commit).

### 2.2 Wait for CI on the merge commit

Open **Package checks** for the push to `main` at that SHA. Wait for one complete successful attempt, including Linux, macOS, Windows, signing and
required security results.

[Identify the signed CI attempt](RECOVERING_RELEASES.md#recover-the-original-signed-evidence).

### 2.3 Accept the release evidence

```bash
just release-evidence
```

Check the commit, workflow run and attempt, required signer and artifact identities.
The recipe writes a summary and mirrors it to a matching open release tracker when available.

[Recover the original evidence](RECOVERING_RELEASES.md#recover-the-original-signed-evidence).

### 2.4 Back up the accepted evidence

Use `just release-status` to locate the commit directory. Copy it to an independent backup, preserving the directory layout.
Keep `../release-handoffs/research-repo-tools/<tag>/<commit>/evidence/` intact with its signed validation ZIP, distribution ZIP, `selection.json` and
`acceptance.json`.

[Restore the commit handoff](RECOVERING_RELEASES.md#recover-the-original-signed-evidence).

### 2.5 Create the annotated tag

```bash
just tag "$TAG"
```

The command rechecks the saved evidence, creates the local annotated tag and verifies its peeled commit.
Compare the printed SHA and annotation with the reviewed release. Stop if the command fails.

[Check the local tag](RECOVERING_RELEASES.md#reconcile-the-tag-push).

### 2.6 Push the annotated tag

```bash
git push origin "refs/tags/$TAG"
```

[Reconcile the remote tag](RECOVERING_RELEASES.md#reconcile-the-tag-push).

### 2.7 Wait for draft preparation

In **Prepare GitHub release draft**, wait for the original tag-push run at the release commit to succeed. It uploads the verified distributions and
their promotion attestation.

[Find the original preparation run](RECOVERING_RELEASES.md#recover-draft-preparation).

### 2.8 Stage the prepared draft

```bash
just release-stage
```

Keep the draft URL and complete staged transfer in the original handoff.
RRT stages the wheel, sdist and `release-attestation.json`. Its publishing configuration has no release benchmark workflow.

[Resume staging on the original draft](RECOVERING_RELEASES.md#recover-staging).

### 2.9 Inspect the draft

```bash
just release-inspect "$TAG"
```

Open the draft URL. Check the release ID, tag and commit. Read its title and notes against the changelog, and compare each asset's provider ID, size
and SHA-256 digest with the reviewed evidence.
Match the wheel and sdist to the signed distribution evidence and `release-attestation.json` to their promotion.

[Inspect the staged inventory](RECOVERING_RELEASES.md#recover-staging).

### 2.10 Record the draft review

Once all draft-writing jobs have finished, keep exclusive control of the draft and its assets through publication verification.
GitHub accepts the publish request without an asset-inventory precondition.

```bash
just release-review "$TAG"
```

Confirm that the reviewed release ID and asset IDs, sizes and digests match the draft you inspected.

[Recover the draft review](RECOVERING_RELEASES.md#recover-github-publication).

### 2.11 Publish the GitHub Release

Publish the reviewed draft from the same session.

```bash
just release-publish "$TAG"
```

[Reconcile GitHub publication](RECOVERING_RELEASES.md#recover-github-publication).

### 2.12 Verify the published event

Wait for **Verify published GitHub release** on the original `release.published` event. Retain its verified receipt for this immutable release ID, tag
and commit before registry dispatch.

[Recover the published-event receipt](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 2.13 Confirm Trusted Publishing

In the PyPI settings for `research-repo-tools`, verify that the trusted publisher names `acgetchell/research-repo-tools`, workflow `publish.yml` and
environment `pypi`.

[Check the registry publisher](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 2.14 Dispatch the registry workflow

```bash
just release-upload "$TAG"
```

Open the indicated **Publish to PyPI** run. The command returns the existing run when its deployment is pending.

[Recover the registry dispatch](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 2.15 Approve the protected deployment

After `verify` succeeds on this **Publish to PyPI** attempt, choose **Review deployments**, select **pypi**, then choose **Approve and deploy**.

[Reopen a pending approval](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 2.16 Wait for the registry upload

Wait for the approved run's `publish` job to succeed. Keep the run ID and attempt with the handoff.

[Reconcile an interrupted upload](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 2.17 Verify the registry files

```bash
just release-verify "$TAG"
```

Compare **both** PyPI filenames and SHA-256 digests with the approved wheel and sdist.

[Recover registry verification](RECOVERING_RELEASES.md#recover-downstream-verification).

### 2.18 Test the published package in a fresh consumer

From outside the checkout, install the exact version from public PyPI in an empty project and exercise the installed CLI. Use the
[fresh install commands](RECOVERING_RELEASES.md#verify-pypi-files-and-a-fresh-install) and run the smoke checks listed in the release tracker.

[Resume the clean consumer check](RECOVERING_RELEASES.md#recover-downstream-verification).

### 2.19 Check the Zenodo record if enabled

If the release is archived in Zenodo, compare the version-specific date, authors, ORCID, license and DOI with `CITATION.cff`.

[Recover citation verification](RECOVERING_RELEASES.md#recover-downstream-verification).

### 2.20 Record release verification

Record the immutable release URL, verified filenames and digests, run and attempt, and consumer results applicable to this release. Close the release
tracker once its acceptance criteria pass.

[Complete the release tracker](RECOVERING_RELEASES.md#recover-downstream-verification).

### 2.21 Remove the merged local branch

Switch to `main` and confirm the local release branch still identifies the merged PR head before removing it.

```bash
git branch -d "release/$TAG"
```

[Check local branch cleanup](RECOVERING_RELEASES.md#recover-downstream-verification).

### 2.22 Remove the merged remote branch

If GitHub retained the release branch, set `MERGED_PR_HEAD` to the full PR head SHA recorded at merge. The explicit lease rejects deletion if the
remote branch has advanced.

```bash
release_ref="refs/heads/release/${TAG:?}"
git push --force-with-lease="$release_ref:${MERGED_PR_HEAD:?}" origin ":$release_ref"
```

[Check remote branch cleanup](RECOVERING_RELEASES.md#recover-downstream-verification).

## Reusable CI evidence

The complete main-push attempt signs the distributions and native validation records. Tag preparation signs promotion of the same files.
PyPI verification checks both signatures and the live artifact identities before approval. [Evidence contracts](VERIFYING_RELEASE_EVIDENCE.md)
