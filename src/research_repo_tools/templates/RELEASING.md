# Releasing

Land library and tool updates in a separate maintenance PR **before release preparation**. Run `just update` there. Use the reviewed libraries,
lockfiles and pinned `uv` from preparation through registry verification.
[Recover after an unintended update or mid-release uv change](RECOVERING_RELEASES.md#recover-after-an-unintended-update).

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
git switch -c "release/$TAG"
just update-version "$TAG"
just changelog-release "$TAG"
```

For the first stable release, use `just release-first "$TAG" YYYY-MM-DD` in place of `update-version`. Review the version, citation date,
notes and changelog archives. [Recover metadata and notes](RECOVERING_RELEASES.md#recover-metadata-and-notes).

### 3. Run the release checks and commit

For a root Cargo manifest, populate the managed cache with `just release-cargo-fetch` first. For a nested crate, use
`just release-cargo-fetch --manifest-path "crate/Cargo.toml"` with its configured path. Repeat for each additional locked Cargo root.

```bash
just release-dependency-builds
just release-dependencies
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
just security
just ci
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

Record the local gate results and release tracker in the PR. Wait for all required hosted checks and reviews before merging. Keep its merge commit.
[Recover the release PR](RECOVERING_RELEASES.md#recover-the-release-pr).

## Step 2: Publish after the PR is merged

### 1. Synchronize main and wait for CI

```bash
git switch main && git pull --ff-only origin main
```

#### Inspect CI at the merge commit

Open the CI run for the push to `main` at the release PR's merge commit. Wait for the complete successful attempt, including signing, native
platforms and required security results. Verify its full SHA against `git rev-parse HEAD`.
[Check out the release commit](RECOVERING_RELEASES.md#check-out-the-release-commit).

### 2. Accept the evidence and push the annotated tag

```bash
just release-evidence
```

Check the commit, workflow run, attempt, signer and artifact identities. Keep the exact ZIPs with `selection.json` and `acceptance.json` in
`../release-handoffs/<owner>/<repository>/<tag>/<commit>/evidence/`. When benchmarks are enabled, confirm the selection and acceptance refer to the
original acquisition and reviewed native run.
[Recover the original signed evidence](RECOVERING_RELEASES.md#recover-the-original-signed-evidence).

```bash
just tag "$TAG"
```

Inspect the printed SHA and annotation, then explicitly push the reviewed tag.

```bash
git push origin "refs/tags/$TAG"
```

[Reconcile the tag push](RECOVERING_RELEASES.md#reconcile-the-tag-push).

### 3. Stage the prepared draft

Wait for the original tag-push preparation run to succeed. The stage command retrieves the original tag-push receipt, binds its draft to the
pre-tag selection, and uses its retained staging journal.

```bash
just release-stage
just release-benchmarks "$TAG"
```

Wait for any configured benchmark verification to pass. Keep the captured draft ID, transfer and the original handoff directory.
[Recover staging](RECOVERING_RELEASES.md#recover-staging).

### 4. Review the draft

Open the draft by its captured ID. Read the title, notes and changelog as users will see them. Compare the complete uploaded inventory,
including provider IDs, sizes and SHA-256 digests. Match the signed crate or the wheel and sdist to the approved selection. Include the archived
measurements, policy and acceptance when benchmarks are enabled.
[Inspect the draft and resolve conflicts](RECOVERING_RELEASES.md#recover-staging).

### 5. Publish the GitHub Release

```bash
just release-review "$TAG" release-publish "$TAG"
```

Use a human GitHub CLI session. Keep exclusive control of the draft until publication confirms the reviewed inventory on the immutable release.
[Recover GitHub publication](RECOVERING_RELEASES.md#recover-github-publication).

### 6. Open the run and approve publishing

```bash
just release-upload "$TAG"
```

Open the indicated registry run for the immutable release. After verification succeeds, click **Review deployments**, select the configured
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
