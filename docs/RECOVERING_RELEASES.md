# Recovering an unfinished release

<!-- rumdl-configure-file { "MD033": { "allowed-elements": ["details", "summary"] } } -->

For a new research-repo-tools release, start with the [release checklist](RELEASING.md).
To resume from the observed state, [choose the recovery path](#choose-the-recovery-path).
If you use the shared tools in another repository, see [consumer workflows](#consumer-workflows).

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
Confirm `uv --version`, run `just setup`, then rerun the pinned environment check with `uv lock --check`. Revalidate any acquisition whose
recorded inputs changed.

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
When the notes and archives match the intended release, [build dependency receipts](RELEASING.md#15-build-dependency-receipts).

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

If a build receipt is missing or stale, [build dependency receipts](RELEASING.md#15-build-dependency-receipts) for the reviewed dependency sources.
With complete receipts, [verify the published dependencies](RELEASING.md#16-verify-the-published-dependencies). If the manifest, lock or dated
changelog disagrees, correct the inconsistent file and [check the release version and date](RELEASING.md#17-check-the-release-version-and-date).

For a partial index or an uncertain commit, [recover candidate staging and commit](#recover-candidate-staging-and-commit).

### 1.3 Inspect the candidate changes

[Return to 1.3](RELEASING.md#13-inspect-the-candidate-changes).

If changes are missing from the review, compare the worktree and index with HEAD and check new files separately.

```bash
git --no-pager status --short --untracked-files=all
git --no-pager diff HEAD
```

Reconcile each path with the version update, generated notes and any rotated archives.
If some paths were already staged, [inspect the index](#recover-candidate-staging-and-commit) before continuing.

### 1.4 Review and commit the candidate

[Return to 1.4](RELEASING.md#14-review-and-commit-the-candidate).

#### Recover candidate staging and commit

Distinguish an incomplete index from a completed commit.

```bash
git --no-pager status --short --untracked-files=all
git --no-pager show --stat HEAD
git --no-pager diff --cached
```

- If the intended paths are unclear, [inspect the candidate changes](RELEASING.md#18-inspect-the-candidate-changes). If entries are missing,
  [stage the reviewed paths](RELEASING.md#19-stage-the-reviewed-paths).
- For a staged path outside the release, `git restore --staged -- PATH` keeps its worktree changes. Restage only the intended changes and
  [review the staged diff](RELEASING.md#110-review-the-staged-diff).
- If the staged diff is complete and HEAD lacks the candidate, [commit the candidate](RELEASING.md#111-commit-the-candidate). If HEAD already contains
  it, confirm the committed diff and a clean checkout before you [run the security checks](RELEASING.md#112-run-the-security-checks).

#### Preparation corrections

If the notes generator failed after the version update, fix its reported
prerequisite and rerun `just changelog-release "$TAG"`. It uses the prepared
citation date. To deliberately change that date, run
`just update-version "$TAG" --date YYYY-MM-DD` first.
[Metadata](UPDATING_RELEASE_METADATA.md) · [Changelog generation](GENERATING_CHANGELOGS.md)

Check the commit, remote branch and PR history before correcting the candidate.

```bash
git --no-pager show --stat HEAD
git --no-pager ls-remote --heads origin "refs/heads/release/$TAG"
gh pr list --head "release/$TAG" --state all --json number,state,headRefOid
```

Amend the preparation commit only for a preparation change on a branch you know was never pushed. Keep its subject.
For a pushed candidate, use a follow-up commit. Commit a user-facing fix with a descriptive subject before
regenerating the notes. Review any changed notes and commit them as
`chore(release): prepare $TAG notes`. Repeat the affected release checks and
the [push gates](RELEASING.md#112-run-the-security-checks) on the final content.
For a corrective push, first collect all checks and reviews on the existing PR
head as described in [repository validation](../AGENTS.md#validation).

If tag preflight reports a stale external tool or dependency receipt, fix it
and retry the same reviewed SHA. A tracked correction needs a reviewed PR
and complete main CI on its merge commit. If the old tag is already on GitHub,
use the [replacement procedure](#replace-an-unpublished-candidate).

### 1.5 Run the push gates

[Return to 1.5](RELEASING.md#15-run-the-push-gates).

#### Recover the push gates

Compare HEAD with the commit covered by each gate.

```bash
git --no-pager rev-parse HEAD
git --no-pager status --short --untracked-files=all
```

On unchanged content, resume with the first incomplete gate.
[Run the security checks](RELEASING.md#112-run-the-security-checks), [run local CI](RELEASING.md#113-run-local-ci) or
[review the outgoing changes](RELEASING.md#114-review-the-outgoing-changes).
Correct any findings, repeat affected release checks and run all three gates on the final changes. Once all pass,
[push the release branch](RELEASING.md#115-push-the-release-branch).

### 1.6 Open and merge the release PR

[Return to 1.6](RELEASING.md#16-open-and-merge-the-release-pr).

#### Recover the release PR

```bash
git --no-pager rev-parse HEAD
git --no-pager ls-remote --heads origin "refs/heads/release/$TAG"
gh pr list --head "release/$TAG" --base main --state all --json number,state,url,headRefOid,mergeCommit
```

- If a successful lookup confirms no branch or PR and you know the push never succeeded, [push the reviewed branch](RELEASING.md#115-push-the-release-branch).
- If the remote branch matches HEAD and no PR exists, [open the PR](RELEASING.md#116-open-the-release-pr).
- If its PR is open, [wait for hosted checks and reviews](RELEASING.md#117-wait-for-hosted-checks-and-reviews). Once all required results pass on its
  current head, [merge the release PR](RELEASING.md#118-merge-the-release-pr).
- If it merged, retain its merge SHA and [check out the release commit](RELEASING.md#21-check-out-the-release-commit).
- If the branch changed or the PR closed unmerged, inspect the remote commit and PR history before deciding whether to correct or reopen it.

## Step 2: Publish after the PR is merged

### 2.1 Check CI and Gitleaks before accepting signed evidence

[Return to 2.1](RELEASING.md#21-check-ci-and-gitleaks-before-accepting-signed-evidence).

#### Check out the release commit

If `main` has moved ahead, use a clean checkout and the `PR_NUMBER` recorded in 1.6.
For a replacement candidate, use the merged corrective PR's number.

```bash
git fetch origin main &&
  git switch --detach "$(gh pr view "$PR_NUMBER" --json state,baseRefName,mergeCommit \
    --jq 'select(.state == "MERGED" and .baseRefName == "main") | .mergeCommit.oid')"
```

This selects the PR's merge commit and leaves your local `main` where it is.
Return to [check out the release commit](RELEASING.md#21-check-out-the-release-commit) to confirm the selected SHA. Keep that commit checked out and
skip main synchronization. Resume at [inspect CI at the merge commit](RELEASING.md#22-wait-for-ci-on-the-merge-commit), then, after the local scan succeeds,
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
A changed or expired artifact, signer, or attempt needs a separate maintainer decision.
Follow the [evidence renewal procedure](#artifact-retention-and-recovery-window) to preserve the old handoff.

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
If the local tag matches the reviewed commit and the remote is absent, rerun `just release-evidence`. After it succeeds, resume the
[explicit tag push](RELEASING.md#26-push-the-annotated-tag).
When the local and remote tag objects and peeled commits match, [wait for draft preparation](RELEASING.md#27-wait-for-draft-preparation).
Preserve any conflicting tag for reconciliation.

### 2.3 Verify the original draft

[Return to 2.3](RELEASING.md#23-verify-the-original-draft).

#### Recover draft preparation

```bash
gh run list --workflow prepare-release.yml --event push --branch "$TAG" --commit "$MERGE_SHA" --json databaseId,attempt,status,conclusion
```

If the original tag-push run is pending, [wait for draft preparation](RELEASING.md#27-wait-for-draft-preparation).
[Inspect the original runs](#inspect-the-original-runs) if its identity is unclear.
If the run timed out before draft creation, [recover preparation](#preparation-timed-out-waiting-for-main-ci). If a write was interrupted,
[reconcile the original draft](#draft-creation-or-upload-failed). Once preparation succeeds,
[stage the prepared draft](RELEASING.md#28-stage-the-prepared-draft).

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

When staging succeeds, use its draft URL or [inspect the retained draft](RELEASING.md#29-inspect-the-draft).

Check the original tag-push run, draft ID and every asset. If preparation failed or an upload outcome is uncertain,
[reconcile the original draft](#draft-creation-or-upload-failed) before retrying. Once preparation succeeded, rerun `just release-stage` with the
same handoff. Confirm all three assets match the original signed files.
Once the complete transfer is retained and required checks pass, [review the draft](RELEASING.md#210-record-the-draft-review).

### 2.5 Review and publish on GitHub

[Return to 2.5](RELEASING.md#25-review-and-publish-on-github).

#### Recover GitHub publication

Set `RELEASE_ID` from the original `target.json`. Inspect the release and every page of assets before deciding whether to retry.

```bash
gh api "repos/{owner}/{repo}/releases/$RELEASE_ID" --jq '{id,tag_name,draft,immutable,name,body}'
gh api --paginate "repos/{owner}/{repo}/releases/$RELEASE_ID/assets" --jq '.[] | {id,name,size,digest}'
```

Restore exclusive writer control.
If the mutable draft matches the transfer but review was interrupted, [record the draft review](RELEASING.md#210-record-the-draft-review). If the
recorded review still matches, [publish the GitHub release](RELEASING.md#211-publish-the-github-release).
Hold publication for reconciliation if the release ID, wording or assets differ.

For an immutable published release, [verify the published event](RELEASING.md#212-verify-the-published-event).
If verification failed, [reconcile the receipt](#recover-registry-approval-and-upload).

### 2.6 Request registry publication

[Return to 2.6](RELEASING.md#26-request-registry-publication).

#### Recover registry approval and upload

```bash
gh run view "$PUBLISHED_EVENT_RUN" --attempt 1 --json headBranch,headSha,status,conclusion,jobs
```

Inspect attempt 1 of the original **Verify published GitHub release** (`release.published`) run for the immutable release ID, tag and commit.
Wait for the `published-release` job and its receipt artifact. If the job failed, the artifact is missing or expired, or its identity cannot be verified,
stop before registry dispatch. Preserve the immutable release, event run ID and logs, asset IDs and reviewed transfer for maintainer reconciliation.
A rerun produces a later attempt. Failed-dispatch recovery requires a verified attempt-one event receipt and an actual registry dispatch.

If the original attempt is pending, [verify the published event](RELEASING.md#212-verify-the-published-event). Once its receipt verifies,
[confirm Trusted Publishing](RELEASING.md#213-confirm-trusted-publishing). If registration is missing or incorrect,
correct it for the same project, repository, workflow and protected environment before continuing.
If a dispatch may already exist, [reconcile the original upload](#recover-a-pending-or-interrupted-upload) before any retry.
Only for a new request, [dispatch the registry workflow](RELEASING.md#214-dispatch-the-registry-workflow)
and inspect its **Publish to PyPI** verification and upload jobs.
For a partial or uncertain PyPI upload,
[compare the complete PyPI file inventory](#recover-github-publication-or-pypi-upload).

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
[approve its protected deployment](RELEASING.md#215-approve-the-protected-deployment).
If the publisher is running, [wait for the registry upload](RELEASING.md#216-wait-for-the-registry-upload) on that attempt. If it stopped or its
outcome is unknown, inspect registry visibility with `just release-registry "$TAG" --expect present`.
For a present version, compare every expected file and checksum. A match resumes [registry verification](RELEASING.md#217-verify-the-registry-files)
without another upload. A mismatch or partial inventory requires maintainer reconciliation.

If the original dispatch reached the publisher, open that run and confirm the publisher has stopped.
From the release repository, confirm the exact version is absent and rerun **all jobs** on that same run.

```bash
just release-registry "$TAG" --expect absent && gh run rerun "${REGISTRY_RUN_ID:?Set the original registry dispatch ID}"
```

Wait for verification to succeed on the new attempt. Follow the URL from `just release-upload "$TAG"` to
[approve that attempt](RELEASING.md#215-approve-the-protected-deployment). The protected job requires verification from its own attempt.

When the exact version is absent and every previous dispatch attempt failed `verify` and skipped `publish`, inspect the latest failed run.
After restoring its prerequisites, pass that run's numeric ID to the recovery command:

```bash
just release-upload "$TAG" "$FAILED_RUN_ID"
```

It checks registry absence and prior job history before requesting a new dispatch. `just release-upload "$TAG"` prints the pending run's URL only
when its ID matches GitHub's saved response to the original request. If the response was lost, wait for the original verification job to
retain its dispatch inputs, then repeat the same command. It compares every input with the request journal and restores the run ID without
another dispatch. Preserve conflicting receipts or inputs for reconciliation. A matching registry checksum resumes
[final verification](RELEASING.md#217-verify-the-registry-files).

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

If registry verification was interrupted, [verify the registry files](RELEASING.md#217-verify-the-registry-files) against the same immutable release
and approved checksums.
For an independent comparison, use the [PyPI download and fresh install procedure](#verify-pypi-files-and-a-fresh-install).
If the files match, [test the published package in a fresh consumer](RELEASING.md#218-test-the-published-package-in-a-fresh-consumer). If installation
or the smoke check failed, preserve the failing output,
confirm the index and exact version, then retry in a new empty consumer.

### 2.9 Complete the release

[Return to 2.9](RELEASING.md#29-complete-the-release).

#### Reconcile release records and branch cleanup

If a Zenodo record is pending, [check the Zenodo record if enabled](RELEASING.md#219-check-the-zenodo-record-if-enabled) once the archive is
available. With the required evidence in hand, [record release verification](RELEASING.md#220-record-release-verification).
For interrupted cleanup, recover the recorded head using the merged PR number and compare both branches.

```bash
gh pr view "$PR_NUMBER" --json state,headRefOid,mergeCommit
git --no-pager branch -v --no-abbrev
git --no-pager ls-remote --heads origin "refs/heads/release/$TAG"
```

For a matching branch still present,
[remove the merged local branch](RELEASING.md#221-remove-the-merged-local-branch) or
[remove the merged remote branch](RELEASING.md#222-remove-the-merged-remote-branch) as applicable. An absent branch is already clean. Preserve any
divergent head for review. If Git reports that the local branch is unmerged, inspect its history before removing it.

## Choose the recovery path

In a fresh shell, set `TAG` again. Keep the original checkout, tag, draft and
`../release-handoffs/research-repo-tools/<tag>/` intact while you inspect them.
The tag directory holds the `evidence-<run>-<attempt>.md` summaries. Run `just release-status` to find its
commit-specific directory. That directory holds `evidence/` with the original ZIPs and acceptance, and the staging and review records.
Draft capture writes `target.json` there. Older handoffs may keep the matching target at the tag root.
If a tagged checkout predates automatic target lookup, supply its original
`target.json` to its publish and verify recipes with `--target PATH`.

| Observed state | Where to resume |
| --- | --- |
| Metadata prepared, notes missing or a review found a fix | [Preparation corrections](#preparation-corrections) |
| PR merged, CI pending or the tag push was interrupted | [Inspect the original runs](#inspect-the-original-runs) |
| Local `main` has advanced past the merged release PR | [Check out the release commit](#check-out-the-release-commit) |
| Tag pushed, exact main CI passed, draft pending | [Confirm preparation in Actions and stage the draft using the accepted evidence](RELEASING.md#27-wait-for-draft-preparation). |
| Preparation failed waiting for CI, before draft creation | [Retry preparation](#preparation-timed-out-waiting-for-main-ci) |
| Draft creation or asset upload failed or returned an uncertain result | [Reconcile the original draft](#draft-creation-or-upload-failed) |
| Signed artifacts expired or main CI reran only failed jobs | [Renew the main evidence](#artifact-retention-and-recovery-window) |
| An unpublished tag needs a different commit | [Replace the unpublished candidate](#replace-an-unpublished-candidate) |
| GitHub publication, deployment approval or PyPI upload was interrupted | [Inspect publication](#recover-github-publication-or-pypi-upload) |
| Both files are on PyPI, downstream verification unfinished | [Verify the files and fresh install](#verify-pypi-files-and-a-fresh-install) |

## Inspect the original runs

Resume at [stage the prepared draft](RELEASING.md#28-stage-the-prepared-draft) after confirming the original tag-push run.

From the clean checkout of the merged release or corrective PR, inspect the remote tag
and list the runs for that commit. If your checkout has moved, [select the release commit first](#check-out-the-release-commit).

```bash
git ls-remote origin "refs/tags/$TAG" "refs/tags/$TAG^{}"
gh run list --workflow ci.yml --event push --branch main --commit "$(git rev-parse HEAD)"
gh run list --workflow prepare-release.yml --event push --branch "$TAG" --commit "$(git rev-parse HEAD)"
gh run list --all --workflow verify-release.yml --event release --branch "$TAG" --commit "$(git rev-parse HEAD)"
gh run list --all --workflow publish.yml --event workflow_dispatch --branch "$TAG" --commit "$(git rev-parse HEAD)"
```

If a tag push was interrupted, compare the remote tag object with
`git rev-parse "refs/tags/$TAG"` and its peeled SHA with `git rev-parse HEAD`.
If both match, continue with staging and draft review. If the lookup succeeds
and the remote tag is absent, confirm the local annotated tag and reviewed SHA
with `git --no-pager show --no-patch "$TAG"` before pushing it. Allow time for
a new run to appear. Investigate any mismatch or ambiguous run before continuing.

Use the run ID and attempt from the matching run or retained summary. Wait for
a running job. For a failed attempt, read its failed step before choosing a retry.

```bash
gh run view "$RUN_ID" --attempt "$ATTEMPT" --verbose
gh run view "$RUN_ID" --attempt "$ATTEMPT" --log-failed
```

## Preparation timed out waiting for main CI

Keep the original tag. Once the exact complete main-push run passes, confirm the
failed preparation attempt stopped before draft creation. Set `PREPARATION_RUN_ID`
to its ID and retry those jobs.

```bash
gh run rerun "$PREPARATION_RUN_ID" --failed
```

From the tagged checkout, run `just release-evidence`. In Actions, check the new
attempt of **Prepare GitHub release draft**. Once it shows **Success**, run `just release-draft "$TAG"`, then
[stage its transfer](RELEASING.md#28-stage-the-prepared-draft) before [draft review](RELEASING.md#210-record-the-draft-review).

## Inspect a draft from the command line

Use [draft inspection](RELEASING.md#29-inspect-the-draft) for the complete staged inventory and wording.

These commands display the draft notes and each attachment's upload state, size and SHA-256 digest.

```bash
gh release view "$TAG"
gh release view "$TAG" --json assets --jq '.assets[] | [.name, .state, .size, .digest] | @tsv'
```

For research-repo-tools, expect exactly three nonempty, uploaded assets. Compare
the wheel and sdist filenames and digests with the summary saved by `just release-evidence`.
Save the attestation with the handoff and read the CI run it identifies.

```bash
REVIEW_DIR=$(mktemp -d "../release-handoffs/research-repo-tools/$TAG/draft-review.XXXXXX") &&
  gh release download "$TAG" --pattern release-attestation.json --dir "$REVIEW_DIR" &&
  jq '.evidence.manifest | fromjson | {commit: .run.head_sha, run: .run.id, attempt: .run.run_attempt, files}' "$REVIEW_DIR/release-attestation.json"
```

Compare the commit, main CI run, attempt and both file hashes with the same summary.
If anything differs, keep the draft unpublished while you [reconcile its assets](#draft-creation-or-upload-failed).

## Draft creation or upload failed

Wait for the original writer to stop. Record its preparation run ID and attempt.
Preserve any saved attachment and signed distribution summary. When the workflow retained
`draft-recovery-<attempt>`, download it into a fresh directory outside the checkout.

```bash
gh run download "$PREPARATION_RUN_ID" --name "draft-recovery-$ATTEMPT" \
  --dir "../release-handoffs/research-repo-tools/$TAG/preparation-$PREPARATION_RUN_ID-$ATTEMPT"
```

1. Wait for the uploader to stop. Confirm the remote tag still peels to the
   reviewed commit. From the repository root, list **all** releases for the
   tag using authenticated access, including drafts.

   ```bash
   releases=$(gh api --paginate --slurp 'repos/{owner}/{repo}/releases?per_page=100') &&
     jq --arg tag "$TAG" '.[][] | select(.tag_name == $tag) | {id,draft,immutable}' <<< "$releases"
   ```

   An empty result establishes absence only when the command succeeds.
   If a release exists, require one mutable draft matching any saved release ID.

2. Set `DRAFT_ID` to that ID and list every asset page.

   ```bash
   gh api --paginate "repos/{owner}/{repo}/releases/$DRAFT_ID/assets?per_page=100" --jq '.[] | {id,name,state,size,digest}'
   ```

   Save the inventory. Download each uploaded asset by ID into a fresh handoff
   directory using its recorded filename. Check the distribution names and
   hashes against the original signed summary. If you retained the attachment,
   compare its bytes with the draft copy. If preparation succeeded before you
   saved a copy or summary, [verify the signed promotion](#verify-a-successful-draft-without-a-saved-attachment).
   A `starter` asset is incomplete. Hold a failed upload for maintainer
   reconciliation if the available evidence cannot identify its assets.
   [GitHub release asset API](https://docs.github.com/en/rest/releases/assets)

3. If preparation **succeeded** and all three assets match the current, unexpired
   evidence, [stage the original draft](RELEASING.md#28-stage-the-prepared-draft) before
   [draft review](RELEASING.md#210-record-the-draft-review).
   If an upload failed or the draft needs [renewed evidence](#artifact-retention-and-recovery-window),
   keep the downloaded files and their IDs in the handoff. If ownership or bytes
   differ from the original attempt, hold publication for maintainer reconciliation.
   With explicit maintainer approval, recheck the tag, mutable draft ID and asset
   IDs. Remove only the recorded assets from the failed upload, or all three
   verified assets from the successful attempt whose evidence is being replaced.
   Keep the tag and draft.

4. Retry the original failed jobs only after a fresh successful listing shows
   **no release and no prior captured ID**, or **the same mutable draft with zero
   assets**. Reconfirm the tag, commit and signed inputs. In a reused staging
   directory, move the original attachment into the handoff first. After the run
   succeeds, repeat evidence and draft capture and compare all three assets again.

### Verify a successful draft without a saved attachment

A successful run leaves its signed attachment on the draft. To identify the
old assets for cleanup, verify that signature against both downloaded files.
Set `ASSET_DIR` to their directory. Start the command in the reviewed release
checkout. Get `PREPARATION_RUN_ID` and `ATTEMPT` from the
[successful tag-push run](#inspect-the-original-runs) that staged these assets.

```bash
(
  set -eu
  commit=$(git rev-parse --verify HEAD)
  cd "${ASSET_DIR:?Set the directory containing the three downloaded assets}"
  repo=acgetchell/research-repo-tools
  predicate="https://github.com/$repo/attestations/release-promotion/v1"
  invocation="https://github.com/$repo/actions/runs/${PREPARATION_RUN_ID:?}/attempts/${ATTEMPT:?}"
  jq -erj '.promotion_bundle' release-attestation.json > promotion.sigstore.json
  for file in "research_repo_tools-${TAG#v}-py3-none-any.whl" "research_repo_tools-${TAG#v}.tar.gz"; do
    gh attestation verify "$file" --bundle promotion.sigstore.json --repo "$repo" \
      --signer-workflow "$repo/.github/workflows/prepare-release.yml" --signer-digest "$commit" \
      --source-digest "$commit" --source-ref "refs/tags/${TAG:?}" --deny-self-hosted-runners \
      --predicate-type "$predicate" --format json > "$file.verified.json"
    jq -e --arg uri "$invocation" --arg schema "$predicate" --slurpfile proof release-attestation.json '
      length == 1 and ($proof[0].schema == $schema) and (.[0].verificationResult |
        .signature.certificate.runInvocationURI == $uri and .signature.certificate.buildTrigger == "push" and
        .statement.predicate == $proof[0].evidence)' "$file.verified.json"
  done
)
```

Require both checks to print `true` and exit successfully. Read the original
file hashes with `jq '.evidence.manifest | fromjson | .files' "$ASSET_DIR/release-attestation.json"`.
If either check fails, preserve the draft for reconciliation. Publication
still requires [current evidence](#artifact-retention-and-recovery-window).

## Artifact retention and recovery window

The main CI workflow requests 30 days of retention for the build distributions and signed main evidence.
If that evidence is missing, expired or split across attempts, first [check the local and remote tag](#reconcile-the-tag-push).
Confirm any pushed tag still peels to the reviewed commit. Use the [release listing](#draft-creation-or-upload-failed)
to confirm the same mutable draft by ID, or the absence of a release when no ID was ever captured.
Check that PyPI has no files for this version with `just release-registry "$TAG" --expect absent`.
If publication or registry dispatch started, its outcome is uncertain, or the handoff contains `published-event.json` or `dispatch.json`,
keep the handoff in place and [reconcile publication](#recover-github-publication-or-pypi-upload).
Published releases retain their original attestation.

With maintainer approval, set `MAIN_RUN_ID` to the [original main-push run](#inspect-the-original-runs).
Use `gh run rerun "$MAIN_RUN_ID"` to rerun **all** jobs while it is eligible. Wait for the complete attempt, including `release-evidence`.
Record the new run attempt, artifact IDs and digests and obtain approval to accept them.
[GitHub Actions rerun window](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs)

If the annotated tag exists only locally, first confirm it never reached GitHub and preserve its original object with the
[local-only tag recovery procedure](../src/research_repo_tools/templates/RECOVERING_RELEASES.md#renew-evidence-for-a-local-only-tag).
Then continue here with the RRT evidence for this commit.

Before accepting the new attempt, move the **entire commit directory** printed by `just release-status` intact to an unused sibling
such as `<commit>-superseded-attempt-2`. This archives `evidence/`, `target.json`, `draft/target.json`, `package/`, `staging.json`,
`transfer.json`, `reviewed/`, `reviewed.sha256`, `reviewed-ci.json` and any other records together.
Leave the run summaries and any legacy `target.json` at the tag root. Preserve independent approvals with their original transfer.
Run `just release-evidence` on the clean release commit and review the new acceptance. If neither tag exists,
resume [tagging](RELEASING.md#25-create-the-annotated-tag).

For a pushed tag, use the original captured ID when reconciling the draft, including when its target is now in the archive.
Confirm the original tag-push preparation run is eligible for a rerun before
clearing any assets. Follow [steps 1–3 of draft reconciliation](#draft-creation-or-upload-failed)
even when the old and new wheel hashes match. Require a fresh listing that shows
the same mutable draft with zero assets, or no release and no prior captured ID.
Then rerun **all jobs** of the original preparation run with
`gh run rerun "$PREPARATION_RUN_ID"`. It promotes the renewed evidence and
uploads all three assets. After it succeeds, capture the reconciled draft. Compare its numeric release ID with any previously captured ID
before staging the new transfer.

```bash
just release-draft "$TAG"
```

If the captured ID changed, keep both targets and stop for maintainer reconciliation. After confirming the draft identity, run

```bash
just release-stage "$TAG"
```

[Inspect the draft](RELEASING.md#29-inspect-the-draft) against the renewed summary and run `just release-review "$TAG"` for the new transfer.

If either original run is no longer eligible, [replace the unpublished candidate](#replace-an-unpublished-candidate).

## Recover GitHub publication or PyPI upload

If publication returned an error or disconnected, read the numeric release ID
from the original `target.json`. Check that same release and the remote tag
before repeating any write.

```bash
RELEASE_ID=$(jq -er '.release_id' "${RELEASE_TARGET:?Set the path to the retained target.json}")
gh api "repos/{owner}/{repo}/releases/${RELEASE_ID:?}" --jq '{id,tag_name,draft,prerelease,immutable}'
```

- **Same mutable draft.** Confirm the tag, commit, assets and evidence still
  match, then repeat [draft review and publication](RELEASING.md#210-record-the-draft-review).
  A missing release or changed ID needs maintainer reconciliation.
- **Same immutable release.** [Check the original event receipt](#recover-registry-approval-and-upload) before opening a registry run.
- **Upload failed or its result is unknown.** Wait for the original uploader to stop. Inspect the exact version with
  `just release-registry "$TAG" --expect present` and the [PyPI file inventory](https://docs.pypi.org/api/json/#get-a-release).
  If both files match the signed bytes, [verify the package](RELEASING.md#217-verify-the-registry-files).
  With confirmed absence, follow the [failed-run recovery criteria](#recover-registry-approval-and-upload).
- **One file, an unexpected digest, or yanked files.** Preserve the observed
  filenames, hashes and failed job. Hold the upload for maintainer reconciliation.
  Release corrections to published contents under a new version. A timeout
  leaves the registry state unknown. For a slow GET, retry the lookup with
  `RRT_REGISTRY_TIMEOUT_SECONDS=180`.
- **Verification artifact unavailable.** The workflow requests 31 days of retention for the distributions passed from `verify` to `publish`.
  Find the numeric artifact ID in the original `verify` job and check its `expired` and `expires_at` values.
  Repository and organization settings can shorten retention.
  If the artifact expired or was removed, inspect PyPI and the job history. Preserve the original release, signed evidence,
  checksums and diagnostics for maintainer reconciliation. [GitHub artifact metadata](https://docs.github.com/en/rest/actions/artifacts#get-an-artifact)

## Verify PyPI files and a fresh install

From the exact PyPI version's files page, download its wheel and sdist into
a fresh directory. Run `shasum -a 256 *.whl *.tar.gz` there (or `sha256sum`)
and compare **both filenames and hashes** with the independent `release-evidence`
summary. The [published distribution verifier](publishing-api.md#reviewed-registry-publication-api)
can perform the downloads and comparison from the approved hash mapping.

After `just release-verify "$TAG"` and the byte checks pass, exercise the exact
pin in a fresh project against public PyPI. Use the release's supported Python.

```bash
(
  set -eu
  cd "$(mktemp -d)"
  uv init --bare --name rrt-release-check --vcs none --python 3.15
  uv add --default-index https://pypi.org/simple "research-repo-tools==${TAG#v}"
  uv run --locked research-repo-tools templates justfile --output justfile
  uv run --locked just help
)
```

Record the resolved version, hashes and consumer results with the handoff.
Complete [the release tracker](RELEASING.md#220-record-release-verification).

## Replace an unpublished candidate

**If you have uncommitted corrections on the release branch, stay on that branch.**
Otherwise, after the original PR merges, start `fix/recover-$TAG` from a clean,
synchronized `main`. Keep the version, old tag, and draft while you prepare one corrective PR.
You move the tag only after the PR merges and the corrected commit passes CI.
If the contents and declared date must both stay fixed, leave the candidate on
hold or [prepare a new version](RELEASING.md#11-prepare-the-environment) before starting this procedure.

### 1. Hold publication and record the old candidate

Tell the other maintainers to hold publication. Disable the PyPI workflow if it
is active. In Actions, check that preparation and publication runs for this
candidate have stopped. Keep the preparation workflow enabled.

```bash
gh workflow disable publish.yml
```

If publication is already frozen, skip the disable command. Save the original
tag object, commit, and draft inventory outside the checkout.

```bash
just release-recover record "$TAG"
```

The recipe verifies the freeze, the matching local and remote annotated tag,
the current draft inventory and the version's absence on PyPI. Keep the
original signed evidence and attachment with the handoff. A previously
published version requires a new version even if its files were later removed.

### 2. Stage the corrections

For a content correction, keep the declared release date. If only the evidence
expired, choose the new planned release date and run
`just update-version "$TAG" --date YYYY-MM-DD` with that date. Review the
changed date in `CITATION.cff` and the current `CHANGELOG.md` heading.
These tracked changes give the recovery PR a new commit for the same version.

```bash
git --no-pager status --short --untracked-files=all
git --no-pager diff
```

Run the next command only if every listed file belongs in the PR. For a partial selection, use `git add --` with the exact reviewed paths and continue
at step 3.

```bash
git add -A
```

### 3. Review the staged changes

```bash
git diff --cached --check
git diff --cached
just review origin/main
```

Address any findings and stage the fixes before committing.

### 4. Commit the reviewed corrections

For a date-only change, use `git commit -m "chore(release): prepare $TAG"`.
For a content correction, use a subject that describes the fix.

```bash
git commit -m "fix(release): correct recovery for $TAG"
```

Run `git status --short` after committing. Continue when it prints nothing.
The notes recipe reads committed history.

### 5. Generate and review the notes

```bash
just release-recover notes "$TAG"
git diff -- CHANGELOG.md docs/archives/changelog
```

Check that the notes include the corrections and retain the release date.

### 6. Commit the reviewed notes

If the notes changed, commit them on the same branch.

```bash
git add -- CHANGELOG.md docs/archives/changelog
git --no-pager diff --cached --check
git --no-pager diff --cached
```

After reviewing the full staged notes and archives, commit them.

```bash
git commit -m "chore(release): prepare $TAG notes"
```

### 7. Submit the corrective PR

Run the [release checks](RELEASING.md#15-build-dependency-receipts) and
[push gates](RELEASING.md#112-run-the-security-checks) on the final content.
Submit the corrections and notes together against `main`. The handoff accepts
a same-repository PR from `release/$TAG` or `fix/recover-$TAG`. If the original
PR already merged, open a corrective PR and keep its number for the CI lookup.
Keep any release tracker open.

### 8. Wait for the corrected commit on main

After the corrective PR **merges**, [pull main and wait for Package checks](RELEASING.md#21-check-out-the-release-commit)
for that PR. If your pull includes later changes, [check out the corrective PR's merge commit](#check-out-the-release-commit).
Review the release notes in the resulting checkout.
If they omit changes you intend to ship, regenerate the notes on the corrective branch and repeat the PR checks.

### 9. Replace the local tag

Start from the clean, validated merge commit. Accept the corrected commit with `just release-evidence accept` while the old remote tag still
exists. Pause automatic tag fetching
(for example, quit GitKraken) through step 11 to keep the old remote tag
from overwriting your local replacement.

```bash
just release-recover tag "$TAG"
```

Continue when the recipe prints the reviewed annotation, the corrected merge commit,
the replacement tag object, and the old draft ID (or `none`). If dependency receipts
are stale, run `just release-dependency-builds` and `just release-dependencies`, then retry.

<details>
<summary>If a background fetch restores the old local tag in step 9 or 11</summary>

Pause the fetching client. From the corrected checkout, compare the local
and remote tag objects with the saved replacement.

```bash
plan="../release-handoffs/research-repo-tools/$TAG/$(git rev-parse HEAD)/replacement.json"
git show-ref --verify "refs/tags/$TAG"
git ls-remote --refs origin "refs/tags/$TAG"
cat "$plan"
```

Continue only if both objects equal `old` and the record's `tag` and `commit`
match this release and checkout. Then restore the reviewed object and repeat step 9.

```bash
old=$(jq -er '.old' "$plan") &&
  new=$(jq -er '.new' "$plan") &&
  git update-ref "refs/tags/$TAG" "${new:?}" "${old:?}" &&
  just release-recover tag "$TAG"
```

</details>

### 10. Delete the old draft in GitHub Releases

If step 9 printed `none`, skip this step. Otherwise, confirm the draft ID,
status, and assets match the original handoff. In GitHub **Releases**, click
the trash icon beside that draft and confirm **Delete this release**. Keep the
remote Git tag. Stop if the release has been published or its identity changed.

### 11. Push the replacement tag

```bash
just release-recover push "$TAG"
```

The recipe checks the saved tag objects and requires the old draft to be gone.
The push starts **Prepare GitHub release draft**, which creates the new draft. Once
the recipe confirms the push, you can resume automatic tag fetching.

If a push was interrupted, repeat the recipe. It recognizes the recorded
replacement on the remote. For a local tag mismatch, see [step 9](#9-replace-the-local-tag).

### 12. Capture and review the replacement draft

Keep publication frozen. Recheck the original signed main evidence accepted before creating the replacement tag.

```bash
just release-evidence
```

Open **Prepare GitHub release draft** in Actions. Select the run for the replacement
tag push and corrected commit. Once it shows **Success**, capture the new draft.

```bash
just release-draft "$TAG"
just release-stage "$TAG"
```

Confirm the saved target identifies the corrected commit and the new draft ID, and the transfer identifies its uploaded assets.
[Inspect the draft](RELEASING.md#29-inspect-the-draft) and run `just release-review "$TAG"`. Check the title, notes, and
three uploaded assets. Match the wheel and sdist digests to the saved evidence
and the attestation to the same CI run and attempt.

### 13. Lift the freeze and resume publication

Once the draft passes review, coordinate with the other maintainers and re-enable
the PyPI workflow.

```bash
gh workflow enable publish.yml
```

Return to [GitHub publication](RELEASING.md#211-publish-the-github-release), approve the PyPI deployment,
and complete the registry and consumer checks for the replacement.

## Consumer workflows

The `release-recover` recipe belongs to this repository. Consumers using the shared
draft writer must follow [authenticated preparation recovery](PREPARING_DRAFTS.md#retry-and-recovery)
for the original attempt. Replacing a candidate requires a maintainer-owned
procedure for that writer, agreed before deleting a draft or moving a remote tag.
Keep its original journal, attachment, receipts, and workflow history.

For benchmark releases, recover a lost `benchmark-dispatch.run.json` from the original run's
[retained input receipt](REUSING_BENCHMARKS.md#recover-a-lost-benchmark-dispatch-response).
Follow the [benchmark recovery decisions](REUSING_BENCHMARKS.md#release-recovery-decisions).
Revalidate reusable measurements and bind a new acceptance and attachment to the
corrected commit and draft. Resume under the consumer's own publication policy.
