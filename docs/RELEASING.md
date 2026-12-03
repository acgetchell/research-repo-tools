# Releasing research-repo-tools

Land library and tool updates in a separate maintenance PR **before release preparation**. Run `just update` there. Use the reviewed libraries,
lockfiles and pinned `uv` from preparation through registry verification.
[Recover after an unintended update or mid-release uv change](RECOVERING_RELEASES.md#recover-after-an-unintended-update).

## Contents

- [Step 1: Prepare the release PR](#step-1-prepare-the-release-pr)
  - [1. Prepare the environment](#1-prepare-the-environment)
  - [2. Prepare metadata and notes](#2-prepare-metadata-and-notes)
  - [3. Run the release checks and commit](#3-run-the-release-checks-and-commit)
  - [4. Validate the candidate](#4-validate-the-candidate)
  - [5. Open and merge the release PR](#5-open-and-merge-the-release-pr)
- [Step 2: Publish after the PR is merged](#step-2-publish-after-the-pr-is-merged)
  - [1. Synchronize main and wait for CI](#1-synchronize-main-and-wait-for-ci)
  - [2. Accept the evidence and push the annotated tag](#2-accept-the-evidence-and-push-the-annotated-tag)
  - [3. Stage the prepared draft](#3-stage-the-prepared-draft)
  - [4. Review the draft](#4-review-the-draft)
  - [5. Publish the GitHub Release](#5-publish-the-github-release)
  - [6. Open the run and approve publishing](#6-open-the-run-and-approve-publishing)
  - [7. Verify the published package](#7-verify-the-published-package)
- [Reusable CI evidence](#reusable-ci-evidence)

## Step 1: Prepare the release PR

### 1. Prepare the environment

From a clean, current `main`, set the intended tag in Bash or zsh. Keep this shell and the reviewed tool versions for the release.

```bash
TAG=vX.Y.Z
just setup
gh auth status
```

Check the prepared version in `pyproject.toml`, `uv.lock` and `CITATION.cff`. Review the README quickstart and
[upgrade examples](UPDATING_DEPENDENCIES.md#shared-python-adoption) for the new version.
[Recover the release environment](RECOVERING_RELEASES.md#recover-the-release-environment).

### 2. Prepare metadata and notes

```bash
git switch -c "release/$TAG" &&
just update-version "$TAG" &&
just changelog-release "$TAG"
```

For the first stable release, use `just release-first "$TAG" YYYY-MM-DD` in place of `update-version`. Review the version, citation date,
notes and changelog archives. [Recover metadata and notes](RECOVERING_RELEASES.md#recover-metadata-and-notes).

### 3. Run the release checks and commit

```bash
just release-dependency-builds &&
just release-dependencies &&
just release-version-check
```

Review the generated changelog entry, any rotated archives, and package metadata. The complete local CI gate exercises both installed distributions.

Stage the reviewed files, inspect the diff, then commit the candidate.

```bash
git --no-pager diff --cached --check
git --no-pager diff --cached
git commit -m "chore(release): prepare $TAG"
```

[Recover the release checks and candidate commit](RECOVERING_RELEASES.md#recover-the-release-checks-and-candidate-commit).

### 4. Validate the candidate

```bash
just security &&
just ci &&
just review origin/main
```

The package checks cover metadata, archive contents and isolated wheel and sdist installations.
[Recover the push gates](RECOVERING_RELEASES.md#recover-the-push-gates).

### 5. Open and merge the release PR

```bash
git push -u origin "release/$TAG"
```

#### Open the PR

```bash
gh pr create --base main --head "release/$TAG" --title "chore(release): release $TAG"
```

#### Wait for hosted checks and merge

Record the local gate results and release tracker in the PR. Opening or updating the PR starts the pull request checks. Wait for all required hosted checks and reviews before merging. Keep its merge commit.
[Recover the release PR](RECOVERING_RELEASES.md#recover-the-release-pr).

## Step 2: Publish after the PR is merged

### 1. Synchronize main and wait for CI

```bash
git switch main && git pull --ff-only origin main
```

#### Inspect CI at the merge commit

Open **Package checks** for the push to `main` at the release PR's merge commit. Wait for the complete successful attempt, including signing, native
platforms and required security results. Verify its full SHA against `git rev-parse HEAD`.
[Check out the release commit](RECOVERING_RELEASES.md#check-out-the-release-commit).

### 2. Accept the evidence and push the annotated tag

```bash
just release-evidence
```

Check the commit, workflow run, attempt, signer and artifact identities. Keep the exact ZIPs with `selection.json` and `acceptance.json` in
`../release-handoffs/research-repo-tools/<tag>/<commit>/evidence/`. The backup contains both the signed validation ZIP and the distribution ZIP. The
recipe also saves a summary and mirrors it to a matching open release tracker when available.
[Recover the original signed evidence](RECOVERING_RELEASES.md#recover-the-original-signed-evidence).

```bash
just tag "$TAG"
```

The tag command creates the annotated tag locally. Inspect its SHA and annotation, then push it to start **Prepare GitHub release draft**.

```bash
git push origin "refs/tags/$TAG"
```

[Reconcile the tag push](RECOVERING_RELEASES.md#reconcile-the-tag-push).

### 3. Stage the prepared draft

Wait for the original tag-push preparation run to succeed. The original **Prepare GitHub release draft** run stages the verified distributions and their
promotion attestation. The stage command captures the reviewed draft and its complete transfer.

```bash
just release-stage && just release-benchmarks "$TAG"
```

If a benchmark workflow is configured, wait for its original verification job to succeed. Keep the handoff directory.
Review and publication check that run and its retained dispatch inputs against the staged transfer.
[Recover staging](RECOVERING_RELEASES.md#recover-staging).

### 4. Review the draft

Open the draft URL printed by staging. Return to the same draft from the retained handoff with this read-only command.

```bash
just release-inspect "$TAG"
```

Check the reported draft ID, tag and commit. Read the title, notes and changelog as users will see them. Compare the complete uploaded inventory,
including provider IDs, sizes and SHA-256 digests. Match the wheel, source distribution and `release-attestation.json` to the signed evidence.
[Inspect the draft and resolve conflicts](RECOVERING_RELEASES.md#recover-staging).

Before recording approval, wait for all draft-writing jobs to finish. Coordinate with other maintainers so only your GitHub CLI session
can edit the draft or its assets until verification finishes. GitHub accepts the publish request without an asset-inventory precondition.

```bash
just release-review "$TAG"
```

Compare the reviewed release ID, asset IDs, sizes and digests with the draft you inspected.

### 5. Publish the GitHub Release

When you accept the reviewed inventory, publish from the same session.

```bash
just release-publish "$TAG"
```

The publish command makes the reviewed draft public. The `release.published` event starts
**Verify published GitHub release**. Wait for the verifier to succeed and retain its receipt.
[Recover GitHub publication](RECOVERING_RELEASES.md#recover-github-publication).

### 6. Open the run and approve publishing

```bash
just release-upload "$TAG"
```

This command dispatches **Publish to PyPI** for the reviewed transfer and verifier receipt, or returns the existing run
if deployment is already pending. Open that run. After verification succeeds, click **Review deployments**, select the **pypi**
environment on **Publish to PyPI**,
then **Approve and deploy**. Wait for the upload to finish. [Recover registry approval and upload](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 7. Verify the published package

```bash
just release-verify "$TAG"
```

Compare both PyPI filenames and SHA-256 digests with the approved wheel and source distribution. Exercise the exact version in a fresh consumer.
Record the package hashes, run and attempt, and consumer result in the release tracker.
If Zenodo is enabled, check the version-specific date, authors, ORCID, license and DOI against `CITATION.cff`.
Then remove the merged release branch locally and on GitHub. [Recover downstream verification](RECOVERING_RELEASES.md#recover-downstream-verification).

## Reusable CI evidence

The complete main-push attempt signs the distributions and native validation records. Tag preparation signs promotion of the same files.
PyPI verification checks both signatures and the live artifact identities before approval. [Evidence contracts](VERIFYING_RELEASE_EVIDENCE.md)
