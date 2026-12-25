# Recovering an unfinished release

Restore the original checkout, tag variable and external handoff before resuming. Run `just release-status` to find the commit-scoped records for this checkout.

## Contents

| [Step 1. Prepare the release PR](#step-1-prepare-the-release-pr) | [Step 2. Publish after the PR is merged](#step-2-publish-after-the-pr-is-merged) |
| --- | --- |
| [1.1 Start the release branch](#11-start-the-release-branch) | [2.1 Check CI and Gitleaks before accepting signed evidence](#21-check-ci-and-gitleaks-before-accepting-signed-evidence) |
| [1.2 Verify metadata and dependencies](#12-verify-metadata-and-dependencies) | [2.2 Tag the reviewed commit](#22-tag-the-reviewed-commit) |
| [1.3 Acquire and back up benchmarks](#13-acquire-and-back-up-benchmarks) | [2.3 Verify the original draft](#23-verify-the-original-draft) |
| [1.4 Review and commit the candidate](#14-review-and-commit-the-candidate) | [2.4 Stage and verify the assets](#24-stage-and-verify-the-assets) |
| [1.5 Run the push gates](#15-run-the-push-gates) | [2.5 Review and publish on GitHub](#25-review-and-publish-on-github) |
| [1.6 Open and merge the release PR](#16-open-and-merge-the-release-pr) | [2.6 Request registry publication](#26-request-registry-publication) |
|  | [2.7 Approve and watch the upload](#27-approve-and-watch-the-upload) |
|  | [2.8 Check the published package](#28-check-the-published-package) |
|  | [2.9 Complete the release](#29-complete-the-release) |

## Step 1: Prepare the release PR

### 1.1 Start the release branch

[Return to 1.1](RELEASING.md#11-start-the-release-branch).

#### Recover the release environment

Inspect `git --no-pager status --short --branch`, the reviewed `uv --version` and `gh auth status`.
Restore the pinned tools and run `just setup` from the release checkout. If setup or authentication is incomplete,
resume at [prepare the environment](RELEASING.md#11-prepare-the-environment). When both pass, continue with
[create the release branch](RELEASING.md#12-create-the-release-branch).

#### Recover after an unintended update

Pause and inspect the checkout, including staged changes.

```bash
uv --version
git --no-pager status --short
git --no-pager diff HEAD -- pyproject.toml uv.lock Cargo.toml Cargo.lock dependency-sources.toml
```

Compare the changed manifests, locks and tools with the reviewed release branch or merge commit, including any prepared release version.
Restore the intended pins and prepared metadata from that record. Restore the exact `uv` required by the reviewed `pyproject.toml` on `PATH`.
Confirm `uv --version`, run `just setup`, then run `just tools-check`. Revalidate any acquisition whose recorded inputs changed.

Resume at the first unfinished [preparation action](RELEASING.md#step-1-prepare-the-release-pr) or
[publication action](RELEASING.md#step-2-publish-after-the-pr-is-merged). Inspect existing branch, tag, draft or registry state before repeating a write.

### 1.2 Verify metadata and dependencies

[Return to 1.2](RELEASING.md#12-verify-metadata-and-dependencies).

#### Recover metadata and notes

Check the current branch, base and prepared files.

```bash
git --no-pager status --short --branch
git --no-pager log -1 --oneline
git --no-pager diff HEAD --stat
```

If the release branch is absent, [create the release branch](RELEASING.md#12-create-the-release-branch).
If it exists at the intended base, reuse it.
If the manifest, lock or citation is incomplete, [update the release metadata](RELEASING.md#13-update-the-release-metadata). If those agree,
[generate the release notes](RELEASING.md#14-generate-the-release-notes) using the prepared date.
When the notes and archives match the intended release, [fetch locked Cargo dependencies](RELEASING.md#15-fetch-locked-cargo-dependencies) for a Cargo
project or [build dependency receipts](RELEASING.md#16-build-dependency-receipts).

#### Recover a dependency download timeout

If `just release-dependency-builds` reports another download attempt, let it finish.
For each PyPI source archive or pinned GitHub release asset, RRT shares a
60-second budget across up to three attempts by default. If the command exits
after a timeout, keep the prepared release files and retry the same step.
For a slow connection, extend the download budget for this run.

```bash
RRT_REGISTRY_TIMEOUT_SECONDS=180 just release-dependency-builds
```

If a redirect is rejected or a SHA-256 digest differs, stop and investigate the
source and its reviewed pin. After the build succeeds, continue with the release checks below.

#### Recover the release checks and candidate commit

For a missing locked Cargo dependency, [fetch locked Cargo dependencies](RELEASING.md#15-fetch-locked-cargo-dependencies) for the affected locked
root. If a build receipt is missing or stale, [build dependency receipts](RELEASING.md#16-build-dependency-receipts) for the reviewed dependency
sources.
With complete receipts, [verify the published dependencies](RELEASING.md#17-verify-the-published-dependencies). If the manifest, lock or dated
changelog disagrees, correct the inconsistent file and [check the release version and date](RELEASING.md#18-check-the-release-version-and-date).
For a failed scientific check, correct the cause and [run the ordinary tests](RELEASING.md#19-run-the-ordinary-tests). Once ordinary correctness
passes, [run the slow scientific tests](RELEASING.md#110-run-the-slow-scientific-tests) if configured.

For a partial index or an uncertain commit, [recover candidate staging and commit](#recover-candidate-staging-and-commit).

### 1.3 Acquire and back up benchmarks

[Return to 1.3](RELEASING.md#13-acquire-and-back-up-benchmarks).

#### Recover the benchmark acquisition

Resume [benchmark acquisition](RELEASING.md#111-acquire-release-benchmarks) at the original HEAD with the same correctness inputs, toolchain,
checkpoint and acquisition owner.
For a paired acquisition, resume from the saved checkpoint.

```bash
just performance-release --resume
```

For a first stable release, repeat the original
`just performance first-release` command with its original `--checkpoint` and `--resume`.
If the repair changed HEAD or a correctness input, preserve the prior evidence and start a fresh acquisition with new checkpoint, raw output and owner
paths.

If measurement finished but promotion failed, keep the original samples. For paired results run
`just performance capture tooling/performance-release.toml --release-intent --promote` against that acquisition.
For a first stable release, use `--retained` with the original payload, manifest and owner paths, omitting `--checkpoint` and `--resume`.
Then [review the promoted benchmark report](RELEASING.md#112-review-the-promoted-benchmark-report).
[Benchmark recovery decisions](https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#release-recovery-decisions)

#### Recover the benchmark README

Run the [README preview](RELEASING.md#113-preview-the-benchmark-readme-changes) against the promoted paired report. If the working copy still needs
those changes, [update the benchmark README](RELEASING.md#114-update-the-benchmark-readme).
If the README already matches, [inspect the candidate changes](RELEASING.md#115-inspect-the-candidate-changes). Keep the original measurements for all
three actions.

### 1.4 Review and commit the candidate

[Return to 1.4](RELEASING.md#14-review-and-commit-the-candidate).

#### Recover candidate staging and commit

Distinguish an incomplete index from a completed commit.

```bash
git --no-pager status --short --untracked-files=all
git --no-pager show --stat HEAD
git --no-pager diff --cached
```

- If the intended paths are unclear, [inspect the candidate changes](RELEASING.md#115-inspect-the-candidate-changes). If entries are missing,
  [stage the reviewed paths](RELEASING.md#116-stage-the-reviewed-paths).
- For a staged path outside the release, `git restore --staged -- PATH` keeps its worktree changes. Restage only the intended changes and
  [review the staged diff](RELEASING.md#117-review-the-staged-diff).
- If the staged diff is complete and HEAD lacks the candidate, [commit the candidate](RELEASING.md#118-commit-the-candidate). If HEAD already contains
  it, confirm the committed diff and a clean checkout before you
  [verify the candidate benchmark evidence](RELEASING.md#119-verify-the-candidate-benchmark-evidence) for a benchmark release or
  [check the publishable package](RELEASING.md#120-check-the-publishable-package) for a package release.

#### Recover the committed candidate

If [benchmark preflight](RELEASING.md#119-verify-the-candidate-benchmark-evidence) reports a mismatch, compare the committed inputs and evidence with
the original acquisition before retrying.
If the package build failed, restore the pinned packaging tools and [check the publishable package](RELEASING.md#120-check-the-publishable-package)
from the clean candidate.
For a change to product behavior, make a separate descriptive commit and revalidate the candidate.

##### Amend an unpushed candidate

Use this only for preparation changes. Check the branch, full SHA, subject and files against the candidate you reviewed.

```bash
git --no-pager status --short --branch
git --no-pager show --stat --format='%H %s' HEAD
git --no-pager ls-remote --heads origin "refs/heads/release/$TAG"
gh pr list --head "release/$TAG" --state all --json number,state,headRefOid
```

Require `release/$TAG` at the intended `chore(release): prepare $TAG` commit. Both remote queries must succeed and return no matches.
Also confirm from your release history that the branch was never pushed. A deleted branch can look absent.
If already pushed or uncertain, [recover the release PR](#recover-the-release-pr) and use a follow-up commit. Do not rewrite published history.

Review every change and stage only the corrected paths. This example assumes the entire README correction belongs in the preparation commit.

```bash
git add -- README.md
git --no-pager diff --cached --check
git --no-pager diff --cached
```

Stop on diagnostics or unexpected changes. Once the index matches your review, preserve the changelog-recognized subject.

```bash
git commit --amend --no-edit
git --no-pager rev-parse HEAD
git --no-pager status --short --untracked-files=all
```

Record the new SHA, confirm the subject is unchanged and require an empty status.
For benchmarks, use the original acquisition, frozen policy and independent digests on this clean amended commit.

```bash
just release-preflight
```

Reuse measurements only after preflight succeeds under the
[evidence reuse rules](https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#release-recovery-decisions).
A README correction can qualify if that exact path was a declared eligible output. On a mismatch, stop and compare the original handoff and bound files.
Restore missing authentic evidence. If measured inputs, the harness or another bound file changed, or the original evidence cannot be recovered,
[acquire fresh benchmarks](RELEASING.md#13-acquire-and-back-up-benchmarks). Never change the original policy to fit the amendment.

Without benchmarks, skip preflight. In both cases [repeat package checks and all push gates](RELEASING.md#15-run-the-push-gates)
on the new SHA, including `just security`, `just ci` and `just review origin/main`.

### 1.5 Run the push gates

[Return to 1.5](RELEASING.md#15-run-the-push-gates).

#### Recover the push gates

Compare HEAD with the commit covered by each gate.

```bash
git --no-pager rev-parse HEAD
git --no-pager status --short --untracked-files=all
```

On unchanged content, resume with the first incomplete gate.
[Run the security checks](RELEASING.md#121-run-the-security-checks), [run local CI](RELEASING.md#122-run-local-ci) or
[review the outgoing changes](RELEASING.md#123-review-the-outgoing-changes).
Correct any findings, repeat affected release checks and run all three gates on the final changes. Once all pass,
[push the release branch](RELEASING.md#124-push-the-release-branch).

### 1.6 Open and merge the release PR

[Return to 1.6](RELEASING.md#16-open-and-merge-the-release-pr).

#### Recover the release PR

```bash
git --no-pager rev-parse HEAD
git --no-pager ls-remote --heads origin "refs/heads/release/$TAG"
gh pr list --head "release/$TAG" --base main --state all --json number,state,url,headRefOid,mergeCommit
```

- If a successful lookup confirms no branch or PR and you know the push never succeeded, [push the reviewed branch](RELEASING.md#124-push-the-release-branch).
- If the remote branch matches HEAD and no PR exists, [open the PR](RELEASING.md#125-open-the-release-pr).
- If its PR is open, [wait for hosted checks and reviews](RELEASING.md#126-wait-for-hosted-checks-and-reviews). Once all required results pass on its
  current head, [merge the release PR](RELEASING.md#127-merge-the-release-pr).
- If it merged, retain its merge SHA and [check out the release commit](RELEASING.md#21-check-out-the-release-commit).
- If the branch changed or the PR closed unmerged, inspect the remote commit and PR history before deciding whether to correct or reopen it.

## Step 2: Publish after the PR is merged

### 2.1 Check CI and Gitleaks before accepting signed evidence

[Return to 2.1](RELEASING.md#21-check-ci-and-gitleaks-before-accepting-signed-evidence).

#### Check out the release commit

To [check out the release commit](RELEASING.md#21-check-out-the-release-commit), inspect the merged PR, including its base branch and full merge SHA,
and compare the SHA with `git --no-pager rev-parse HEAD`.
If `main` has advanced, fetch `origin/main` and use a clean detached checkout of that verified merge SHA.
Keep that commit checked out and skip main synchronization. Resume at
[inspect CI at the merge commit](RELEASING.md#22-wait-for-ci-on-the-merge-commit), then, after the local scan succeeds,
[accept the original evidence](RELEASING.md#23-accept-the-release-evidence).

#### Recover the merge commit scan

If the scan failed or stopped, hold evidence acceptance. Investigate findings privately and resolve scanner errors.
Recheck the clean merge SHA and [return to CI and Gitleaks](RELEASING.md#22-wait-for-ci-on-the-merge-commit).
Repeat the interrupted scan.

```bash
just security-secrets
```

Retain the redacted history and working-tree reports with the SHA. Require successful hosted CI and a successful scan on the same commit.
A source correction needs a reviewed PR and fresh checks for its merge commit.

#### Recover the original signed evidence

Open the original push to `main` at the exact PR merge commit. If jobs or signing are pending,
[wait for CI on the merge commit](RELEASING.md#22-wait-for-ci-on-the-merge-commit).
Return to [accept the evidence](RELEASING.md#23-accept-the-release-evidence) once CI and Gitleaks pass.
After an interrupted initial acceptance, inspect the external commit directory printed by `just release-status`. Before the
final rename, `evidence/` is absent. After the rename, it contains `selection.json`, `acceptance.json` and every original artifact ZIP, even if
the command stopped before reporting success. In either case, rerun `just release-evidence` on the same clean commit.
It completes a missing acceptance or revalidates the saved selection and ZIPs against the live identities. Once verified,
[back up the accepted evidence](RELEASING.md#24-back-up-the-accepted-evidence) before creating the tag.

For damaged or incomplete saved files, wait for all release commands using this handoff to finish. Prepare the **whole original
directory** from an independent backup in a sibling location, move the damaged directory aside, then rename the complete restoration
to `evidence/`. Resume with `just release-evidence` after the restoration is in place.
A changed or expired artifact, signer, or attempt needs a separate maintainer decision to renew evidence.

**Before tagging**, confirm that neither the local nor remote tag exists using the [tag checks below](#reconcile-the-tag-push).
Obtain a complete signed main attempt for the same clean commit and review its run, attempt and artifact identities.
After the maintainer approves renewal, move the entire commit directory printed by `just release-status` to a previously unused
sibling, such as `<commit>-superseded-attempt-2`. Keep its native ZIPs, selection, benchmark acceptance and any other records together.
For benchmark-backed releases, keep the original acquisition directory and independent digests at their selected location.
Run `just release-evidence` to create the new commit directory and verify the native evidence and configured benchmark acceptance.
If benchmark acceptance alone failed, confirm that the selected native attempt is still current and its original artifacts are available and unexpired
on GitHub. Then restore the original acquisition inputs and retry in place.
Review the new acceptance before resuming [tagging](RELEASING.md#25-create-the-annotated-tag).

For an unpublished tag whose draft already exists, check its original tag-push receipt against the renewed selection.
If that attempt-one receipt identifies the old evidence or is unavailable, keep the draft, receipts and transfer for maintainer reconciliation.
For an approved replacement candidate, accept its evidence before pushing its tag. After its original preparation run succeeds,
[stage the replacement draft](RELEASING.md#28-stage-the-prepared-draft). If benchmarks are configured,
[verify the staged benchmarks](RELEASING.md#29-dispatch-benchmark-verification)
before you [inspect the draft](RELEASING.md#211-inspect-the-draft) and [record the review](RELEASING.md#212-record-the-draft-review).

### 2.2 Tag the reviewed commit

[Return to 2.2](RELEASING.md#22-tag-the-reviewed-commit).

#### Reconcile the tag push

```bash
git --no-pager --no-replace-objects rev-parse HEAD
git --no-pager --no-replace-objects show-ref --verify --dereference "refs/tags/$TAG"
git --no-pager ls-remote origin "refs/tags/$TAG" "refs/tags/$TAG^{}"
```

If the local tag is absent and GitHub also confirms absence, resume [tag creation](RELEASING.md#25-create-the-annotated-tag).
Check the tag object on the first line of `show-ref` and the reviewed commit on the line ending in `^{}`. Inspect the annotation with
`git --no-pager --no-replace-objects show --no-patch "refs/tags/$TAG"`. Stop before pushing if either line is missing or the target differs.
If the local tag matches the reviewed commit and the remote is absent, run `just release-evidence` again.
After it succeeds, keep the annotated tag and resume the [explicit tag push](RELEASING.md#26-push-the-annotated-tag).
When the local and remote tag objects and peeled commits match, [wait for draft preparation](RELEASING.md#27-wait-for-draft-preparation).
Preserve any conflicting tag for reconciliation.

##### Renew evidence for a local-only tag

If the saved evidence expired before the push, pause other publishers. Confirm from GitHub that the tag was never pushed,
there is no release or preparation run for it, and the registry version is absent. An unavailable provider or evidence of
an earlier push requires reconciliation with that provider. With maintainer approval, preserve the original annotated object
under a local recovery ref and remove only the original local tag. Run this on the clean reviewed commit.

```bash
(
  set -eu
  remote=$(git ls-remote --refs origin "refs/tags/${TAG:?}")
  test -z "$remote"
  old=$(git rev-parse --verify "refs/tags/$TAG^{tag}")
  test "$(git rev-parse "$old^{commit}")" = "$(git rev-parse HEAD)"
  printf 'create refs/release-recovery/%s/%s %s\ndelete refs/tags/%s %s\n' "$TAG" "$old" "$old" "$TAG" "$old" |
    git update-ref --stdin
)
```

After the transaction succeeds, follow [evidence renewal](#recover-the-original-signed-evidence), retaining the old handoff.
Run `just tag "$TAG"` with the renewed acceptance, inspect its annotation and peeled commit, and push only after revalidation.

### 2.3 Verify the original draft

[Return to 2.3](RELEASING.md#23-verify-the-original-draft).

#### Recover draft preparation

```bash
gh run list --workflow "Prepare GitHub release draft" --event push --branch "$TAG" --commit "$MERGE_SHA" --json databaseId,attempt,status,conclusion
```

Find the original tag-push workflow by tag, commit and event. If it is running, [wait for draft preparation](RELEASING.md#27-wait-for-draft-preparation).
If its writer stopped after creating the draft, use the [original writer records](#recover-staging) to identify the draft.
Once preparation succeeds or the original draft is authenticated for recovery, [stage the prepared draft](RELEASING.md#28-stage-the-prepared-draft).

### 2.4 Stage and verify the assets

[Return to 2.4](RELEASING.md#24-stage-and-verify-the-assets).

#### Recover staging

Read-only GitHub requests retry transient transport errors with backoff. If all attempts fail, keep the current tag and handoff.
For a timeout or missing staging record, resume at [stage the prepared draft](RELEASING.md#28-stage-the-prepared-draft).
Before repeating staging, check the writer and the original handoff.
If a draft was staged before the handoff included `staged-content.sha256`, rerun staging to capture its current title and notes, then inspect and review it.

```bash
just release-stage
```

If the original writer lost the creation response, confirm the original release ID independently from the creation or provider audit record.
Run `just release-stage --recover-draft "$WRITER_RUN_ID" "$ORIGINAL_RELEASE_ID"`. Continue only after staging succeeds.
For a configured benchmark workflow, [dispatch benchmark verification](RELEASING.md#29-dispatch-benchmark-verification) and
[wait for benchmark verification](RELEASING.md#210-wait-for-benchmark-verification). Pass `--recover-draft "$WRITER_RUN_ID" "$ORIGINAL_RELEASE_ID"` to
both review and publication.
The original verify job, handoff and writer journals must still be available. Stop if only a tag or an unauthenticated local receipt survives.
[Original writer records and required gates](https://github.com/acgetchell/research-repo-tools/blob/main/docs/PREPARING_DRAFTS.md#stage-after-the-original-writer-lost-the-creation-response).

If staging fails, resolve its diagnostic against the original handoff before dispatching benchmarks. Once staging succeeds,
[dispatch benchmark verification](RELEASING.md#29-dispatch-benchmark-verification) when configured, or
[inspect the draft](RELEASING.md#211-inspect-the-draft).

Compare the original draft receipt and target ID with the mutable draft. Keep the staging journal, asset inputs, target and transfer together. On
a partial upload, rerun `just release-stage` from the same clean checkout and handoff directory. It confirms already uploaded assets and resumes
missing entries. A competing draft, changed asset ID, changed bytes or additional asset requires reconciliation.

The shipped Justfile keeps this checkout's locked tooling environment under `../release-handoffs/.controllers/`.
`just --evaluate release_environment` prints its path. Keep that directory under the same maintainer's control as the handoff.
Run retries with the same Python, uv, resolver settings and managed Cargo cache. Each process checks the installed files and
dependency sources again before staging. The journal also binds the environment path and the original checkout's inputs.

##### Recover the benchmark dispatch

If dispatch never started, [dispatch benchmark verification](RELEASING.md#29-dispatch-benchmark-verification) after staging succeeds.
For an interrupted response, inspect the saved request and receipt before retrying. With both intact, `just release-benchmarks "$TAG"` prints the original run URL.
If GitHub's dispatch response was lost, preserve `benchmark-dispatch.json` in the commit directory printed by `just release-status`.
Identify the original attempt from the configured benchmark workflow history at the release tag and commit.
Restore the missing `benchmark-dispatch.run.json` with
`just release-benchmarks "$TAG" --recover-run "$BENCHMARK_RUN_ID"`. This command checks the live run and its original inputs against the journal,
restores the receipt, and prints the existing run URL. If multiple runs match the workflow, tag and commit, restore
`benchmark-dispatch.run.json` from an independent backup. Its `run` field is the integer ID returned by the original dispatch.
Its `request_sha256` field is the SHA-256 hex digest of the exact bytes of the local `benchmark-dispatch.json`.
If the fetch or final confirmation job failed, inspect the failed attempt from 2.4.
Require a successful **Confirm exhausted GitHub read retries** marker and no other failure before resuming from the original handoff.

```bash
just release-benchmarks "$TAG" --resume-fetch "$BENCHMARK_RUN_ID"
```

Keep the recovery authorization alongside the original receipts. Review and publication verify the full rerun against the same transfer.
If the command reports that GitHub rejected the rerun, correct the reported problem and repeat the same command with the original run ID.
For an uncertain response, keep the claim and inspect the run on GitHub before retrying.
Hold publication when the workflow cannot establish an exhausted transient read or a content check failed.
[Benchmark workflow receipt format](https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#recover-a-lost-benchmark-dispatch-response)
For a pending run, [wait for benchmark verification](RELEASING.md#210-wait-for-benchmark-verification). Once both `verify` and `confirm-draft` succeed
on the same attempt for the complete transfer, [inspect the draft](RELEASING.md#211-inspect-the-draft) before recording approval.

##### Resume a journal created by the v0.3.5 temporary controller

Keep the original release checkout, lock, handoff and tool versions. Recover the exact controller `VIRTUAL_ENV` from
the first process's logs or a saved environment. Preserve its spelling, including any `..` components between the checkout
and `release-handoffs`. The temporary directory name changes with each isolated invocation.

From the original checkout, set `RRT_ORIGINAL_VENV` to that exact external path and run the following override with the
original v0.3.5 Justfile. uv can recreate the missing environment from the original lock. The controller compares the full
dependency digest before any upload, then verifies the draft's recorded IDs and downloads the matching bytes.

```sh
export RRT_ORIGINAL_VENV='/exact/path/from/the/first/process'
just --set release_controller 'VIRTUAL_ENV="$RRT_ORIGINAL_VENV" uv run --locked --active --only-group tooling --no-build --no-python-downloads --cache-dir ../release-handoffs/.uv-cache python -I -m research_repo_tools' release-stage
```

If recovery itself is interrupted, uv may normalize the path of the recreated environment on its next start.
If that changes the digest, wait for the controller to exit and move only the recreated virtual environment to an unused
sibling directory. Repeat the override so uv recreates it with the original path spelling.

The v1 journal stores only a hash of the dependency observation. If the original environment cannot be identified or the
digest still differs, preserve the journal and draft for reconciliation against the original tag, lock, signed files and
provider asset IDs.

### 2.5 Review and publish on GitHub

[Return to 2.5](RELEASING.md#25-review-and-publish-on-github).

#### Recover GitHub publication

Set `RELEASE_ID` from the original `target.json`. Inspect the release and every page of assets before deciding whether to retry.

```bash
gh api "repos/{owner}/{repo}/releases/$RELEASE_ID" --jq '{id,tag_name,draft,immutable,name,body}'
gh api --paginate "repos/{owner}/{repo}/releases/$RELEASE_ID/assets" --jq '.[] | {id,name,size,digest}'
```

Restore exclusive writer control.
If the mutable draft matches the transfer but review was interrupted, [record the draft review](RELEASING.md#212-record-the-draft-review). If the
recorded review still matches, [publish the GitHub release](RELEASING.md#213-publish-the-github-release).
Hold publication for reconciliation if the release ID, wording or assets differ.

For a GitHub-only release, `just release-publish "$TAG"` with the same review and handoff recognizes an exact immutable release after a lost response.
Once confirmed, [verify a GitHub-only release](RELEASING.md#214-verify-a-github-only-release). For a registry release,
[verify the published event](RELEASING.md#215-verify-the-published-event). If verification failed, [reconcile the receipt](#recover-registry-approval-and-upload).

### 2.6 Request registry publication

[Return to 2.6](RELEASING.md#26-request-registry-publication).

#### Recover registry approval and upload

```bash
gh run view "$PUBLISHED_EVENT_RUN" --attempt 1 --json headBranch,headSha,status,conclusion,jobs
```

Inspect attempt 1 of the original **Verify published GitHub release** (`release.published`) run for the immutable release ID, tag and commit.
A successful first attempt requires its original receipt artifact. A Cargo release with frozen benchmark and signed native acceptance
can recover after setup failed before verification, or after verification succeeded and only receipt retention failed.
When a failed upload stored an artifact, recovery authenticates its identity, bytes and original release and candidate hashes.
Duplicate, expired, conflicting or unverifiable receipts require a publication hold.
Reproduce the crate with the pinned Cargo toolchain from the exact checkout into `TARGET_DIR`, then authenticate the original run.

```bash
cargo package --locked --no-verify --manifest-path "$MANIFEST" --package "$PACKAGE" --target-dir "$TARGET_DIR"
just release-recover-event "$TAG" --run-id "$PUBLISHED_EVENT_RUN" --target-dir "$TARGET_DIR"
```

Keep the immutable release and hold dispatch if the provider cannot establish the original event, verification itself failed,
or any reviewed asset, signed crate or frozen selection differs. Repeating recovery verifies the same records.
A later workflow attempt supplies no independent approval.

If the original attempt is pending, [verify the published event](RELEASING.md#215-verify-the-published-event). Once its receipt verifies,
[confirm Trusted Publishing](RELEASING.md#216-confirm-trusted-publishing). If registration is missing or incorrect,
correct it for the same project, repository, workflow and protected environment before continuing.
If a dispatch may already exist, [reconcile the original upload](#recover-a-pending-or-interrupted-upload) before any retry.
Only for a new request, [dispatch the registry workflow](RELEASING.md#217-dispatch-the-registry-workflow)
and inspect the protected workflow by its selected ID and attempt. For Cargo, compare the archive from the exact tag with the immutable
release crate as described in the
[Cargo publishing contract](https://github.com/acgetchell/research-repo-tools/blob/main/docs/publishing-api.md#cargo-publication-policy).

### 2.7 Approve and watch the upload

[Return to 2.7](RELEASING.md#27-approve-and-watch-the-upload).

#### Recover a pending or interrupted upload

Set `REGISTRY_RUN_ID` from the retained receipt. If the response was lost, follow the receipt recovery instructions below.
Confirm the current attempt, verifier result and deployment state. Never repeat a pending dispatch or an approval already given.

```bash
gh run view "$REGISTRY_RUN_ID" --json headSha,attempt,status,conclusion,jobs
gh api "repos/{owner}/{repo}/actions/runs/$REGISTRY_RUN_ID/pending_deployments" --jq '.[].environment.name'
```

If approval is pending for the verified attempt, reopen that **existing** run and
[approve its protected deployment](RELEASING.md#218-approve-the-protected-deployment).
If the publisher is running, [wait for the registry upload](RELEASING.md#219-wait-for-the-registry-upload) on that attempt. If it stopped or its
outcome is unknown, inspect registry visibility with `just release-registry "$TAG" --expect present`.
For a present version, compare every expected file and checksum. A match resumes [registry verification](RELEASING.md#220-verify-the-registry-files)
without another upload. A mismatch or partial inventory requires maintainer reconciliation.

If the original dispatch reached the publisher, open that run and confirm the publisher has stopped.
From the release repository, confirm the exact version is absent and rerun **all jobs** on that same run.

```bash
just release-registry "$TAG" --expect absent && gh run rerun "${REGISTRY_RUN_ID:?Set the original registry dispatch ID}"
```

Wait for verification to succeed on the new attempt. Follow the URL from `just release-upload "$TAG"` to
[approve that attempt](RELEASING.md#218-approve-the-protected-deployment). The protected job requires verification from its own attempt.

When the exact version is absent and every previous dispatch attempt failed `verify` and skipped `publish`, inspect the latest failed run.
After restoring its prerequisites, pass that run's numeric ID to the recovery command:

```bash
just release-upload "$TAG" "$FAILED_RUN_ID"
```

It checks registry absence and prior job history before requesting a new dispatch. `just release-upload "$TAG"` prints the pending run's URL only
when its ID matches GitHub's saved response to the original request. If the response was lost, wait for the original verification job to
retain its dispatch inputs, then repeat the same command. It compares every input with the request journal and restores the run ID without
another dispatch. Preserve conflicting receipts or inputs for reconciliation. A matching registry checksum resumes
[final verification](RELEASING.md#220-verify-the-registry-files).

If the verification job has finished without retaining its dispatch inputs, restore the original local `.run.json` receipt from a trusted handoff backup.
A failed or canceled job alone cannot establish which inputs GitHub received. Preserve the journal for reconciliation if both receipts are unavailable.
The failed-run command requires failed verification and a skipped publisher in every prior attempt.

##### Retry a rejected dispatch

If GitHub explicitly rejected the workflow dispatch before creating a run (for example, HTTP 401 for an expired credential),
save the response, correct its cause, and recheck the workflow history for the exact tag and commit. For a registry dispatch, also confirm the
version is absent. Coordinate with other publishers before moving the request. Keep the claim in place for timeouts, lost responses, an existing
run receipt, or any uncertainty about whether GitHub accepted the request.

For a confirmed rejection with no new run or receipt, set `REQUEST` to the original journal path printed by the failed command.
Archive that single request in a new directory beside it. Keep the reviewed transfer and all earlier run receipts in place.

```bash
test -f "$REQUEST" && test ! -e "${REQUEST%.json}.run.json" && \
  REJECTED=$(mktemp -d "$(dirname "$REQUEST")/rejected-dispatch.XXXXXX") && \
  mv "$REQUEST" "$REJECTED/"
```

After the move succeeds, repeat the same dispatch command with its original arguments. The archived request and saved response document the rejected attempt.

### 2.8 Check the published package

[Return to 2.8](RELEASING.md#28-check-the-published-package).

#### Recover downstream verification

From the original handoff, repeat verification for the exact tag.

```bash
just release-verify "$TAG"
```

For GitHub only, match the immutable inventory to the review before [completing the release](RELEASING.md#29-complete-the-release).

If registry verification was interrupted, [verify the registry files](RELEASING.md#220-verify-the-registry-files) against the same immutable release
and approved checksums.
If the files match, [test the published package in a fresh consumer](RELEASING.md#221-test-the-published-package-in-a-fresh-consumer). If installation
or the smoke check failed, preserve the failing output,
confirm the index and exact version, then retry in a new empty consumer.

### 2.9 Complete the release

[Return to 2.9](RELEASING.md#29-complete-the-release).

#### Reconcile release records and branch cleanup

If a Zenodo record is pending, [check the Zenodo record if enabled](RELEASING.md#222-check-the-zenodo-record-if-enabled) once the archive is
available. With the required evidence in hand, [record release verification](RELEASING.md#223-record-release-verification).
For interrupted cleanup, recover the recorded head using the merged PR number and compare both branches.

```bash
gh pr view "$PR_NUMBER" --json state,headRefOid,mergeCommit
git --no-pager branch -v --no-abbrev
git --no-pager ls-remote --heads origin "refs/heads/release/$TAG"
```

For a matching branch still present,
[remove the merged local branch](RELEASING.md#224-remove-the-merged-local-branch) or
[remove the merged remote branch](RELEASING.md#225-remove-the-merged-remote-branch) as applicable. An absent branch is already clean. Preserve any
divergent head for review. If Git reports that the local branch is unmerged, inspect its history before removing it.
