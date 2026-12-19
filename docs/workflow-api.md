# Configured workflow contracts

This reference describes current source; check
[release availability](../README.md#release-availability) before adoption.
Consumer commands and configuration examples are in the
[task guide](RECORDING_PERFORMANCE.md#configured-benchmark-workflows).
The [shared ownership map](migration.md#performance-and-release-helper-adoption)
defines the helper boundary and downstream integration requirements.
Schema-2 through schema-6 measurement, complete-run retention and reusable host/
profiling capture are described in the [complete-run contract](complete-run-api.md).

## Measurement and pair selection

`release_pairs.ReleasePair(current, baseline)` normalizes stable tags and exposes
`stem`. `resolve_pair(selection, *, package_tag=None, releases=(), order="published")`
accepts an `ExplicitPair(current, baseline)` or one of the three discovery modes.
Supply `package_tag` for `infer-release` and `current-vs-latest`.
`parse_pair_selection(mode, current=..., baseline=...)` converts CLI or TOML
fields into the same selection and rejects conflicting fields before discovery.

| Mode | Selection |
| --- | --- |
| `current-vs-latest` | Current package working files versus the latest selected published release; identical labels are permitted only here |
| `ExplicitPair(current, baseline)` | Both supplied, distinct stable tags; no discovery |
| `infer-release` | Published package versus its predecessor in the selected order, or a newer prospective package versus the latest release |
| `published-latest` | Two latest stable published releases in the selected order |

`order="published"` sorts timezone-aware publication timestamps, then version for
ties. `order="version"` sorts numeric versions. Drafts and prereleases are removed
by discovery; missing predecessors, duplicate tags, or invalid identities fail.
`releases.published_releases(root, *, repository=None)` supports an explicit
GitHub `owner/name`. The inherited discovery bound is 1,000 releases.

`measurement.load_measurement(root, configuration)` reads standalone measurement
TOML. Schema 1 returns a frozen `MeasurementConfig`; schemas 2–4 return a
`CompleteMeasurementPlan`, and schemas 5–6 return a `SuiteMeasurementPlan`.
The fields below describe schema 1; the other schemas use the
[complete-run contract](complete-run-api.md).
Required schema-1 fields are `command`, `sources`, and `harness`.
Commands are argument arrays without a shell. Source/harness
entries are root-relative globs; each must match regular files. Traversal,
symlinks, Windows directory junctions, portable aliases, and unmatched patterns
fail. Inventories are sorted and deduplicated. Optional fields follow the packaged benchmark template:

- `criterion-dir`, `sample`, `statistic`, `unit`, and positive integer `timeout`
  default to `target/criterion`, `new`, `median`, `ns`, and 7,200 seconds.
- `probes` maps names to version command arrays. Commands must succeed within
  30 seconds with nonempty stdout. Multiline results are stored as JSON strings.
- `dependencies` maps Cargo package names to lockfiles; each must contain exactly
  one matching version. Ambiguous versions fail rather than being guessed.
- `context` supplies string metadata without replacing captured keys.
- `compatible` selects provenance fields using `compare_provenance` syntax.
  Required unknown values fail. The consumer chooses scientific compatibility.
- `minimum-release` optionally declares a stable tag, normalized to `vX.Y.Z`,
  below which acquisition is rejected before measurement begins.

`capture_provenance(root, configuration, tag, *, mode, env=None, source=None)`
records the supplied source's revision or the checkout's HEAD when `source` is
omitted. It also records source and harness fingerprints and inventories, the
host OS and architecture, available CPU and memory observations, the command,
tool probes, dependency versions, mode and release. Missing CPU identity stays
unknown. `measure_checkout` additionally executes the trusted command with
live inherited streams, collects the configured Criterion sample, and rejects
changes to captured inputs or metadata. The sample must be absent before the
run; use a fresh checkout to avoid mixing stale benchmark rows.

`measure_pair(root, configuration, pair, *, working_tree=False, allow_git_mutations=False,
backend=None, verify=None, checkpoint=None, resume=False, progress=None)` measures two
isolated sources and returns `Evidence`. Schema 1 defaults to `worktree` and also
accepts `backend="export"`. Complete and suite plans use their configured backend.
Only the worktree backend requires `allow_git_mutations=True` to create and remove
detached checkouts. The export backend materializes files in temporary directories.
See [export semantics](DECLARING_PERFORMANCE.md#export-semantics-and-limits).
Both backends resolve tags locally. With `working_tree=True`, the current phase uses
the tracked and nonignored files at the working revision, including local changes.
The operation rechecks the captured inputs before returning evidence. Benchmark
commands execute with the caller's privileges and must be trusted.

`worktrees.TreeSnapshot(revision, patch, untracked)` stores a full commit ID,
patch bytes, and `(relative_name, bytes, ordinary_permission_bits)` entries.
`capture_snapshot(root)` is read-only and captures twice to detect edits.
It rejects links/submodules; ignored files are intentionally absent.
`apply_snapshot(checkout, snapshot)` is for a new checkout at that revision only.
It transports binary stdin unchanged and rejects file collisions before applying.
`temporary_worktree(root, destination, revision, *, allow_git_mutations=False)`
creates/removes one detached checkout. Its destination must be absent, with no
symlink or Windows directory junction components. Cleanup errors retain a recovery path;
combined operation/cleanup failures preserve both exceptions. Failures during
application may partially modify only the disposable checkout. There is no
concurrent-writer lock or promise of cleanup after process termination.

## Release assets

`release_assets.lookup_release(root, repository, tag)` uses authenticated `gh`
and returns `GitHubRelease` with identity, draft/immutable/prerelease state and
asset names, IDs, sizes, states, title, and optional provider digests. Draft-aware
[`gh release view`](https://cli.github.com/manual/gh_release_view) supplies the
database ID; the REST lookup revalidates its repository URL, identity and state,
then reads the full paginated asset inventory. Malformed responses fail.
`require_draft(release)` requires a mutable stable draft.

`download_release_asset(root, repository, tag, name, destination, *, limits,
expected_sha256=None, allow_draft=False)` selects the exact asset ID and checks
declared size, configured bounds, and supplied/provider hashes. Downloads have
a deadline and bounded stdout; partial failed output is rejected. Historical
assets need no fabricated trusted digest. Authentication and GitHub HTTPS provide
the repository access boundary; hashes establish integrity, not authorship.

`package_baseline(sample, provenance, destination)` writes a deterministic tar.gz
with shared `sample.json` and `provenance.json` entries. `read_baseline(archive,
*, limits, legacy_configuration=None, expected_tag=None)` performs bounded safe
extraction and verifies the shared schema and envelope. Explicit legacy layout
configuration is used only when neither shared entry exists. Broken shared
archives cannot fall back to a more permissive legacy reader.

The captured release-target APIs were introduced in v0.1.9. Pin an exact
verified published package before adopting the
[trusted handoff](VERIFYING_RELEASE_EVIDENCE.md#trusted-release-target-handoff).

`ReleaseTarget(repository, tag, release_id, commit, expected_title=None)` is a
frozen validated identity. Repository is a GitHub `owner/name`, ID is a positive
integer (booleans reject), tag is canonical stable `vX.Y.Z`, and commit is a full
40-character lowercase GitHub SHA. An optional title is an exact, nonempty
single-line assertion; title-equals-tag is expressed with `expected_title=tag`.
No repository name selects policy. `GitHubRelease` exposes optional `title`
and `body` text. Each immutable `ReleaseAsset` in `asset_records` binds its
name, provider ID, size, digest and upload state. The `assets` and
`asset_states` tuple views derive from those records. Only an observed
`uploaded` state counts toward `uploaded_assets`.

`preflight_release_target(root, repository, tag, commit, *, expected_title=None,
checkout=None, dependencies=())`
is read-only. It requires exactly one matching release across authenticated
paginated release listings, a mutable stable draft, and the expected tag commit.
Fully qualified `git/ref/tags/...` lookup excludes same-named branches; annotated
tags are peeled through at most five objects, rejecting cycles and malformed
identities. `target_commitish` is not accepted as evidence of the tag commit.
No checkout, consumer configuration, benchmark code, or Git mutation is required.

`serialize_release_target(target)` returns sorted, indented UTF-8 JSON with LF
and a final newline. `parse_release_target(payload)` accepts bytes, requires
exactly the following fields and schema, and rejects duplicate JSON keys,
unknown/missing fields, non-finite values, malformed identities and excessive
nesting. All six fields are required, including nullable `expected_title`:

```json
{
  "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "expected_title": "v1.2.3",
  "release_id": 9,
  "repository": "example/project",
  "schema": "research-repo-tools/release-target/v1",
  "tag": "v1.2.3"
}
```

Parsing proves structural validity, not authenticity, freshness or approval.
Consumers own a trusted job-output/artifact handoff and must prevent benchmark
code from replacing the captured target. See the [trusted-job example](VERIFYING_RELEASE_EVIDENCE.md#trusted-release-target-handoff).
`revalidate_release_target(root, target, *, checkout=None, dependencies=(), allow_published=False)` reads the captured ID directly and
returns `GitHubRelease` after checking identity, title assertion, mutable stable
draft state and resolved tag SHA. A missing/deleted ID fails; it never substitutes
a replacement draft selected by tag. Read-only attachment verification can set
`allow_published=True` to accept the same ID and tag SHA after immutable stable
publication. Asset uploads require a mutable draft.

`publish_release_asset(root, repository, tag, asset, *, target=None, checkout=None,
publish=False, limits=ArchiveLimits(), dependencies=())` snapshots nonempty regular-file bytes to
private staging. Repository/tag must agree with the target. Without `target`,
existing callers capture and verify a fresh target inside this invocation; bare
stable tags still normalize to `vX.Y.Z`. That mode cannot protect an earlier build.
Long-running jobs must supply their preflight target. The old call signature and
`None` return remain compatible, with stronger validation for all uploads.

The optional `checkout` path adds an independently observed clean-source
assertion at the target commit, before and after remote revalidation. It can be
separate from `root`, the trusted runtime's transport working directory.
For preflight, revalidation and publication, dependency-policy checks inspect
`checkout` when supplied, otherwise `root`. Omitting `checkout` does not discover
the release source: an empty transport directory may pass as dependency-free.
Supply the source checkout or independently validate its configured dependency
policy before using a transport-only root. `dependencies=()` still enforces the
policy configured in the directory being inspected; it does not disable that check.
`require_release_checkout(checkout, commit)` exposes that read-only observation.
When supplied to publication, checkout drift blocks upload or subsequent
publication; already attached bytes are left available for inspection. Keep the
checkout stable and the installed runtime outside consumer source. Compose this
with [release evidence revalidation](release-evidence-api.md) before credentials
are acquired; neither a saved target nor a saved evidence record grants approval.
Git configuration, including filters and filesystem-monitor settings, must also
come from the trusted workflow and remain stable during publication.

Immediately before upload, after upload, and after byte verification it rechecks
the captured identity, tag commit, optional title and lifecycle. Upload addresses
`https://uploads.github.com/repos/OWNER/REPO/releases/ID/assets` with raw bytes,
never a tag-selected release. Complete paginated asset inventories reject duplicate
names/IDs and malformed metadata. Only a completed `uploaded` asset with matching
size and required `sha256:` provider digest may be reused. Missing digest metadata,
incomplete uploads and conflicts fail without overwrite or deletion. The exact
asset ID is downloaded with bounded byte output and a deadline, then compared
byte for byte. A final check requires the same ID, size, digest and completed state.
Unrelated assets remain unchanged. Historical read-only downloads still permit
missing digests; this deliberately supersedes optional digests for attachment.
See the [GitHub asset API](https://docs.github.com/en/rest/releases/assets#upload-a-release-asset)
and [gh raw-body transport](https://cli.github.com/manual/gh_api).

Only `publish=True` requests the lifecycle mutation, addressing the captured ID.
The response must confirm the same repository URL, ID, tag, title assertion,
published stable lifecycle and verified asset. Becoming immutable on publication
is permitted. A missing, malformed, invalid or unavailable publication response
raises `ReleasePublicationUnknownError(RuntimeError)`: the mutation may have
succeeded, and neither success nor rollback is claimed. There is no automatic
publication retry or cleanup. Inspect the exact release ID, tag and asset before
choosing a recovery action. An ordinary retry against an already published
release rejects before another mutation. A failed upload propagates its transport
error; a subsequent invocation may reuse a completed identical asset.

Malformed values, identity/lifecycle drift and failed prerequisites raise
`ValueError`. Passing an object other than `ReleaseTarget` to serialization,
revalidation or the publisher's `target` argument raises `TypeError`.
Filesystem and pre-publication subprocess failures retain their
normal exceptions. The CLI reports errors on stderr without a traceback and
returns 1. Prerequisite failure leaves the draft unpublished by this operation;
verified attachments may remain for inspection/retry. The reviewed-release path
shares stable-tag/SHA parsing, tag resolution, captured-target revalidation and
publication-response validation, while retaining checkout, ancestry, check and
configured-asset gates.

These are client-side checks across separate API requests. GitHub does not provide
an atomic conditional check-and-publish transaction here: a concurrent actor can
change a tag, draft or asset between the last check and mutation. A failed response
cannot undo publication. Consumers retain concurrency and permission policy and
must not interpret these checks as a server-side lock.

Keep benchmark jobs read-only and credential-free. A separate writer job should
install the exact registry package, download the inert artifact, and invoke this
entry point without checking out or executing benchmark repository code. Cache
keys and action pins stay in consumer workflows. Cache managed tools by OS,
architecture, exact tool declarations, Rust toolchain and Python lock identity;
restoration still requires verification through `toolchain check` or `export`.

## Retained evidence, conversion, and promotion

`criterion.serialize_sample` / `parse_sample` use
`research-repo-tools/criterion-sample/v1`. `serialize_comparison_csv` includes
both full inventories with `common`, `added`, or `missing` coverage, unit,
statistic, points, marginal bounds and confidence levels. Empty values mean
unknown; no ratio interval or significance claim is inferred.

`legacy_evidence.convert_csv(payload, manifest, configuration)` verifies the
original payload hash before decoding. Schema-1 conversion TOML declares an
exact header, column mapping, statistic/unit, metadata selectors, supported
schemas, constants, optional coverage labels, literal assertions, and equal
identity selector pairs. `sources.baseline/current` each declare selectors for
`revision`, `release`, and opaque `record`. Selectors use dotted JSON keys or `$`
for the root. Missing or conflicting identities, unsupported schemas, malformed
numbers, duplicate rows and inconsistent coverage fail. Origin hashes and opaque
historical metadata are recorded under `legacy.*`; old fingerprint framing is
never promoted to the shared source/harness digest fields.

`read_legacy_baseline(archive, configuration, expected_tag, *, limits)` uses
declared metadata path, schemas, source selectors, Criterion directory, and
sample template with exactly one `{tag}`. It preserves unknown provenance and
records original archive/configuration hashes. These are migration readers;
there is no legacy writer. Retire configurations after verified companions and
shared release assets eliminate ordinary legacy reads.

`performance_reports.load_report_plan(root, configuration, *, payload=None,
manifest=None)` returns a `PublicationPlan`. Schema-1 report TOML requires
`current`, `archive`, and `title`, with optional `prose-file`. Both new evidence
paths mean promotion; omitting both selects retained evidence from the current
report's versioned first-line identity. Same-label local comparisons cannot be
promoted. Shared evidence and CSV use `<current>-vs-<baseline>` stems. Promotion
archives the previous Markdown, rebases its generated evidence links, refreshes
the index, and replaces all outputs in one rollback-capable plan. Once archived,
a pair's evidence is immutable; active evidence may change before archival.
The current report may share the archive directory; it is excluded from the
historical inventory and archive index.
Old reports keep their paths; start shared reports at new paths during migration.

Both report schemas also accept a declarative `initialization` inventory policy.
The separate [first-use checker](performance-release-api.md#first-use-report-inventory)
can report a truly empty inventory as uninitialized; the report planner itself
still requires valid retained evidence. `performance promote CONFIG --check`
uses this checker when no new payload/manifest is supplied.

`evidence_pair`, `parse_report_pair`, `retained_paths`, and `render_report` expose
the same identity/path/rendering rules without filesystem changes. Report prose,
table selection, and interpretations remain consumer content.

Publication TOML additionally accepts `prose-file`, `current-sources`,
`current-harness`, and `tag-policy="existing"|"prepare"`. Default tagged links
require an existing tag. Explicit `prepare` requires `repository`, newer
working-tree evidence, and both current inventories with shared fingerprints.
Those inputs must still match the measurement. Saved plans re-expand both glob
inventories before publication, rejecting matching additions, removals, or renames
as well as changes to existing bytes. A missing future tag is allowed;
if it exists when planning or publishing, exact retained/reference/generated
blob checks apply. This does not bypass an existing tag mismatch. `verify-tag`
on a provenance pin additionally checks its recorded revision.

## File selection, validation, and CI export

`selection.select_files(root, *, include=(), exclude=())` returns sorted regular
tracked/nonignored untracked paths, omitting deleted files. Includes are Git
pathspecs; excludes are POSIX glob patterns. Both accept iterators, which are
consumed once before file selection. Git discovery is read-only and
NUL-delimited. Links, traversal and portable aliases fail. `argument_batches`
validates complete filename input before making bounded argument tuples; paths
receive `./` to prevent option interpretation. Pass an iterable of filenames;
a scalar string or bytes value is rejected instead of splitting it into characters.
Bounds account for quoted Windows
UTF-16 command size and POSIX byte size. `run_selected` inherits live streams
and returns the selected file count after all batches succeed. An empty selection
returns zero without launching a command. A failed batch raises the process
error and prevents later batches from running.
Its optional `env` replacement mapping applies to both Git file selection and
command execution, including executable discovery. Omission inherits the parent
environment; the supplied mapping and parent environment remain unchanged.

`validation.require_executables(root, names)` resolves prerequisites without
launching them. `run_checks(root, configuration, names=())` validates all schema-1
TOML checks before executing the selected names in configuration order. Each
check has `name`, argument-array `command`, optional literal stdout `expect`
markers and positive integer `timeout` (default 300). Optional `prerequisites`
are resolved first. A failed command or missing marker fails the workflow.
`check_cargo_metadata(root, *, package=None)` validates one Cargo package's
description, keywords and category counts; native Cargo packaging remains the
complete publication preflight.

`validation cargo-examples CONFIG` and `cargo_examples.discover_examples` /
`run_examples` add metadata discovery, feature-specific builds and bounded live
execution. This separate plan keeps consumer selection, budgets and stdout
assertions declarative; see the [Cargo example contract](cargo-examples-api.md)
and [static-plan migration](cargo-examples-api.md#migrating-static-cargo-example-validation).

`ci.export_environment(destination, names, *, environment=None)` validates every
requested name and nonempty value before appending UTF-8/LF `NAME=value` lines.
In v0.3.0, it inspects the last byte of an existing command file and adds an LF
separator after any unterminated line. The existing file must be readable and writable.
NUL/CR/LF, duplicate or invalid names, reserved GitHub/runner variables and
`NODE_OPTIONS` are rejected. Spaces and Windows paths are preserved. The leaf
must not be a symlink. An OS write failure can partially append; validation
failure writes nothing. `ci export` defaults to `GITHUB_ENV`; `toolchain export`
first verifies all managed tools, then exports their paths and Rust settings.

All workflows use the common path, process, deadline and rollback contracts.
Configuration errors raise `ValueError`; process/I/O exceptions retain their
normal types. Exclusive writer control is required. Native platform evidence
and installed-wheel/sdist checks are separate from deterministic boundary models.
