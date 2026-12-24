# Prepared performance release API

The `research_repo_tools.performance_release` module owns the independent
prepare → acquire/retain → README handoff. Consumer commands are in the
[task guide](RECORDING_PERFORMANCE.md#prepared-performance-releases). Scientific workloads,
acceptance, interpretation and deployment remain consumer decisions.

| Public interface | Contract |
| --- | --- |
| `PerformanceRelease` | Immutable repository, measurement/report/publication paths, ignored preparation path, raw output paths, release selection, order and optional correctness declaration |
| `Preparation` | Immutable independent release labels and full commits, source mode, package version, selection policy and measurement declaration SHA-256 |
| `load_performance_release(root, configuration)` | Strict schema-1 declaration with root-relative portable paths; rejects unknown fields and path aliases |
| `load_preparation(root, settings)` | Require a complete supported record and recheck local package/declaration/reference identity; never reads evidence to supply assertions |
| `load_readme_plan(root, settings, *, identities=None, crate_archives=None)` | Plan README publication from saved preparation or explicit phase assertions, with optional [verified peer archives](PUBLISHING_REPORTS.md#publishing-peer-identities) |
| `measure_release(root, settings, *, allow_git_mutations=False, before_promotion=None, owner=None, ...)` | Verify configured ordinary and slow suites, acquire the prepared pair, retain raw evidence, optionally capture trusted handoffs, then promote the report; README is independent |
| `parse_preparation(payload)`, `serialize_preparation(record)` | Strict deterministic UTF-8 JSON with v1 for ordinary pairs and v2 for a declared series and its published history |
| `prepare_performance(root, settings, *, fetch_tags=False, allow_git_mutations=False, release_intent=False, dependencies=())` | Independently select/resolve and atomically save all assertions; no acquisition or README publication |
| `select_measurement_pair(root, configuration, *, repository=None, selection="infer-release", order="published")` | Return the selected release pair or current-only series selection and a working-tree flag, enforcing the applicable measurement release floors |

`prepare_performance` and `measure_release` accept `release_intent=True` to
verify [published upstream dependencies](dependency-provenance-api.md) before
acquisition effects. Pass `dependencies=settings.release.published_dependencies`
to carry selections from standalone controller configuration; these are combined
with the checkout's manifest policy. The default permits development rehearsals.

The `owner` option requires a new directory outside the checkout, a schema-2
report and local acquisition-owner context in every suite. Use a scheduled suite
plan for pairs or an unscheduled plan for current-only series measurements. Series
acquisition requires this handoff. It also checks published upstream
dependencies before acquisition. It cannot be combined with `before_promotion`.
The handoff freezes the original evidence, policy and publisher receipt before
promotion. Recover capture/promotion failures from retained evidence with
`performance capture --promote`; see the [candidate procedure](REUSING_BENCHMARKS.md).

The schema-1 workflow declaration is illustrated by the packaged
`performance-release.toml`. Required fields are `schema`, `repository`,
`measurement`, `report`, `publication`, `preparation`, `payload`, and `manifest`.
Set `correctness` to a root-relative release-test declaration to require successful
ordinary and slow suites before acquisition. Prospective releases test the prepared
working tree. Tagged pairs require a clean checkout at the selected current commit.
Declarations that omit `correctness` keep their existing acquisition workflow.
Optional `mode` selects `infer-release` (default), `explicit`, or
`current-vs-latest`; explicit mode requires both `current` and `baseline`.
`order` is `published` by default or explicitly `version`; it selects release
chronology only. Measurement schema 6 adds the predeclared acquisition schedule
used unchanged by both prepare and release. See
[scheduled acquisition and candidate reuse](REUSING_BENCHMARKS.md).
Declared series select by numeric version from authenticated published history
in the specified repository. The preparation records the declaration and each
published tag's commit and workload contract. The history policy distinguishes
an inaugural baseline, a successor without comparison and a historical run.
Compatible comparisons retain the predecessor inventory and suite contracts.

Preparation uses the same package/publication chronology as direct measurement.
Prospective packages resolve HEAD; published and explicit pairs resolve their
actual local tags. Existing tags are never silently replaced. Optional fetching
requires both `--fetch-tags` and `--allow-git-mutations`, fetches tags from the
declared GitHub repository, and may update refs even when later preparation
fails. The default uses already reviewed local refs. A missing tag needs an
explicit authorized fetch or other maintainer repair; no fallback occurs.

Preparation storage must be untracked and ignored by Git. Its write is staged
and identity rechecked before replacement. Failed preparation preserves any prior
record and raw measurements. Records are assertions, not authentication tokens;
keep them under the same trusted writer control as release declarations.
Measurement binds the selected refs and declaration, including source/controller
freshness checks inherited from direct acquisition. The underlying common
`performance_acquisition.measure_and_retain` API exposes the same guarded raw
publication for callers that already have an independently selected pair.

README retries need no shell variables or provider queries. Prepared publication
rechecks HEAD/tags, package version, declaration bytes and the saved record at
planning and publication, in addition to the publisher's source/harness,
references, archived-evidence and rendering checks. A newly present prospective
tag must identify captured HEAD. Missing or stale preparation fails before
publication; recapture reviewed assertions without rerunning measurements when
the retained evidence still satisfies the new assertions. Both `performance readme`
and `performance publish` accept explicit release and revision pairs. A current-only
series run takes the current pair. A paired README retry requires both the
current and baseline pairs. Formatting/README configuration repairs do not
invalidate independent preparation.

Report-promotion failure leaves successful raw acquisition available at the
declared payload/manifest paths. Retry report promotion with `performance promote RELEASE --from-release`.
For a release-intent acquisition, `performance capture RELEASE --release-intent --promote` completes the original owner handoff first.
Gated acquisitions record the digest of the passed correctness checks in the v2 evidence envelope. Promotion requires the
acquisition HEAD, declaration, input bytes, executable modes, host platform, selected environment and tool versions to match.
Even a commit containing only generated reports changes HEAD. To retry with the retained samples, restore the acquisition
commit and its recorded inputs. To publish measurements for a new HEAD, run the correctness checks and acquire fresh
samples with new checkpoint and raw output paths. Earlier v1 envelopes remain usable for ungated acquisitions.
Calling `performance release` deliberately starts acquisition again;
README publication never does. Select new raw paths to keep multiple acquisitions.

## First-use report inventory

`research_repo_tools.report_inventory.check_report(root, configuration)` returns
the literal `"uninitialized"` or `"current"`, or a `StaleReport(changed_paths)`
listing the affected outputs. `performance promote CONFIG --check` uses this API when
no new payload/manifest pair is supplied. Explicit inputs never fall back.

Both report schemas accept an optional `[initialization]` table containing
`allow-empty`, `directories`, and `guards`. The archive is always inventoried;
`directories` adds disjoint output trees and `guards` adds exact companion paths
outside those trees. No suffix is exempt: any archive/output entry, even an empty
partial run directory, defeats first use when the current report is missing.
Empty declared root directories may exist. Companion plans, raw payloads,
manifests, CSVs, figures, index/pointer files and archived reports all count.
Links/junctions, unsafe portable paths and case/Unicode aliases fail. Configuration
and source prose/measurement declarations must remain valid.

Without explicit `allow-empty = true`, missing reports still fail. Initialized
inventories use the existing strict report planner, evidence/provenance checks,
immutable history and render comparison. Checks create nothing, never acquire
measurements, and never alter history or README. The CLI prints the empty status
explicitly and returns nonzero for stale reports or rejected inventories.
