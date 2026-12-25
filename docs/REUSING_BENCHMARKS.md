# Reusing benchmark acquisitions

<!-- rumdl-configure-file { "MD033": { "allowed-elements": ["a"] } } -->

Consumers own workloads, scientific acceptance, output declarations, and thin
recipe/workflow wiring. The shared package owns acquisition, trial receipts,
validation, archive conversion, and evidence mechanics. See the
[API and trust contract](candidate-reuse-api.md).
The procedure below acquires scheduled pairs. For a first release without a
predecessor, follow the [current-only procedure](candidate-reuse-api.md#first-stable-release)
with unscheduled schema-5 measurement and complete-run v6 evidence. If earlier
stable releases exist but predate the workload, [start a benchmark series](#starting-a-benchmark-series-after-earlier-releases).

## Step 1: prepare and acquire

Run `just release-dependencies` before collecting reusable evidence. Owner
capture checks the published dependencies again before timing. Development
rehearsals can use exact Git pins without owner capture or release intent.
Switching pins changes the measured inputs. See [upstream provenance](dependency-provenance-api.md).

Before acquisition, set the prospective package version and finish source,
dependency, build, harness, fixture, command/feature, and tool changes. Declare
measurement schema 6, the exact report/document output exceptions, and a schedule:

```toml
schema = 6
outputs = ["README.md", "docs/performance.md"]

[schedule]
order = "alternating"
trials = 4
```

Keep the existing `[[suites]]` declarations from the suite-measurement template.
For reproducible randomized order use `order = "randomized"`, an even `trials`
count, and an explicit unsigned 64-bit `seed`. `sequential` accepts one or more
trials and has no seed; it does not claim counterbalancing. These controls belong
to the measurement declaration read by `performance prepare` and `performance
release`. `PerformanceRelease.order = "published"` continues to choose release
history; it does not choose acquisition order. Editing the declaration after
preparation invalidates the saved preparation.

Configure a schema-2 report using the `complete-report.toml` template before acquisition. In each suite's
`[suites.measurement]` table, set `context = { repository = "owner/project", acquisition-owner = "local" }`
with the repository from the release workflow. With `--release-intent`, preparation,
acquisition, capture, and subsequent release evidence acceptance share the
external tag handoff's `acquisition` directory. This location works across shells.

```sh
just performance-prepare tooling/performance-release.toml --release-intent --checkpoint target/release-trials
just performance-release tooling/performance-release.toml --release-intent --checkpoint target/release-trials
just performance-readme tooling/performance-release.toml
```

This is one bounded campaign containing the declared trial slots. Each paired
suite uses fresh exports/output trees. For each suite, the declared
phase order is executed before advancing to the next suite. Alternating order
starts baseline/current, then current/baseline. Randomization ranks zero-based
trial indices by SHA-256 of the ASCII string `rrt-schedule-v1:SEED:INDEX`, with
index as the tie-breaker; the first half run current/baseline. The declaration
retains the resulting entire schedule. No consumer chooses a fresh seed later.

Before promoting the report, the command saves the original run, evidence manifest,
policy, publication receipt, and both SHA-256 digests in the owner directory.
Retain this handoff independently of the release PR. If capture or promotion
fails after measurement, run
`just performance capture tooling/performance-release.toml --release-intent` to
retain or verify the original scratch payload and envelope. Add `--promote` to
publish their report. After an interrupted measurement, resume the original
`performance-release` command with its original checkpoint and `--resume`.
Prepare checks the selected checkpoint, owner and scratch before fetching tags
or rediscovering the release pair.

To reuse an older external owner, set `RRT_RELEASE_ACQUISITION` to its absolute
path in each release shell, including the shell running `just release-evidence`.
An explicit `--owner` takes precedence during preparation, measurement and
capture. Alternatively, move the intact owner directory, including its independent
digests, to the unused canonical acquisition path under the tag handoff and use
`--release-intent`. Capture verifies the retained evidence before optional promotion.
For Python adapters, see the [publisher contract and capture hooks](candidate-reuse-api.md#committed-publisher-evidence).
Commit the generated outputs to the preparation PR. Run the
[offline preflight](candidate-reuse-api.md#offline-preparation-preflight)
on its clean commit before merging.

If a secret scan flags retained Criterion Tukey statistics, use the
[pinned scan and recovery procedure](RUNNING_CHECKS.md#recovering-an-acquired-benchmark-release)
before push and after merge. Keep the original acquisition and tracked
Gitleaks policy unchanged.

Complete-run v5 retains original v4 payload/envelope bytes per trial, unique trial
and suite sessions, observed phase start/end timestamps, and exact execution
order. Reports show each trial separately. A table/CSV/plot consumer must explicitly
select a trial with `select_trial`; schema-2 README configuration requires
`trial = 1` (or another declared trial). The README labels that selection. Keep
the complete v5 evidence beside derived views; selecting a trial does not make
its v4 payload standalone proof of counterbalancing. Pooling within-phase
Criterion samples does not create independent trials or significance evidence.

### Reviewing a large archived payload

This procedure requires research-repo-tools 0.3.3 or later. Pin the exact
published version in the consumer. Before acquisition, record in the consumer's
review policy that offline preflight verifies **one raw payload for this
acquisition** and that local CodeRabbit review covers every other changed file.
Benchmark code, workload and report declarations, envelopes, indexes, figures,
reports, and scientific interpretation stay in review.

Run [candidate preflight](candidate-reuse-api.md#offline-preparation-preflight)
on the clean preparation commit with the original owner handoff and independently
trusted acquisition and publication digests. Stop on failure. The verified
publication receipt binds the report declaration's `archive` and run identity
to the exact committed bytes. For `archive = "docs/performance-runs"`, the
eligible path is `docs/performance-runs/runs/<identity>/run.json`. For
`archive = "docs/performance/runs"`, it is `docs/performance/runs/runs/<identity>/run.json`.

From the repository root, use the same `preparation_commit` and protected
`owner` directory as preflight. The following Bash commands use jq and the
consumer's normal review recipe. Start a disposable worktree at the PR's
merge base. Stage the preparation tree there and restore just the verified
payload to its base state. The two quiet comparisons check every other staged
path against the preparation commit and the selected path against the base.

```bash
set -eu
base_ref=origin/main
base_tip=$(git rev-parse --verify "$base_ref^{commit}")
base=$(git merge-base --all "$base_tip" "$preparation_commit")
raw=$(jq -er '.archive + "/runs/" + .identity + "/run.json"' "$owner/publication.json")
review_tree=$(mktemp -d)
git worktree add --detach "$review_tree" "$base"
git -C "$review_tree" restore --source="$preparation_commit" --staged --worktree -- :/
git -C "$review_tree" --literal-pathspecs restore --source=HEAD --staged --worktree -- "$raw"
git -C "$review_tree" diff --cached --quiet "$preparation_commit" -- . ":(top,exclude,literal)$raw"
git -C "$review_tree" --literal-pathspecs diff --cached --quiet "$base" -- "$raw"
git -C "$review_tree" diff --quiet
test -z "$(git -C "$review_tree" ls-files --others --exclude-standard)"
git -C "$review_tree" diff --cached --name-status --no-renames "$base"
(cd "$review_tree" && just review "$base_ref")
test "$(git rev-parse "$base_ref")" = "$base_tip"
```

Retain the preparation SHA, base SHA, exact excluded path, preflight result,
and terminal review record together. Check review coverage against the staged
inventory and resolve findings. Any provider-reported skipped sibling blocks
the gate. Repeat on changed inputs or a changed comparison base. Run the
consumer's security, CI and scientific checks on the full preparation tree.
After recording the result, discard the disposable staged copy with
`git worktree remove --force "$review_tree"`.

## Step 2: freeze final release evidence

Wait for the required native CI evidence on the final main commit. From its
clean checkout, set `release_commit` to the independently selected full commit
ID. Obtain both digest values from the trusted Step 1 handoff.
Use a separately installed interpreter (on Windows, its
`Scripts/python.exe`) and a durable directory outside the checkout for the
final policy and acceptance. This can run before tag or draft creation.

```sh
/trusted/release-tools/bin/python -I -B -m research_repo_tools release evidence candidate tooling/release-evidence.toml \
  --checkout . --commit "$release_commit" --policy-output /durable/final-policy.json \
  --policy "$owner/policy.json" --payload "$owner/run.json" --manifest "$owner/evidence.json" \
  --acquisition-sha256 "$acquisition_sha256" \
  --publication-receipt "$owner/publication.json" --publication-sha256 "$publication_sha256" \
  --output /durable/accepted.json
```

Final acceptance checks the source binding again and verifies the signed native
evidence for this commit. Add `--format summary` for a concise verification result.

After Step 2 succeeds, create and push the release tag, then follow the consumer's
package and draft-release procedure. A final source, dependency,
harness, fixture, plan, command, feature, or tool change requires another Step 1
acquisition. A matching version or subset of Rust files is insufficient. The
original candidate revision, dirty status, tools, host, session, and collection
times remain unchanged; the acceptance binds them to the final commit separately.

## Packaging, approval, and retries

Derive the archive with `plan_candidate_archive` and publish its immutable plan.
The derived bytes must match the archive digest frozen in Step 2. Rendering and
packaging never run acquisition or scientific gates. A conflicting existing output
fails instead of replacing history. Fix presentation/configuration outside the
measured-input contract and retry the read-only operation; retained raw evidence
does not need reacquisition. Calling `performance release` deliberately measures
again and is not a rendering retry.

At approval, rerun the candidate verifier with `--acceptance /durable/accepted.json`
and a new output path. Reverify the current native selection, whole-tree binding and
original acquisition before acquiring publication credentials. Verify the private
archive copy against the frozen acceptance and captured draft target, then pass
that same path to the existing asset uploader. Upload retries keep the exact
accepted bytes and target. Draft state, remote tag, protected environments, token
separation, and downloaded-asset byte checks remain required.

If a selected artifact expires, is replaced, or a native run/attempt changes,
approval fails. Explicitly review a new selection into a new acceptance file;
never replace the approved file silently. If only publication failed, retry from
the original accepted evidence without acquisition or preflight benchmarks.

Keep final acceptance, native attestations and derived archive receipts outside
committed source; they bind the final commit and cannot be committed into that
same commit. Implementation, maintainer-approved patch publication, and consumer
adoption are separate gates. Verify the supplying published package before
adoption; consumer migrations do not block upstream publication.

## Starting a benchmark series after earlier releases

Use a series when earlier published releases predate the workload.
Copy the suite measurement template to `benchmark-series/ID.toml` and point
the release workflow's `measurement` at that path. Keep the suite declarations,
local owner context, and schema-2 report from Step 1. Set these top-level fields
to the series ID, first participating tag, and exact native case IDs per suite.
Keep the declaration path, series ID and first tag stable. Give each suite
an explicit semantic `contract` and update it when its meaning changes.

```toml
# benchmark-series/complete-suite.toml
schema = 5
outputs = ["README.md"]
benchmark-series = { id = "complete-suite", first-release = "v1.2.0", workloads = { extended = ["extended/size-2"] } }
```

Configure the release workflow with `mode = "infer-release"` and
`order = "version"`. Preparation enumerates stable GitHub releases, resolves each
published tag to its commit, and reads the measurement declaration from that
Git tree. Make the historical objects available locally first. A complete tree
listing establishes whether the declaration existed. An inaccessible object,
failed provider request or changed series identity stops selection. The preparation
records the release IDs, tags, commits, and matching contract digests. Review
that record before measurement. The initial release must match `first-release`.

Use the same three recipes for initial and subsequent releases. Choose new ignored
scratch paths and a new trusted owner directory for each acquisition.

```sh
just performance-prepare tooling/performance-release.toml
just performance-release tooling/performance-release.toml --owner "$owner"
just performance-readme tooling/performance-release.toml
```

For the initial README, configure a schema-2 publication from the report
archive with current-phase series, `[provenance.current]`, and references for
`version` and `tag`. Omit comparisons, the ratio SVG, and baseline references.
Declare the README and any generated figures in `outputs` before acquisition.
The report and README reuse the original samples and timing intervals. Review
the resulting files with the consumer's scientific gates and the final commit.

### Choosing a history policy for a successor

Set `history-policy` at the top level of the same series declaration, before
any TOML tables. Preparation still verifies the full published history and
binds the latest participating version to its tag and commit.

| Goal | Policy | Acquisition |
| --- | --- | --- |
| Publish the current measurements alone | `"current-only"` | Schema 5 without a schedule. Use the initial README layout. |
| Compare equivalent workloads and retain other results as absolute timings | `"compatible"` | Schema 6 with a schedule. Select a numbered `trial` for the README. |
| Require the same inventory and contracts across releases | `"paired"` (default) | Schema 6 with a schedule. Configure both phases for the README. |

A current-only successor keeps the series ID and published history. It records
that comparison was not requested and never builds or measures the old tag.
Include every required current workload and peer in the declaration. Discovery,
correctness gates, complete samples, provenance and uncertainty remain required.

For compatible comparisons, declare the exact **current** inventory. Include
only matching IDs from the previous release in the baseline command of a
shared suite. Use the harness's own filters to limit timing. RRT runs the
declared command unchanged. Native discovery may list retired cases and the
evidence retains that full list.

When using per-case counts, provide a count for every shared ID. Acquisition
and replay ignore counts for retired cases. A fixed baseline inventory must
match the shared IDs exactly. Missing shared IDs and unexpected timing output
fail validation.

Split workloads with different semantic contracts into separate suites.
A new suite or changed contract runs only on the current release.
Retired workloads stay in the archive. The report explains each omission.
Matching IDs alone cannot justify a ratio. The measured inputs, harness,
commands, sample counts, host, environment and configured compatibility
fields must agree. A failed build or missing observation fails acquisition.

Changing policy or history invalidates a checkpoint. Start a new acquisition
with separate scratch and owner paths. Declarations without a series keep
their existing rules. The repository's first-release command continues to
require empty stable published history.

### Recovering a series candidate

If the raw payload and envelope exist, retry handoff and report promotion with
`just performance capture tooling/performance-release.toml --owner "$owner" --promote`.
A README retry uses `just performance-readme tooling/performance-release.toml`.
To retry a current-only series README with independent assertions, pass
`--current-release` and `--current-revision` with the prospective tag and the
base commit of the measured working tree from the trusted Step 1 handoff.
Keep the original preparation and independent handoff digests. Follow
[Step 2](#step-2-freeze-final-release-evidence) and the [attachment procedure](#packaging-approval-and-retries)
for the reviewed commit. The verifier enumerates history again at acceptance
and approval. After publication, version 0.3.3 or later accepts that history
plus the selected immutable stable release at the final commit. It verifies the provider ID and
tag, the resolved commit, and the workload contract from the tagged tree.
Every earlier record must still match. Added unrelated releases, removed
records, or changes to a predecessor's ID, commit or contract invalidate the
selection. Preparation and acquisition still require a prospective tag newer
than all published stable history. Reuse the saved acceptance at approval,
or explicitly select renewed native evidence into a new acceptance file.
Native/package evidence, archive derivation, attachment retries, and approval
all refer to the original acquisition. The consumer owns scientific
compatibility, Cargo guarantees, and release approval.

## Release recovery decisions

Use this table when an existing release candidate fails or needs another PR.
The [release recovery guide](RECOVERING_RELEASES.md) owns tag/draft replacement;
this section determines what happens to the measurements. A new tag object or
draft does not by itself require new timing, but a corrected commit must pass
the original acquisition contract before its raw data can be reused.

| What changed or failed? | Acquisition | Final acceptance and publication |
| --- | --- | --- |
| Preparation wait, rendering, capture, promotion, or upload failed; selected inputs and commit are unchanged | Preserve the original raw data and owner receipts. Retry the owning recovery/derivation operation. | Verify final acceptance and live native evidence before publication. Retain the captured target for an upload retry. |
| New commit changes only exact predeclared, eligible output paths or matches the frozen publisher receipt | Reuse only after whole-tree and original-policy verification succeeds. | Require complete native CI for the new commit and a newly reviewed Step 2 acceptance outside the checkout. |
| Source, dependency, lockfile, harness, workflow, script, command, tool, plan, fixture, or another nonexempt path changed | Finish those changes, then perform a new Step 1 acquisition under a newly frozen policy. | Generate/review outputs and obtain final-commit native evidence and Step 2 acceptance. |
| Native artifacts expired or the selected run/attempt changed; acquisition inputs remain valid | Existing raw data may still qualify. CI evidence recovery does not itself measure again. | Obtain a complete trusted producer/validation attempt. Preserve the superseded handoff and review a new acceptance using the procedure below. |
| Independent acquisition digest, owner evidence, or required publication receipt is missing or corrupt | Recover the authentic original handoff. If it cannot be recovered, reacquire with a new trusted handoff. | Never manufacture an independent digest from the candidate being checked. |
| Draft replaced for an otherwise accepted candidate | Preserve raw evidence if its reuse contract still passes. | Capture the new draft target and derive/reverify its attachment. Old target and upload receipts belong to the old draft. |

For consumers using `just release-evidence`, the native selection can already be saved when benchmark acceptance fails.
If the selected native attempt is unchanged and its original artifacts are still available and unexpired on GitHub, restore the acquisition inputs and retry.
When the artifacts have expired or disappeared, obtain a complete new signed attempt before renewing acceptance.
For a renewed native attempt on the same **untagged** commit, obtain maintainer approval and move the entire commit directory printed by
`just release-status` to a previously unused sibling. Keep the original acquisition directory and its independent digests available.
Run `just release-evidence` and review the renewed native and benchmark acceptances before tagging. After a tag push, the original draft receipt
also binds its native selection. Follow the [consumer recovery guide](../src/research_repo_tools/templates/RECOVERING_RELEASES.md#recover-the-original-signed-evidence)
to reconcile that receipt and draft before proceeding.

The original policy compares the **whole tree**, including file names, bytes,
and executable bits. Its output exceptions must already name exact eligible
nonexecutable Markdown, reStructuredText, CSV, or SVG paths. A document consumed
by a build, gate, or workload is an input; its extension cannot exempt it.
Committed shared-publisher evidence has a separate frozen exact-byte receipt.
Do not widen output exceptions after acquisition to accommodate a fix.
“Documentation-only” and “release-workflow-only” are not sufficient evidence for
reuse. See the [binding contract](candidate-reuse-api.md#source-and-trust-contract).

Preserve original revisions, dirty state, hosts, tools, sessions, timestamps, and
raw bytes. A new acceptance binds that historical acquisition to the corrected
final commit; it does not relabel the measurements as having run on that commit.
Save new acceptances separately and retain superseded approvals for audit.
After a required fresh acquisition, use its new independently frozen handoff
for Step 2; the old acquisition's policy and approval remain historical evidence.
The older [exact-tag v1 transport](benchmark-reuse-api.md) retains its own identity
rules; it does not acquire these candidate output exceptions automatically.

### Recover a lost benchmark dispatch response

The first `just release-benchmarks "$TAG"` saves the exact dispatch request as `benchmark-dispatch.json` in the commit directory
shown by `just release-status`. A successful response also saves the run ID and request digest in `benchmark-dispatch.run.json`.
If the response was lost, keep the original request. Use the configured workflow's history and the original release commit and tag
to identify the run. If the evidence does not distinguish it from another dispatch, stop for maintainer reconciliation.

The consumer's benchmark workflow must retain the original workflow-dispatch inputs for draft review, publication and recovery.
Write the following JSON from GitHub's event and upload that file with a pinned `actions/upload-artifact` step under the name
`benchmark-dispatch-${{ github.run_id }}-${{ github.run_attempt }}`. Keep the artifact available through publication and the release's recovery window.

```bash
jq --arg run "$GITHUB_RUN_ID" --arg attempt "$GITHUB_RUN_ATTEMPT" \
  '{run: $run, attempt: $attempt, inputs}' "$GITHUB_EVENT_PATH" > "$RUNNER_TEMP/benchmark-dispatch.json"
```

Run `just release-benchmarks "$TAG" --recover-run "$BENCHMARK_RUN_ID"` with the original numeric ID.
It checks the repository, workflow path, event, tag, commit and attempt, and verifies the GitHub artifact's ZIP digest.
The recorded tag, transfer and digest must match the original request. On success it restores the local receipt and prints
the existing run URL. If multiple runs match the workflow, tag and commit, restore `benchmark-dispatch.run.json` from a trusted backup.
The receipt has two fields. `run` is the integer run ID from GitHub's original dispatch response. `request_sha256` is the lowercase
SHA-256 hex digest of the exact bytes of the local `benchmark-dispatch.json`. If you retained the original response separately,
you can reconstruct the receipt from that ID and the saved request. If the original ID is unknown, preserve the handoff for reconciliation.
Review and publication authenticate the live run, hosted input artifact and successful verifier for that original attempt.

<a id="adopt-the-v037-staged-benchmark-workflow"></a>

### Adopt the staged benchmark workflow

In each repository that stages release benchmarks, include the workflow update in the same adoption PR as the RRT pin and lockfile.
Render the workflow from the new pin into a new file and compare it with the checked-in copy. Substitute the repository owner and name.

```sh
just templates release-benchmarks.yml --owner OWNER --repository REPO --output release-benchmarks.next.yml
diff -u .github/workflows/release-benchmarks.yml release-benchmarks.next.yml
```

Install the rendered workflow at the configured path and remove the comparison file. Preserve the consumer's native CI policy, acquisition
settings and archive name. Remove the old `benchmark-job` and `benchmark-step` overrides from `tooling/release-workflow.toml`.
Replace any repository-local final draft check with the shared job. Check the rendered sequence in the adoption PR:
`runtime`, `fetch`, `verify`, then `confirm-draft`. On the next staged release, retain the successful run with the release evidence.
Repositories that publish without staged benchmarks only need the applicable parts of the pin upgrade.

When adopting v0.3.8, update the workflow even if you already use v0.3.7.
Check that `confirm-draft` allows 270 minutes. The release, paginated inventory,
tag ref and up to five annotated tag objects can take eight reads. Three
ten-minute attempts per read plus one- and two-second backoffs take up to
240 minutes and 24 seconds. The 241-minute read budget leaves 29 minutes
for setup and failure reporting.

The `fetch` job allows 330 minutes. It checks the draft before and after
downloading the staged files. Two inventory checks and up to 64 downloads
cannot each use their full retry allowance in one job. They share a
300-minute deadline, leaving 30 minutes for setup, upload and reporting.
In both jobs, authenticating earlier attempts uses the same deadline.
An expired deadline alone does not authorize recovery. Require the hosted
marker described below and keep the original transfer.

The final job reads the numeric draft ID, the tag's commit and the complete inventory after the staged bytes have been verified.
It checks each asset's ID, name, size, digest and uploaded state. Deleting and uploading identical bytes creates a new ID and fails confirmation.
The job uses the authenticated runtime and reads only metadata from the draft. Review and publication require both verification jobs to succeed
on the same attempt and recheck their recorded job IDs. Finish an in-progress release with its original locked controller and tagged workflow.

### Resume a terminal benchmark fetch failure

When the generated workflow records **Confirm exhausted GitHub read retries** during initial retrieval or final draft confirmation,
run `just release-benchmarks "$TAG" --resume-fetch "$BENCHMARK_RUN_ID"`.
Keep the commit directory, staged assets and original measurements. The command authenticates the dispatch receipt,
checks the complete live draft inventory and records the failed draft read, its job and reason and the next attempt in
`benchmark-recovery-ATTEMPT.json` before requesting a full rerun of the same workflow run.
Review and publication recheck each failed attempt, its authorization and the successful verifier's input receipt and job ID.
If GitHub explicitly rejects the request, the command reports the HTTP status and releases the claim. Correct the reported problem
(for example, grant the credential Actions write access after HTTP 403), then repeat the same command from the original handoff.
If the process stops or loses the response, keep the claim and inspect the original run for the authorized attempt.
Once that attempt appears, repeat the same command to continue it. The previous attempt can still show failure while GitHub processes a rerun request.

To reconcile a claim for an unsent or rejected request, first ensure all controllers for this handoff have exited. Match the request to its repository,
run ID and attempt using the controller's request log. Confirm that the request never left the controller or that GitHub explicitly
rejected that POST (HTTP 400, 401, 403, 404, 405, 422 or 429). Check the original run again for the authorized attempt.
If it has not started and that evidence accounts for the request, move the claim to a separate evidence directory alongside the
request log, correct the cause and repeat the same command. Without that evidence, preserve the claim and hold publication.
Missing receipts, a failed content check or a workflow without evidence of exhausted retries also require a publication hold.

### Verify a staged Python benchmark

The generated release-benchmarks workflow checks either signed Cargo archives or Python distributions against the configured native CI policy.
For a Python workflow with a separate draft preflight, run the installed verifier outside the release checkout after that job succeeds.
Pass the captured target file,
that job's attempt output, the package name and the benchmark asset name from the consumer's release policy.

```bash
research-repo-tools release workflow check-python-benchmark \
  --repository "$GITHUB_REPOSITORY" --package "$PACKAGE" --benchmark-asset "$BENCHMARK_ASSET" \
  --target target.json --preflight-attempt "$PREFLIGHT_ATTEMPT"
```

The command reads the original Actions dispatch inputs, matches the numeric draft and asset IDs, and retrieves the complete
transfer into a temporary directory. It compares each distribution's SHA-256 with the frozen native acceptance and verifies
the benchmark archive against the retained acquisition policy. The transfer digest must come from the independently approved
handoff. A provider-backed acceptance retains that guarantee. Live signature verification belongs to the original native evidence gate.

For programmatic review, `release_staging.staged_inventory(target, transfer, transfer_sha256)` returns a
`frozenset` of `(name, asset_id, size, sha256)` after validating the complete transfer against the expected target and digest.
Compare this set with the live draft inventory at review.

## Interrupted acquisition and limitations

Schema-6 recovery retains a contiguous completed trial prefix and the contiguous
completed paired-suite prefix within the next trial. Resume rechecks original
sources/environment and freshly prepares every suite to check host, tools,
dependencies, inventories, policies, declarations, and gates against retained
assertions, including interrupted attempts, before any new timing. It retains
every durable completed pair and repeats the first uncommitted pair in full,
in its original scheduled phase order. It never borrows an interrupted phase.
The schedule and measurement budget of completed slots do not change; retries
are additional, explicitly disclosed work.

The exclusive schema-2 checkpoint adds a checksummed append-only event journal.
Starts precede timing; phase receipts retain accepted raw bytes and provenance;
paired-suite commits precede the next suite. Interrupted attempts remain in a
versioned trial lifecycle, outside accepted paired samples. On caught phase
failure, opaque output is retained up to 4,096 files and 16 MiB per attempt.
Absent, unreadable, unsafe, or oversized output has an explicit capture status;
a hard-killed process can leave partial bytes unavailable. Such an unfinished
attempt has no invented finish time. Recovery records its own observation time
and a separate collection segment. If all pairs committed before interruption,
recovery validates and finalizes them without measuring again. Completed trial
payloads, sessions, timestamps, order receipts, and raw bytes remain exact.

Missing/duplicate/reordered receipts, gaps, changed declarations/seeds, partial
event records, and corrupt checkpoints reject resume. An unresolved writer lock
requires explicit operator recovery after verifying exclusive ownership; it is
never stolen. Legacy schema-1 checkpoints can retain completed whole trials, but
their interrupted trials lack lifecycle receipts and still reject resume. Preserve
those acquisitions and use a fresh checkpoint. Existing complete-run v5 evidence
remains readable without synthesizing lifecycle fields; older readers may reject
new lifecycle-bearing records.

Recovery retains whole pairs, immutable prefixes, explicit segments/abandonments,
and validated interrupted-attempt preparation. Recorded retries make exclusions
auditable; they do not prove that interruptions were independent of observed
performance or eliminate optional-stopping bias. A recovered trial is a completed
campaign slot, not evidence of one uninterrupted or freshly independent session.

Historical v1–v4 evidence retains its original meaning: sequential acquisition
without a verified order-control receipt. It must not be relabeled counterbalanced.
Even a verified schedule does not establish temperature, clock, power, background
load, independence, or causal attribution. Recorded host compatibility and
counterbalancing reduce specific concerns; scientific interpretation remains the
consumer's responsibility. Marginal Criterion intervals are not uncertainty
intervals for between-trial effects.
