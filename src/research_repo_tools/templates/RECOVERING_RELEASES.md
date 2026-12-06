# Recovering an unfinished release

Restore the original checkout, tag variable and external handoff before resuming. Run `just release-status` to find the commit-scoped records for this checkout.

## Contents

- [Recover the release environment](#recover-the-release-environment)
- [Recover after an unintended update](#recover-after-an-unintended-update)
- [Recover metadata and notes](#recover-metadata-and-notes)
- [Recover the release checks and candidate commit](#recover-the-release-checks-and-candidate-commit)
- [Recover the push gates](#recover-the-push-gates)
- [Recover the release PR](#recover-the-release-pr)
- [Recover the original signed evidence](#recover-the-original-signed-evidence)
- [Reconcile the tag push](#reconcile-the-tag-push)
- [Recover staging](#recover-staging)
- [Recover GitHub publication](#recover-github-publication)
- [Recover registry approval and upload](#recover-registry-approval-and-upload)
- [Recover downstream verification](#recover-downstream-verification)
- [Check out the release commit](#check-out-the-release-commit)

A TLS handshake timeout or a missing `draft/target.json` during staging points to [staging recovery](#recover-staging).

## Recover the release environment

Inspect `git status --short --branch`, the reviewed `uv --version` and `gh auth status`.
Restore the pinned tools and run `just setup` from the release checkout. If setup or authentication is incomplete,
resume at [prepare the environment](RELEASING.md#1-prepare-the-environment). When both pass, continue with
[metadata and notes](RELEASING.md#2-prepare-the-release-branch-and-metadata).

## Recover after an unintended update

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

## Recover metadata and notes

Inspect `git status --short --branch` and the prepared manifest, lock, citation and changelog. Reuse the existing `release/$TAG` branch after
confirming its base. If metadata is incomplete, resume [metadata preparation](RELEASING.md#2-prepare-the-release-branch-and-metadata). If only notes remain,
rerun `just changelog-release "$TAG"` with the prepared citation date. When the diff is complete, continue with
[release checks](RELEASING.md#3-run-the-release-checks).

## Recover the release checks and candidate commit

Read the failed build, source-verification or metadata diagnostic. Restore the recorded dependency source or build prerequisites;
rerun `just release-dependency-builds`, `just release-dependencies` and `just release-version-check` for any affected inputs.
For Cargo, fetch the same locked dependencies with `just release-cargo-fetch`, passing `--manifest-path PATH` for a nested crate.
For a failed scientific check, correct the reported cause and rerun `just test-all --reuse` and `just test-slow`.
Resume an interrupted acquisition only at the original HEAD with the same correctness inputs and toolchain.
For a paired acquisition, use `just performance-release --resume` with its original checkpoint and acquisition owner.
For a first stable release, repeat the original `just performance first-release` command with the same `--checkpoint` path and `--resume`.
If the repair changed a correctness input or HEAD, preserve the original evidence and start a fresh acquisition using new checkpoint,
raw output and owner paths. Revalidate and render the report before committing.
[Benchmark recovery decisions](https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#release-recovery-decisions)

Use `git status --short`, `git diff --cached --check` and `git log -1 --stat` to see whether the candidate commit succeeded.
Complete the first unfinished [check or commit](RELEASING.md#3-run-the-release-checks).
If HEAD already contains the complete reviewed candidate and the tree is clean, [validate the release commit](RELEASING.md#7-validate-the-release-commit),
then run the [push gates](RELEASING.md#8-run-the-push-gates).

## Recover the push gates

Inspect the diagnostic and compare HEAD with the commit covered by security, CI and branch review. Fix valid findings, repeat affected release checks,
and rerun [the gates on the final candidate](RELEASING.md#8-run-the-push-gates). Once all three pass on that content,
continue to [the release branch push](RELEASING.md#9-open-and-merge-the-release-pr).

## Recover the release PR

```bash
git rev-parse HEAD
git ls-remote --heads origin "refs/heads/release/$TAG"
gh pr list --head "release/$TAG" --base main --state all --json number,state,url,headRefOid,mergeCommit
```

- If a successful lookup confirms no branch or PR, [push the reviewed branch](RELEASING.md#9-open-and-merge-the-release-pr).
- If the remote branch matches HEAD and no PR exists, [open the PR](RELEASING.md#open-the-pr).
- If its PR is open, [wait for hosted checks and merge](RELEASING.md#wait-for-hosted-checks-and-merge).
- If it merged, retain its merge SHA and [wait for main CI](RELEASING.md#1-synchronize-main-and-wait-for-ci).
- If the branch changed or the PR closed unmerged, inspect the remote commit and PR history before deciding whether to correct or reopen it.

## Recover the original signed evidence

Inspect the original push to `main` at the exact PR merge commit. Wait for all required jobs and signing to finish successfully in the same attempt.
Return to [accept the evidence](RELEASING.md#2-accept-the-evidence-and-push-the-annotated-tag) when it is ready.
After an interrupted initial acceptance, inspect the external commit directory printed by `just release-status`. Before the
final rename, `evidence/` is absent. After the rename, it contains `selection.json`, `acceptance.json` and every original artifact ZIP, even if
the command stopped before reporting success. In either case, rerun `just release-evidence` on the same clean commit.
It completes a missing acceptance or revalidates the saved selection and ZIPs against the live identities.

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
Review the new acceptance before resuming [tagging](RELEASING.md#2-accept-the-evidence-and-push-the-annotated-tag).

For an unpublished tag whose draft already exists, check its original tag-push receipt against the renewed selection.
If that attempt-one receipt identifies the old evidence or is unavailable, keep the draft, receipts and transfer for maintainer reconciliation.
For an approved replacement candidate, accept its evidence before pushing its tag. Wait for its original preparation run, then run
`just release-stage "$TAG"` to retrieve its matching draft and create the transfer. Run `just release-benchmarks "$TAG"`, wait for any configured
checks, [inspect the draft](RELEASING.md#4-review-the-draft), and run `just release-review "$TAG"` against that transfer.

## Reconcile the tag push

```bash
git rev-parse HEAD
git show-ref --verify "refs/tags/$TAG"
git ls-remote origin "refs/tags/$TAG" "refs/tags/$TAG^{}"
```

If the local tag is absent and GitHub also confirms absence, resume [tag creation](RELEASING.md#2-accept-the-evidence-and-push-the-annotated-tag).
For a local annotated tag, use `git show --no-patch "$TAG"` to inspect the annotation and peeled commit.
If the local tag matches the reviewed commit and the remote is absent, run `just release-evidence` again.
After it succeeds, keep the annotated tag and resume the [explicit tag push](RELEASING.md#2-accept-the-evidence-and-push-the-annotated-tag).
When the local and remote tag objects and peeled commits match, [stage the prepared draft](RELEASING.md#3-stage-the-prepared-draft).
Preserve any conflicting tag for reconciliation.

### Renew evidence for a local-only tag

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

## Recover staging

Read-only GitHub requests retry transient transport errors with backoff. If all attempts fail, keep the current tag and handoff.
For a timeout or missing staging record, resume at [stage the prepared draft](RELEASING.md#3-stage-the-prepared-draft).
If a draft was staged before the handoff included `staged-content.sha256`, rerun staging to capture its current title and notes, then inspect and review it.

```bash
just release-stage && just release-benchmarks "$TAG"
```

If the original writer lost the creation response, confirm the original release ID independently from the creation or provider audit record.
Run `just release-stage --recover-draft "$WRITER_RUN_ID" "$ORIGINAL_RELEASE_ID" && just release-benchmarks "$TAG"`.
Wait for any configured benchmark verification job to succeed. Repeat both IDs at review and publication.
The original verify job, handoff and writer journals must still be available. Stop if only a tag or an unauthenticated local receipt survives.
[Original writer records and required gates](https://github.com/acgetchell/research-repo-tools/blob/main/docs/PREPARING_DRAFTS.md#stage-after-the-original-writer-lost-the-creation-response).

When staging succeeds, use its draft URL or [inspect the retained draft](RELEASING.md#4-review-the-draft).

Compare the original draft receipt and target ID with the mutable draft. Keep the staging journal, asset inputs, target and transfer together. On
a partial upload, rerun `just release-stage` from the same clean checkout and handoff directory. It confirms already uploaded assets and resumes
missing entries. A competing draft, changed asset ID, changed bytes or additional asset requires reconciliation.

The shipped Justfile keeps this checkout's locked tooling environment under `../release-handoffs/.controllers/`.
`just --evaluate release_environment` prints its path. Keep that directory under the same maintainer's control as the handoff.
Run retries with the same Python, uv, resolver settings and managed Cargo cache. Each process checks the installed files and
dependency sources again before staging. The journal also binds the environment path and the original checkout's inputs.

Repeat `just release-benchmarks "$TAG"` to print the original run URL from its retained request and verified run ID.
If GitHub's dispatch response was lost, preserve `benchmark-dispatch.json` in the commit directory printed by `just release-status`.
Identify the original attempt from the configured benchmark workflow history at the release tag and commit.
Restore the missing `benchmark-dispatch.run.json` with
`just release-benchmarks "$TAG" --recover-run "$BENCHMARK_RUN_ID"`. This command checks the live run and its original inputs against the journal,
restores the receipt, and prints the existing run URL. If multiple runs match the workflow, tag and commit, restore
`benchmark-dispatch.run.json` from an independent backup. Its `run` field is the integer ID returned by the original dispatch.
Its `request_sha256` field is the SHA-256 hex digest of the exact bytes of the local `benchmark-dispatch.json`.
Review and publication check the live run, its hosted input receipt and the successful verifier.
[Benchmark workflow receipt format](https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#recover-a-lost-benchmark-dispatch-response)
Once the complete transfer is retained and required checks pass, [review the draft](RELEASING.md#4-review-the-draft).

### Resume a journal created by the v0.3.5 temporary controller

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

## Recover GitHub publication

For a GitHub-only release with an interrupted publish response, restore exclusive writer control and use the same
`just release-publish "$TAG"` and handoff. It rechecks the original target, wording and complete transfer and recognizes
an exact immutable release. Resume at [GitHub publication](RELEASING.md#5-publish-the-github-release).

Use the captured numeric release ID from `target.json` to inspect its current lifecycle and complete asset inventory on GitHub.
If the original mutable draft still matches the transfer, [complete the review and publish](RELEASING.md#5-publish-the-github-release).
If the same immutable release is published with all reviewed asset IDs and bytes, [check the original event receipt](#recover-registry-approval-and-upload).
Hold the operation if the ID, tag or assets differ.

## Recover registry approval and upload

Inspect attempt 1 of the original **Verify published GitHub release** (`release.published`) run for the immutable release ID, tag and commit.
A successful first attempt requires its original receipt artifact. If setup failed before the verification and receipt steps,
a Cargo release with frozen benchmark and signed native acceptance can use the reviewed staging transfer to reconstruct the receipt.
Reproduce the crate with the pinned Cargo toolchain from the exact checkout into `TARGET_DIR`, then authenticate the original run.

```bash
cargo package --locked --no-verify --manifest-path "$MANIFEST" --package "$PACKAGE" --target-dir "$TARGET_DIR"
just release-recover-event "$TAG" --run-id "$PUBLISHED_EVENT_RUN" --target-dir "$TARGET_DIR"
```

Keep the immutable release and hold dispatch if the provider cannot establish the original event, verification itself failed,
or any reviewed asset, signed crate or frozen selection differs. Repeating recovery verifies the same records.
A later workflow attempt supplies no independent approval.

Once the receipt verifies, [open the registry run](RELEASING.md#6-open-the-run-and-approve-publishing)
and inspect the protected workflow by its selected ID and attempt. For Cargo, compare the archive from the exact tag with the immutable
release crate as described in the
[Cargo publishing contract](https://github.com/acgetchell/research-repo-tools/blob/main/docs/publishing-api.md#cargo-publication-policy). If
approval is pending, reopen that **existing** run and [approve its protected deployment](RELEASING.md#6-open-the-run-and-approve-publishing).
If the uploader stopped or its outcome is unknown, inspect registry visibility with `just release-registry "$TAG" --expect present`.
For a present version, compare every expected file and checksum. A match resumes [registry verification](RELEASING.md#7-verify-the-published-package)
without another upload. A mismatch or partial inventory requires maintainer reconciliation.

If the original dispatch reached the publisher, open that run and confirm the publisher has stopped. Set `REGISTRY_RUN_ID` to its numeric ID
from the retained dispatch receipt. From the release repository, confirm the exact version is absent and rerun **all jobs** on that same run.

```bash
just release-registry "$TAG" --expect absent && gh run rerun "${REGISTRY_RUN_ID:?Set the original registry dispatch ID}"
```

Wait for verification to succeed on the new attempt. Follow the URL from `just release-upload "$TAG"` to
[approve that attempt](RELEASING.md#6-open-the-run-and-approve-publishing). The protected job requires verification from its own attempt.

When the exact version is absent and every previous dispatch attempt failed `verify` and skipped `publish`, inspect the latest failed run.
After restoring its prerequisites, pass that run's numeric ID to the recovery command:

```bash
just release-upload "$TAG" "$FAILED_RUN_ID"
```

It checks registry absence and prior job history before requesting a new dispatch. `just release-upload "$TAG"` prints the pending run's URL only
when its ID matches GitHub's saved response to the original request. If the response was lost, wait for the original verification job to
retain its dispatch inputs, then repeat the same command. It compares every input with the request journal and restores the run ID without
another dispatch. Preserve conflicting receipts or inputs for reconciliation. A matching registry checksum resumes [final verification](RELEASING.md#7-verify-the-published-package).

If the verification job has finished without retaining its dispatch inputs, restore the original local `.run.json` receipt from a trusted handoff backup.
A failed or canceled job alone cannot establish which inputs GitHub received. Preserve the journal for reconciliation if both receipts are unavailable.
The failed-run command requires failed verification and a skipped publisher in every prior attempt.

### Retry a rejected dispatch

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

## Recover downstream verification

Check the immutable release, registry version and each package checksum with `just release-verify "$TAG"`.
If interrupted, rerun against the same tag and captured release. Once verified, resume the
[fresh consumer check and final record](RELEASING.md#7-verify-the-published-package).

## Check out the release commit

Inspect the merged PR, including its base branch and full merge SHA, and compare the SHA with `git rev-parse HEAD`.
If `main` has advanced, fetch `origin/main` and use a clean detached checkout of that verified merge SHA.
Keep that commit checked out and skip main synchronization. Resume at [inspect CI at the merge commit](RELEASING.md#inspect-ci-at-the-merge-commit), then
[accept the original evidence](RELEASING.md#2-accept-the-evidence-and-push-the-annotated-tag).
