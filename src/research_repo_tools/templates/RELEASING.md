# Releasing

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

## Step 1: Prepare the release PR

### 1. Prepare the environment

From a clean, current `main`, set the intended tag in Bash or zsh. Keep this shell and the reviewed tool versions for the release.

```bash
TAG=vX.Y.Z
just setup
gh auth status
```

Keep the consumer's exact published RRT pin in its manifest, lock and isolated runtime. Configure the native jobs, signing workflow, protected
registry environment and required assets before preparing the release.
[Publication configuration](https://github.com/acgetchell/research-repo-tools/blob/main/docs/publishing-api.md)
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

For a root Cargo manifest, populate the managed cache with `just release-cargo-fetch` first. For a nested crate, use
`just release-cargo-fetch --manifest-path "crate/Cargo.toml"` with its configured path. Repeat for each additional locked Cargo root.

```bash
just release-dependency-builds &&
just release-dependencies &&
just release-version-check
```

Run the project's required slow scientific tests. If benchmarks are enabled, run its release-intent acquisition, promote the report,
and review generated documentation. Retain the acquisition, checkpoints, publication receipt and their independently reviewed digests outside the checkout.
Keep the original acquisition directory available through approval.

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

For projects with an archived benchmark payload assigned to offline preflight, review every in-scope sibling.
[Archived payload review](https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#reviewing-a-large-archived-payload)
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

Open the configured native CI workflow for the push to `main` at the release PR's merge commit. Wait for the complete successful attempt, including the native platforms, signatures and security results required by your evidence policy. Verify its full SHA against `git rev-parse HEAD`.
[Check out the release commit](RECOVERING_RELEASES.md#check-out-the-release-commit).

### 2. Accept the evidence and push the annotated tag

```bash
just release-evidence
```

Check the commit, workflow run, attempt, artifact identities and any required signer. Keep the exact ZIPs with `selection.json` and `acceptance.json` in
`../release-handoffs/<owner>/<repository>/<tag>/<commit>/evidence/`. When benchmarks are enabled, confirm the selection and acceptance refer to the
original acquisition and reviewed native run.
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

Wait for the original tag-push preparation run to succeed. The stage command retrieves the original tag-push receipt, binds its draft to the
pre-tag selection, and uses its retained staging journal.

```bash
just release-stage && just release-benchmarks "$TAG"
```

If a benchmark workflow is configured, wait for its original verification job to succeed. Keep the handoff directory.
Review and publication check that run and its retained dispatch inputs against the staged transfer.
[Recover staging](RECOVERING_RELEASES.md#recover-staging).

If the writer failed after creating the draft, confirm the original numeric release ID from the creation record.
Run `just release-stage --recover-draft "$WRITER_RUN_ID" "$ORIGINAL_RELEASE_ID" && just release-benchmarks "$TAG"`.
Wait for any configured benchmark verification job to succeed and pass the same recovery option to review and publish.
Stop if the original ID, tag-push verification handoff or writer journals cannot be authenticated.

### 4. Review the draft

Open the draft URL printed by staging. Return to the same draft from the retained handoff with this read-only command.

```bash
just release-inspect "$TAG"
```

Check the reported draft ID, tag and commit. Read the title, notes and changelog as users will see them. Compare the complete uploaded inventory,
including provider IDs, sizes and SHA-256 digests. Match the signed crate or the wheel and sdist to the approved selection. Include the archived
measurements, policy and acceptance when benchmarks are enabled.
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

For a registry release, the publish command makes the reviewed draft public. The `release.published` event starts
**Verify published GitHub release**. Wait for the verifier to succeed and retain its receipt.
For a GitHub-only release, omit `registry` from the publishing settings. Configure the consumer's native evidence policy and
required assets. For Python distribution evidence, set `destination = "undecided"` under `[distributions]`. Use the same staging, inspection, review and publication commands. Run `just release-verify "$TAG"` to confirm
the immutable GitHub release. This completes GitHub-only publication.

[Recover GitHub publication](RECOVERING_RELEASES.md#recover-github-publication).

For a Cargo release with frozen benchmark and signed native acceptance, a setup failure before receipt upload can be recovered.
Reproduce the original crate in the pinned Cargo target directory, then run
`just release-recover-event "$TAG" --run-id "$PUBLISHED_EVENT_RUN" --target-dir "$TARGET_DIR"`.
Continue after it authenticates the failed first attempt and immutable inventory.
Stop if the original provider records or frozen acceptance are unavailable.

### 6. Open the run and approve publishing

```bash
just release-upload "$TAG"
```

This command dispatches **Publish to PyPI** or **Publish to crates.io** for the reviewed transfer and verifier receipt, or returns the
existing run if deployment is already pending. Open the indicated registry run. After verification succeeds, click **Review deployments**, select the configured
**crates-io** or **pypi** environment,
then **Approve and deploy**. Wait for the upload to finish. [Recover registry approval and upload](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 7. Verify the published package

```bash
just release-verify "$TAG"
```

For Cargo, check the crates.io checksum against the immutable release crate. For Python, compare the downloaded wheel and sdist with the approved
filenames and hashes. Exercise the exact version in a fresh consumer. Record the package hashes, run and attempt, and consumer result in the
release tracker.
If Zenodo is enabled, check the version-specific date, authors, ORCID, license and DOI against `CITATION.cff`.
Then remove the merged release branch locally and on GitHub. [Recover downstream verification](RECOVERING_RELEASES.md#recover-downstream-verification).
