# Preparing an unpublished release draft

Use the same exact published version in the planning and authenticated-writer
jobs. The tested example pins [research-repo-tools 0.3.1](https://pypi.org/project/research-repo-tools/0.3.1/).
Test both jobs in the consumer before adopting the workflow.

The [public contract](release-evidence-api.md#draft-preparation) composes retained
signed evidence with existing captured release targets. Consumer policy owns
package identity, required checks, benchmark selection, registry and triggers.
Preparation reads inert records and creates only an unpublished stable draft.

## Consumer adoption checks

Adopting a supplying package also requires reviewing the consumer's existing
Just recipes, composite actions and workflow commands. A package upgrade does
not replace copied examples or embedded orchestration. Use the shared public
commands for generic release operations and keep consumer package, native
dependency, scientific and permission policy in the consumer.

Pass configuration paths relative to the command's declared root. For example,
source evidence verification uses `tooling/release-evidence.toml` under the
source `--root`; an external handoff copy is input to the isolated writer.
Preserve this distinction and path containment when migrating older examples.
Full contributor setup remains supported for development. Release phases must
declare their required tools and carry the same explicit selection through
sync, check, export and run; a later full-catalog check would reintroduce the
unrelated prerequisites. See [selecting tools for a job](INSTALLING.md#selecting-tools-for-a-job).

Before using the adopted workflow for a release, exercise its actual commands
against the published installed package with inert provider boundaries. Check
successful policy parsing, original handoff/journal identities and recovery;
make inspection and retry fixtures reject unexpected setup, builds or benchmark
acquisition. Preserve required native dependency preparation as a separate phase.
Tag-only writes and live publishing still require their normal authorization
and live evidence; fixtures do not establish those results.

Record the workflow changes and regression results in the consumer's adoption
issue. Keep the actual handoff, native checks and operational evidence in its
release tracker.

## Read-only verification and an isolated writer

The following consumer workflow example has a source-observing read-only job
and a writer with no checkout. Adapt the evidence policy and protected workflow
identity through normal review. Use an exact verified supplying package pin in
both jobs. The job containing write credentials must run trusted workflow code;
do not load a writer script, executable module, uv project or dependency lock
from the handoff or tagged checkout.

The read-only job independently peels the local tag, requires main ancestry,
observes the clean source/package, verifies the retained selection, and generates
notes using the installed runtime. The handoff contains only declarative
source/check assertions, policy, selection and note bytes. Configure the observed project’s publishing policy with its
repository, package and exact required check names/app IDs. Replace OWNER/REPO
in the trusted writer policy below; keep that policy in reviewed workflow code.
The writer authenticates its immutable artifact ID and original ZIP digest against trusted job outputs, then binds its provider run and
attempt-specific name before extraction. The native evidence selection inside
that handoff has its own exact main-push run/attempt, signer and artifact, which
the preparation API revalidates live.

```yaml
name: Prepare GitHub release draft
on:
  push:
    tags: ["v*"]
permissions:
  contents: read
  actions: read
concurrency:
  group: release-writer-${{ github.ref }}
  cancel-in-progress: false
jobs:
  verify:
    runs-on: ubuntu-24.04
    # Two hours for producer validation, plus runtime setup and verification.
    timeout-minutes: 150
    outputs:
      commit: ${{ steps.source.outputs.commit }}
      artifact: ${{ steps.handoff.outputs.artifact-id }}
      digest: ${{ steps.handoff.outputs.artifact-digest }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false
      - uses: astral-sh/setup-uv@68559e99cc807c1eb7e9238fd43a15bba460eec2 # v10.3.3
        with:
          version: "0.13.9"
          enable-cache: false
      - name: Assert source and verify original signed evidence
        id: source
        env:
          GH_TOKEN: ${{ github.token }}
          RELEASE_TAG: ${{ github.ref_name }}
        shell: bash
        run: |
          set -euo pipefail
          commit=$(git --no-pager rev-parse "$GITHUB_REF^{commit}")
          mkdir "$RUNNER_TEMP/handoff"
          uv run --no-config --no-project --isolated --no-cache --python 3.15 \
            --with research-repo-tools==0.3.1 python -I -m research_repo_tools \
            --root "$GITHUB_WORKSPACE" release evidence wait tooling/release-evidence.toml \
            --commit "$commit" --attempts 241 --interval 30
          uv run --no-config --no-project --isolated --no-cache --python 3.15 \
            --with research-repo-tools==0.3.1 python -I -m research_repo_tools \
            --root "$GITHUB_WORKSPACE" release assets plan tooling/release-evidence.toml \
            --repository "$GITHUB_REPOSITORY" --event "$GITHUB_EVENT_NAME" \
            --tag "$RELEASE_TAG" --commit "$commit" \
            --output "$RUNNER_TEMP/handoff/handoff.json" --github-output "$GITHUB_OUTPUT"
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        id: handoff
        with:
          name: draft-handoff-${{ github.run_id }}-${{ github.run_attempt }}
          path: ${{ runner.temp }}/handoff/handoff.json
          if-no-files-found: error
          retention-days: 30
  prepare:
    needs: verify
    runs-on: ubuntu-24.04
    timeout-minutes: 30
    permissions:
      actions: read
      contents: write
    steps:
      - uses: astral-sh/setup-uv@68559e99cc807c1eb7e9238fd43a15bba460eec2 # v10.3.3
        with:
          version: "0.13.9"
          enable-cache: false
      - name: Authenticate inert handoff and prepare unpublished draft
        env:
          GH_TOKEN: ${{ github.token }}
          RELEASE_TAG: ${{ github.ref_name }}
          RELEASE_COMMIT: ${{ needs.verify.outputs.commit }}
          HANDOFF_ID: ${{ needs.verify.outputs.artifact }}
          HANDOFF_SHA256: ${{ needs.verify.outputs.digest }}
        shell: bash
        run: |
          set -euo pipefail
          cd "$RUNNER_TEMP"
          cat >handoff-policy.toml <<'TOML'
          schema = 1
          repository = "OWNER/REPO"
          workflow = ".github/workflows/prepare-draft.yml"
          workflow-name = "Prepare GitHub release draft"
          artifact-prefix = "draft-handoff"
          [[jobs]]
          name = "verify"
          steps = ["Assert source and verify original signed evidence"]
          runner-labels = ["ubuntu-24.04"]
          TOML
          uv run --no-config --no-project --isolated --no-cache --python 3.15 \
            --with research-repo-tools==0.3.1 python -I -m research_repo_tools \
            release assets prepare-authenticated handoff-policy.toml \
            --repository "$GITHUB_REPOSITORY" --tag "$RELEASE_TAG" --commit "$RELEASE_COMMIT" \
            --run-id "$GITHUB_RUN_ID" --attempt 1 \
            --artifact-id "$HANDOFF_ID" --artifact-sha256 "$HANDOFF_SHA256" \
            --executing-run-id "$GITHUB_RUN_ID" --executing-attempt "$GITHUB_RUN_ATTEMPT" \
            --output "$RUNNER_TEMP/draft-state" --approve
      - name: Retain journal even after an unconfirmed creation
        if: always()
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: draft-receipt-${{ github.run_id }}-${{ github.run_attempt }}
          path: |
            ${{ runner.temp }}/draft-state/draft-receipt.json
            ${{ runner.temp }}/draft-state/target.json
          if-no-files-found: ignore
          retention-days: 30
      - name: Retain complete preparation state
        if: always()
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: draft-state-${{ github.run_id }}-${{ github.run_attempt }}
          path: ${{ runner.temp }}/draft-state/*
          if-no-files-found: ignore
          retention-days: 30
```

The writer invokes shared installed commands and never imports or executes the
observed checkout. When upgrading, update every planner and writer pin together.

Neither job installs the contributor tool catalog. Verification and extraction of
existing changelog notes need the exact shared Python package and runner Git/gh;
the writer needs that package and gh to authenticate inert evidence and create
the draft. Neither phase compiles Cargo tools, regenerates the changelog with
git-cliff, builds a package or synchronizes project Python groups. Later Cargo
packaging/upload uses the [scoped publication template](../src/research_repo_tools/templates/publish-crates.yml)
and retains consumer-owned native prerequisites. Attachment of already selected
bytes uses the trusted installed release runtime, with no compiler requirement.

The read-only job waits for the exact main-push workflow before planning the
draft. Its explicit 241 polls at 30-second intervals allow two hours of retry
delay, plus provider request time. The 150-minute job limit leaves 30 minutes
for bootstrap, requests, verification and handoff upload. The writer retains a
separate 30-minute budget. Neither waiting nor verification rebuilds source or
reacquires benchmarks. Failed or mismatched runs stop; the subsequent planner
still authenticates the artifacts and rechecks the original source.

Size the polling and outer job budgets together for the consumer's complete
producer path, including signing and queue delays. Longer pipelines may select
more polls (up to 721) while leaving outer-job time for bootstrap and verification.
Measure cold and warm setup plus complete job time on the adopting hosted
workflow and adjust for actual artifact sizes; these budgets are operational
limits, not measured durations. If the writer times out, use the original
retained state and recovery procedure below.
Record the workflow/source revision, supplying package version and artifact
identity, runner, cache state, run/attempt, setup and operation durations, total
job duration and configured timeout in the owning tracker or CI record. Include
approval waits where applicable, distinguish queue time from execution, and
justify the remaining budget margin. Unmeasured timing remains pending.

Keep the read-only handoff's producer run/attempt and artifact ID/digest with the
preparation journal. The writer's final receipt artifact is a different handoff:
record its own immutable ID/digest and producer run/attempt for recovery and
attachment. A digest carried inside the same unauthenticated ZIP is insufficient.
The automatic retrieval command below can authenticate and freeze that original
selection. Explicit original IDs remain available for deliberate manual recovery.
Both routes verify the original ZIP digest and provider association before
extracting the expected inert files. Never select an artifact by latest name or
silently substitute a later attempt.

The example blocks automatic Actions reruns and new runs for tags already in
this workflow's retained history. Keep that workflow identity and history intact
for every tag that could be retriggered. GitHub history is not a permanent intent
ledger: deletion, retention expiry, a replacement workflow or another writer can
remove or bypass this guard. Consumers that allow those operations must use a
durable repository/tag intent ledger and require reconciliation whenever its
history is unavailable, before authorizing a fresh receipt.

A recovery workflow must authenticate and restore all four original state files (producer.json,
handoff.json, draft-receipt.json and target.json when captured) before repeating
prepare-authenticated with the original producer/artifact assertions and its
current executing-run/attempt assertions. Missing journals stop automation.
The writer reserves a new state directory together with its first journal only
after pre-effect checks pass. A rejected check before reservation leaves no
partial directory. While the original execution remains active, retry with the
same original handoff. A later run still requires original retained state.
Recovery cannot regenerate notes, reselect evidence or start with an empty receipt.
It needs the same repository/tag serialization group as every other writer.
Upload-on-failure cannot guarantee durability after hard runner termination or
artifact upload failure. If the journal was not retained, stop automation and
reconcile provider/audit state manually before any further creation. Do not
treat a new workflow run or a missing receipt as permission to replace a draft.

### Preparing a draft in a trusted local project

For a manual preparation from a trusted project, the recipe uses that project's
Justfile and uv environment. Supply the previously verified selection and retain
the original receipt and target for every retry. CI writers use the isolated
authenticated workflow above.

```sh
just release-assets prepare /trusted/evidence.toml \
  --repository owner/repository --tag v1.2.3 --commit FULL_COMMIT \
  --expected /trusted/selection.json --expected-title v1.2.3 \
  --notes /trusted/notes.md --receipt /durable/draft-receipt.json \
  --output /trusted/target.json --approve
```

## Retrieve original preparation output

The `release assets retrieve` command supplies the authenticated captured
target needed for post-merge draft review. It does not run preparation, look up another
draft by tag, build packages, acquire measurements or authorize publication.
Keep this separate policy in `tooling/draft-receipt.toml`, with the actual
repository and workflow filename. For the workflow above:

```toml
schema = 1
repository = "OWNER/REPO"
workflow = ".github/workflows/prepare-draft.yml"
workflow-name = "Prepare GitHub release draft"
artifact-prefix = "draft-receipt"

[[jobs]]
name = "verify"
steps = ["Assert source and verify original signed evidence"]
runner-labels = ["ubuntu-24.04"]

[[jobs]]
name = "prepare"
steps = ["Authenticate inert handoff and prepare unpublished draft", "Retain journal even after an unconfirmed creation"]
runner-labels = ["ubuntu-24.04"]
```

Run the consumer's `release-assets` wrapper from the reviewed checkout selected
from the merged PR. Use the same `TAG` you pushed. The command reads the commit
from that checkout independently of the receipt. Run `just release-status` and set `HANDOFF_DIR`
to the absolute commit-specific directory it prints.

```sh
RELEASE_DIR="${HANDOFF_DIR:?Set HANDOFF_DIR first}/draft"
just release-assets retrieve tooling/draft-receipt.toml \
  --tag "$TAG" --commit "$(git rev-parse --verify HEAD)" --output "$RELEASE_DIR"
RELEASE_TARGET="$RELEASE_DIR/target.json"
```

The destination must be outside the consumer root. First retrieval requires one
unambiguous retained push run for the tag, successful original attempt 1 and all
declared jobs/steps. It authenticates the immutable artifact's exact ID, provider
SHA-256 and two-file inventory, then stores `selection.json`, `target.json` and
`draft-receipt.json` together. The target records the original release ID; feed
that file to the existing `release assets verify` / `upload --target` commands.
Consumers still own acquisition selection, stage/publish wiring and approval.

Repeating the same command automatically revalidates `selection.json` and its
original run/attempt/artifact ID/digest. It never discovers a replacement after
capture. Missing, expired, failed, changed or incomplete records stop. Preserve
exclusive control of the output directory; local records are assertions, not
offline authorization tokens. The asset APIs still revalidate the release itself
immediately before their effects.

For a deliberately reviewed original run, `--run-id ORIGINAL_ID` bypasses automatic
history selection while retaining every source, workflow, original-attempt, job
and artifact check. It cannot replace a captured selection. To restore the same
selection into a new directory, pass `--expected /trusted/selection.json`.
Neither option permits a later attempt or unauthenticated receipt bytes.
Failed preparation with only a pending journal uses the explicit recovery flow
below; successful automatic retrieval requires both captured receipt files.

GitHub run metadata reports a short `head_branch` for both branch and tag pushes.
Retrieval therefore verifies the workflow bytes at the independently asserted
commit and requires a push trigger containing only `tags` or `tags-ignore`, with
no `branches` or `branches-ignore`. A workflow supporting both namespaces is not
accepted, even when a branch and tag happen to point at the same commit.
[GitHub's trigger rules](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onpushbranchestagsbranches-ignoretags-ignore)
define this distinction. The existing main-push evidence policy remains separate.

See the [Python retrieval contract](release-evidence-api.md#tag-push-receipt-retrieval)
for the typed selection modes and frozen identity fields.

## Retry and recovery

Preserve the original receipt on both success and failure. After a confirmed
creation, retry against its captured release ID. Missing, replaced, published,
prerelease, immutable, renamed or edited drafts reject. Existing assets are
never changed. Preparation cannot repair drift by editing or deleting a release.

In v0.3.0, when GitHub's complete release listing succeeds but omits the captured
draft, the writer rechecks the listing up to twice, with waits of one and two
seconds. Conflicting IDs and malformed responses still stop validation. The
rechecks use the captured release ID and issue no creation request.

An ambiguous POST outcome retains a pending journal. Inspect the actual release
and provider/audit history independently. If the reviewed release ID matches the
original assertions, rerun the same CLI command with
`--recover-release-id REVIEWED_ID` and the original receipt, evidence and notes.
Recovery performs live validation and captures that ID without a POST. If no
release exists, leave the pending intent unresolved; this API intentionally
provides no automatic reset or replacement. A maintainer must reconcile the
operation outside automation. Captured IDs cannot be replaced through recovery.

Non-cancelling serialization limits cooperative races; it cannot supply a GitHub
transaction. Concurrent external writers and tag changes after the last GET can
still race creation. In particular, GitHub may create a missing tag at
`target_commitish` if it disappears between the final GET and POST. Rechecks
detect observable drift and preserve the journal;
they cannot undo a release or guarantee an atomic remote snapshot.

## La-stack migration map

After the verified supplying package is pinned and installed integration passes,
replace the consumer's manual temporary-notes/`gh release create` block
with the tag-triggered read-only verification and no-checkout preparation above.
Retain these consumer-owned steps and boundaries:

| Existing responsibility | Resulting flow |
| --- | --- |
| Pre-tag `release-evidence` | Keep the exact final-main signed selection; preparation revalidates it without builds or a new test matrix |
| Generated release notes | Generate with read-only credentials; freeze original bytes in the authenticated handoff |
| Manual draft creation | Replace with `release assets prepare-authenticated`; retain receipt and captured `ReleaseTarget` |
| Manually copied preparation run/artifact IDs | Use `release assets retrieve` once, then retain its frozen selection and captured target for every retry |
| Owner-selected `transfer.json` | Keep independent explicit selection and its original provenance; preparation never acquires measurements |
| Draft-first attachment | Attach only to the captured ID using the existing asset API and trusted target handoff |
| Immutable release assets | Preserve exact-byte retry checks and refuse conflicting uploads; never overwrite |
| Maintainer publication | Keep explicit review and publication approval after all attachments and gates |
| crates.io publication | Keep Cargo gates, credentials and approval-time source/evidence/tag revalidation in the consumer |

Signed source validation does not prove byte-identical Cargo archive promotion.
Scientific workloads, retained measurements, Cargo publication and account
configuration remain consumer-owned. Record the supplying package version and
installed integration results in the consumer's adoption issue; upstream source
validation alone does not establish downstream release readiness.

## MCMC controller migration

After validating the published package in the consumer, replace the
generic source-event/protected-main/check/evidence/notes controller in
`tooling/prepare_release.py` with `release assets plan` and
`release assets prepare-authenticated`.
Retain package identity, stable-tag triggers, named checks and app IDs, evidence
and signing policies, concurrency and approval decisions in reviewed consumer
configuration. Preserve original state artifacts and the explicit recovery path.
The existing retrieve command still consumes the separate two-file receipt
artifact; full writer recovery uses the four-file state artifact. Publication,
benchmark acquisition and domain tests remain separate consumer operations.

## Stage after the original writer lost the creation response

Use the reviewed release checkout and the pre-tag native evidence handoff. Confirm the
numeric release ID independently from the original creation or a trusted provider
audit record. A draft found by tag or matching notes alone cannot establish this ID.
Keep the tag serialized throughout recovery. Pass the confirmed ID and original tag-push
run ID on every stage, review and publish invocation for this recovered draft.

```sh
just release-stage --recover-draft "$WRITER_RUN_ID" "$ORIGINAL_RELEASE_ID"
just release-benchmarks "$TAG"
just release-inspect "$TAG"
just release-review "$TAG" --recover-draft "$WRITER_RUN_ID" "$ORIGINAL_RELEASE_ID"
just release-publish "$TAG" --recover-draft "$WRITER_RUN_ID" "$ORIGINAL_RELEASE_ID"
```

When a benchmark workflow is configured, wait for its verification job to succeed
before review. The original writer run must still be on attempt one. Its verify
job must have succeeded, its prepare job must have failed at the writer step,
and its journal retention step must have succeeded.
List the writer step first in that job's receipt-policy requirements. The command
downloads the original draft-handoff, draft-state and receipt artifacts by provider
ID and digest. It checks the producer, both copies of the journal, the exact notes,
signed selection and live release before staging. Both writer artifacts must retain
the same journal. A pending journal requires the independent ID above. A captured
journal must contain that ID. If the writer saved `target.json`, both artifacts
must contain the same target matching the captured journal and independent ID.

Stop if any ID, original artifact, provider history, notes or signed selection is
missing or conflicting. Keep all records for manual reconciliation. After a partial
upload, repeat the same staging command to verify and reuse the original asset IDs.
