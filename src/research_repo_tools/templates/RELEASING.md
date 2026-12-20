# Releasing

Land library and tool updates in a separate maintenance PR **before release preparation**. Run `just update` there. Use the reviewed libraries,
lockfiles and pinned `uv` throughout the release.
[Recover after an unintended update or mid-release uv change](RECOVERING_RELEASES.md#recover-after-an-unintended-update).

Adapt this guide and `RECOVERING_RELEASES.md` together. Use the recipes in your Justfile, the artifact names and destination in your publishing
configuration, and the workflow names and environment in `.github/workflows/`. Keep the tests and benchmark steps your release uses. For GitHub-only
publication, omit `registry` and configure the required assets
and native evidence policy. For Python distribution evidence on this path, set `destination = "undecided"` under `[distributions]`.
[Publication configuration](https://github.com/acgetchell/research-repo-tools/blob/main/docs/publishing-api.md)

## Contents

| [Step 1. Prepare the release PR](#step-1-prepare-the-release-pr) | [Step 2. Publish after the PR is merged](#step-2-publish-after-the-pr-is-merged) |
| --- | --- |
| [1.1 Prepare the environment](#11-prepare-the-environment) | [2.1 Check out the release commit](#21-check-out-the-release-commit) |
| [1.2 Create the release branch](#12-create-the-release-branch) | [2.2 Wait for CI on the merge commit](#22-wait-for-ci-on-the-merge-commit) |
| [1.3 Update the release metadata](#13-update-the-release-metadata) | [2.3 Accept the release evidence](#23-accept-the-release-evidence) |
| [1.4 Generate the release notes](#14-generate-the-release-notes) | [2.4 Back up the accepted evidence](#24-back-up-the-accepted-evidence) |
| [1.5 Fetch locked Cargo dependencies](#15-fetch-locked-cargo-dependencies) | [2.5 Create the annotated tag](#25-create-the-annotated-tag) |
| [1.6 Build dependency receipts](#16-build-dependency-receipts) | [2.6 Push the annotated tag](#26-push-the-annotated-tag) |
| [1.7 Verify the published dependencies](#17-verify-the-published-dependencies) | [2.7 Wait for draft preparation](#27-wait-for-draft-preparation) |
| [1.8 Check the release version and date](#18-check-the-release-version-and-date) | [2.8 Stage the prepared draft](#28-stage-the-prepared-draft) |
| [1.9 Run the ordinary tests](#19-run-the-ordinary-tests) | [2.9 Dispatch benchmark verification](#29-dispatch-benchmark-verification) |
| [1.10 Run the slow scientific tests](#110-run-the-slow-scientific-tests) | [2.10 Wait for benchmark verification](#210-wait-for-benchmark-verification) |
| [1.11 Acquire release benchmarks](#111-acquire-release-benchmarks) | [2.11 Inspect the draft](#211-inspect-the-draft) |
| [1.12 Review the promoted benchmark report](#112-review-the-promoted-benchmark-report) | [2.12 Record the draft review](#212-record-the-draft-review) |
| [1.13 Preview the benchmark README changes](#113-preview-the-benchmark-readme-changes) | [2.13 Publish the GitHub Release](#213-publish-the-github-release) |
| [1.14 Update the benchmark README](#114-update-the-benchmark-readme) | [2.14 Verify a GitHub-only release](#214-verify-a-github-only-release) |
| [1.15 Inspect the candidate changes](#115-inspect-the-candidate-changes) | [2.15 Verify the published event](#215-verify-the-published-event) |
| [1.16 Stage the reviewed paths](#116-stage-the-reviewed-paths) | [2.16 Confirm Trusted Publishing](#216-confirm-trusted-publishing) |
| [1.17 Review the staged diff](#117-review-the-staged-diff) | [2.17 Dispatch the registry workflow](#217-dispatch-the-registry-workflow) |
| [1.18 Commit the candidate](#118-commit-the-candidate) | [2.18 Approve the protected deployment](#218-approve-the-protected-deployment) |
| [1.19 Verify the candidate benchmark evidence](#119-verify-the-candidate-benchmark-evidence) | [2.19 Wait for the registry upload](#219-wait-for-the-registry-upload) |
| [1.20 Check the publishable package](#120-check-the-publishable-package) | [2.20 Verify the registry files](#220-verify-the-registry-files) |
| [1.21 Run the security checks](#121-run-the-security-checks) | [2.21 Test the published package in a fresh consumer](#221-test-the-published-package-in-a-fresh-consumer) |
| [1.22 Run local CI](#122-run-local-ci) | [2.22 Check the Zenodo record if enabled](#222-check-the-zenodo-record-if-enabled) |
| [1.23 Review the outgoing changes](#123-review-the-outgoing-changes) | [2.23 Record release verification](#223-record-release-verification) |
| [1.24 Push the release branch](#124-push-the-release-branch) | [2.24 Remove the merged local branch](#224-remove-the-merged-local-branch) |
| [1.25 Open the release PR](#125-open-the-release-pr) | [2.25 Remove the merged remote branch](#225-remove-the-merged-remote-branch) |
| [1.26 Wait for hosted checks and reviews](#126-wait-for-hosted-checks-and-reviews) |  |
| [1.27 Merge the release PR](#127-merge-the-release-pr) |  |

## Step 1: Prepare the release PR

### 1.1 Prepare the environment

Start from a clean, current `main`. In Bash or zsh, set the intended tag and check access.

```bash
TAG=vX.Y.Z
just setup
gh auth status
```

Confirm the manifest, lock and isolated release jobs use the same published RRT pin.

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

[Recover the prepared version and date](RECOVERING_RELEASES.md#recover-metadata-and-notes).

### 1.4 Generate the release notes

```bash
just changelog-release "$TAG"
```

Review the entry and any rotated changelog archives against the changes included in this release.

[Recover the release notes](RECOVERING_RELEASES.md#recover-metadata-and-notes).

### 1.5 Fetch locked Cargo dependencies

For a Cargo project, fetch each locked root into the managed cache. For a nested manifest, pass `--manifest-path "crate/Cargo.toml"`.

```bash
just release-cargo-fetch
```

[Restore the locked Cargo cache](RECOVERING_RELEASES.md#recover-the-release-checks-and-candidate-commit).

### 1.6 Build dependency receipts

```bash
just release-dependency-builds
```

[Recover a dependency build](RECOVERING_RELEASES.md#recover-the-release-checks-and-candidate-commit).

### 1.7 Verify the published dependencies

```bash
just release-dependencies
```

[Recover dependency verification](RECOVERING_RELEASES.md#recover-the-release-checks-and-candidate-commit).

### 1.8 Check the release version and date

```bash
just release-version-check
```

[Recheck the release metadata](RECOVERING_RELEASES.md#recover-the-release-checks-and-candidate-commit).

### 1.9 Run the ordinary tests

For projects with a declared test inventory, run the ordinary suite. A trusted receipt can satisfy it when the revision, inputs, commands, environment
and toolchain match.

```bash
just test-all --reuse
```

[Recover the ordinary tests](RECOVERING_RELEASES.md#recover-the-release-checks-and-candidate-commit).

### 1.10 Run the slow scientific tests

After ordinary correctness passes, run the project's declared stress and property tests, if configured.

```bash
just test-slow
```

[Recover the slow tests](RECOVERING_RELEASES.md#recover-the-release-checks-and-candidate-commit).

### 1.11 Acquire release benchmarks

For a release without benchmarks, skip to [1.15, candidate inspection](#115-inspect-the-candidate-changes). For a first stable release, follow the
[first-release procedure](https://github.com/acgetchell/research-repo-tools/blob/main/docs/candidate-reuse-api.md#first-stable-release).
Use `just performance first-release` with the unscheduled suite, report configuration, payload, manifest and owner paths. Supply `--checkpoint` so the
acquisition can resume.

For a successor with a configured release series, run the prepared acquisition.

```bash
just performance-release
```

Retain the original checkpoint, acquisition directory, raw samples and digests through publication.

[Resume the original acquisition](RECOVERING_RELEASES.md#recover-the-benchmark-acquisition).

### 1.12 Review the promoted benchmark report

Check the promoted report against the retained samples, workloads, toolchain and measured source. For a first release, review its current-only report
and continue with [candidate inspection](#115-inspect-the-candidate-changes).
For a paired release with a configured README, continue with the [README preview](#113-preview-the-benchmark-readme-changes). Otherwise continue with
[candidate inspection](#115-inspect-the-candidate-changes).

[Recover report promotion](RECOVERING_RELEASES.md#recover-the-benchmark-acquisition).

### 1.13 Preview the benchmark README changes

```bash
just performance-readme --preview
```

Compare the proposed changes with the promoted report.

[Recover the README preview](RECOVERING_RELEASES.md#recover-the-benchmark-readme).

### 1.14 Update the benchmark README

```bash
just performance-readme
```

Check the README diff against the preview.

[Resume the README update](RECOVERING_RELEASES.md#recover-the-benchmark-readme).

### 1.15 Inspect the candidate changes

From the repository root, list all changed paths, including new files and deletions. Inspect unstaged changes and the contents of each new file.

```bash
git --no-pager status --short --untracked-files=all
git --no-pager diff
```

[Identify the intended candidate](RECOVERING_RELEASES.md#recover-candidate-staging-and-commit).

### 1.16 Stage the reviewed paths

Stage the exact paths from the inventory. For example, stage the following files if you reviewed every change in them.

```bash
git add -- CITATION.cff CHANGELOG.md
```

Repeat `git add --` with the paths of any other reviewed files, including new or deleted changelog archives.
Include the reviewed manifest, lockfile, benchmark records, promoted report and README changes that belong in the candidate.
Use `git add -p -- PATH` for mixed tracked files. Keep unrelated changes out of the index.

[Reconcile the index](RECOVERING_RELEASES.md#recover-candidate-staging-and-commit).

### 1.17 Review the staged diff

```bash
git --no-pager diff --cached --check
git --no-pager diff --cached
```

Resolve any diagnostics and compare the full staged diff with the reviewed inventory, including new files and deletions.

[Recheck the staged changes](RECOVERING_RELEASES.md#recover-candidate-staging-and-commit).

### 1.18 Commit the candidate

Commit once the index matches the intended release. Keep this subject so the changelog generator recognizes the preparation commit.

```bash
git commit -m "chore(release): prepare $TAG"
```

[Check whether the commit succeeded](RECOVERING_RELEASES.md#recover-candidate-staging-and-commit).

### 1.19 Verify the candidate benchmark evidence

For a benchmark-backed release, verify the retained acquisition against the clean candidate commit.

```bash
just release-preflight
```

[Recover benchmark preflight](RECOVERING_RELEASES.md#recover-the-committed-candidate).

### 1.20 Check the publishable package

For a Cargo release, check the publishable crate.

```bash
just publish-check
```

For Python, use the project's packaging recipes to build and check the wheel and sdist.

[Recover the package check](RECOVERING_RELEASES.md#recover-the-committed-candidate).

### 1.21 Run the security checks

Run each push gate on the same final candidate, including any corrective changes.

```bash
just security
```

[Recover the security check](RECOVERING_RELEASES.md#recover-the-push-gates).

### 1.22 Run local CI

```bash
just ci
```

[Recover local CI](RECOVERING_RELEASES.md#recover-the-push-gates).

### 1.23 Review the outgoing changes

```bash
just review origin/main
```

For archived benchmark payloads assigned to offline preflight, review every in-scope sibling.
[Archived payload review](https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#reviewing-a-large-archived-payload)

[Recover local review](RECOVERING_RELEASES.md#recover-the-push-gates).

### 1.24 Push the release branch

When all three gates pass on the outgoing commit, push it.

```bash
git push -u origin "release/$TAG"
```

[Reconcile the branch push](RECOVERING_RELEASES.md#recover-the-release-pr).

### 1.25 Open the release PR

```bash
gh pr create --base main --head "release/$TAG" --title "chore(release): release $TAG"
```

Include the release tracker and the local gate results in the PR.

[Find the release PR](RECOVERING_RELEASES.md#recover-the-release-pr).

### 1.26 Wait for hosted checks and reviews

Open the PR checks for the final head SHA. Wait for all required jobs, security results and reviews to pass.

[Check the hosted results](RECOVERING_RELEASES.md#recover-the-release-pr).

### 1.27 Merge the release PR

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

Open the configured native CI workflow for the push to `main` at that SHA. Wait for one complete successful attempt with the native platforms,
signatures and security results required by the evidence policy.

[Identify the signed CI attempt](RECOVERING_RELEASES.md#recover-the-original-signed-evidence).

### 2.3 Accept the release evidence

```bash
just release-evidence
```

Check the commit, workflow run and attempt, required signer and artifact identities.
When benchmarks are enabled, check that the acceptance identifies the original acquisition and reviewed native run.

[Recover the original evidence](RECOVERING_RELEASES.md#recover-the-original-signed-evidence).

### 2.4 Back up the accepted evidence

Use `just release-status` to locate the commit directory. Copy it to an independent backup, preserving the directory layout.
Keep every original evidence ZIP with `evidence/selection.json` and `evidence/acceptance.json`. For benchmark-backed releases, also preserve the
original acquisition, candidate policy and benchmark acceptance.

[Restore the commit handoff](RECOVERING_RELEASES.md#recover-the-original-signed-evidence).

### 2.5 Create the annotated tag

```bash
just tag "$TAG"
```

The command rechecks the saved evidence, creates the local annotated tag and verifies its peeled commit.
Compare the printed SHA and annotation with the reviewed release. Stop if the command fails.
For a benchmark-backed release, you can also supply `--acceptance "$HANDOFF/acceptance.json"`
with `HANDOFF` set to the commit directory printed by `just release-status`. The separate
`evidence/acceptance.json` records the native CI backup.

[Check the local tag](RECOVERING_RELEASES.md#reconcile-the-tag-push).

### 2.6 Push the annotated tag

```bash
git push origin "refs/tags/$TAG"
```

[Reconcile the remote tag](RECOVERING_RELEASES.md#reconcile-the-tag-push).

### 2.7 Wait for draft preparation

Wait for the configured draft writer on the original tag push. Confirm the tag and commit and retain its authenticated draft receipt.

[Find the original preparation run](RECOVERING_RELEASES.md#recover-draft-preparation).

### 2.8 Stage the prepared draft

```bash
just release-stage
```

Keep the draft URL and complete staged transfer in the original handoff.
Staging binds the original draft to the pre-tag selection. Include the retained benchmark archive and its policy and acceptance records when
configured. After staging succeeds, [dispatch benchmark verification](#29-dispatch-benchmark-verification) if configured. Otherwise,
[inspect the draft](#211-inspect-the-draft).

[Resume staging on the original draft](RECOVERING_RELEASES.md#recover-staging).

### 2.9 Dispatch benchmark verification

Only after `just release-stage` succeeds for this transfer, dispatch the configured benchmark workflow.

```bash
just release-benchmarks "$TAG"
```

Keep the returned run ID with the staged transfer.

[Find the benchmark dispatch](RECOVERING_RELEASES.md#recover-the-benchmark-dispatch).

### 2.10 Wait for benchmark verification

Wait for `verify` and then `confirm-draft` to succeed for this staged transfer. Review and publication check the run, its hosted dispatch inputs
and both job identities from that attempt.

[Recover the original benchmark result](RECOVERING_RELEASES.md#recover-the-benchmark-dispatch).

### 2.11 Inspect the draft

```bash
just release-inspect "$TAG"
```

Open the draft URL. Check the release ID, tag and commit. Read its title and notes against the changelog, and compare each asset's provider ID, size
and SHA-256 digest with the reviewed evidence.
Match the signed crate or wheel and sdist to the approved selection. Include the archived measurements, policy and acceptance when benchmarks are enabled.

[Inspect the staged inventory](RECOVERING_RELEASES.md#recover-staging).

### 2.12 Record the draft review

Once all draft-writing jobs have finished, keep exclusive control of the draft and its assets through publication verification.
GitHub accepts the publish request without an asset-inventory precondition.

```bash
just release-review "$TAG"
```

Confirm that the reviewed release ID and asset IDs, sizes and digests match the draft you inspected.

[Recover the draft review](RECOVERING_RELEASES.md#recover-github-publication).

### 2.13 Publish the GitHub Release

Publish the reviewed draft from the same session.

```bash
just release-publish "$TAG"
```

For GitHub-only publication, [verify the immutable release](#214-verify-a-github-only-release). For a registry release,
[verify the published event](#215-verify-the-published-event).

[Reconcile GitHub publication](RECOVERING_RELEASES.md#recover-github-publication).

### 2.14 Verify a GitHub-only release

For GitHub-only publication, run `just release-verify "$TAG"` against the immutable GitHub Release and reviewed inventory.
[Check the Zenodo record](#222-check-the-zenodo-record-if-enabled) if enabled, then
[record the GitHub verification](#223-record-release-verification).

[Reconcile the immutable release](RECOVERING_RELEASES.md#recover-github-publication).

### 2.15 Verify the published event

Wait for **Verify published GitHub release** on the original `release.published` event. Retain its verified receipt for this immutable release ID, tag
and commit before registry dispatch.

[Recover the published-event receipt](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 2.16 Confirm Trusted Publishing

In the package's PyPI or crates.io settings, confirm the trusted publisher matches the repository, workflow filename and protected GitHub environment.
The template defaults are `publish.yml` with `pypi`, or `publish-crates.yml` with `crates-io`.

[Check the registry publisher](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 2.17 Dispatch the registry workflow

```bash
just release-upload "$TAG"
```

Open the indicated **Publish to PyPI** or **Publish to crates.io** run for the reviewed transfer and verifier receipt. The command returns the
existing run when its deployment is pending.

[Recover the registry dispatch](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 2.18 Approve the protected deployment

After `verify` succeeds on this attempt, choose **Review deployments**, select the configured **pypi** or **crates-io** environment, then choose
**Approve and deploy**.

[Reopen a pending approval](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 2.19 Wait for the registry upload

Wait for the approved run's `publish` job to succeed. Keep the run ID and attempt with the handoff.

[Reconcile an interrupted upload](RECOVERING_RELEASES.md#recover-registry-approval-and-upload).

### 2.20 Verify the registry files

```bash
just release-verify "$TAG"
```

For PyPI, compare both filenames and SHA-256 digests with the approved wheel and sdist. For crates.io, compare the registry checksum with the
immutable crate asset.

[Recover registry verification](RECOVERING_RELEASES.md#recover-downstream-verification).

### 2.21 Test the published package in a fresh consumer

Create a clean consumer outside the checkout using the supported toolchain. For Python, install the exact `package==X.Y.Z` from PyPI and exercise its
public API or CLI. For Cargo, resolve the exact `=X.Y.Z` crate from crates.io and build it with the supported features.

[Resume the clean consumer check](RECOVERING_RELEASES.md#recover-downstream-verification).

### 2.22 Check the Zenodo record if enabled

If the release is archived in Zenodo, compare the version-specific date, authors, ORCID, license and DOI with `CITATION.cff`.

[Recover citation verification](RECOVERING_RELEASES.md#recover-downstream-verification).

### 2.23 Record release verification

Record the immutable release URL, verified filenames and digests, run and attempt, and consumer results applicable to this release. Close the release
tracker once its acceptance criteria pass.

[Complete the release tracker](RECOVERING_RELEASES.md#recover-downstream-verification).

### 2.24 Remove the merged local branch

Switch to `main` and confirm the local release branch still identifies the merged PR head before removing it.

```bash
git branch -d "release/$TAG"
```

[Check local branch cleanup](RECOVERING_RELEASES.md#recover-downstream-verification).

### 2.25 Remove the merged remote branch

If GitHub retained the release branch, set `MERGED_PR_HEAD` to the full PR head SHA recorded at merge. The explicit lease rejects deletion if the
remote branch has advanced.

```bash
release_ref="refs/heads/release/${TAG:?}"
git push --force-with-lease="$release_ref:${MERGED_PR_HEAD:?}" origin ":$release_ref"
```

[Check remote branch cleanup](RECOVERING_RELEASES.md#recover-downstream-verification).
