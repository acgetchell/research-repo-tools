# Performance data and evidence APIs

This reference describes current source; check
[release availability](../README.md#release-availability) before adoption.
Private names and the CLI implementation module are not public APIs.
The [task guide](RECORDING_PERFORMANCE.md#performance-evidence) contains consumer commands
and examples. All paths are `Path` objects; relative paths use the calling process's
directory in Python and the selected consumer root in the CLI.

## Exploratory command timings

The separate [command timing API](command-timing-api.md) acquires finite literal
command cases with retained wall-time observations. Its exploratory schema is
not accepted as Criterion or complete-run release/comparability evidence.

## Criterion timings

Import from `research_repo_tools.criterion`:

| Name | Contract |
| --- | --- |
| `COMPARISON_SCHEMA` | `research-repo-tools/criterion-comparison/v1` |
| `Comparison(benchmark, baseline, current)` | Validated paired estimates with `speedup` and `percent_reduction` properties |
| `ComparisonSet(baseline, current)` | Immutable samples with derived `comparisons`, `missing_baseline`, and `missing_current` tuples |
| `ConfidenceInterval(lower, upper, confidence_level=None)` | Finite positive ordered bounds; optional confidence lies strictly between zero and one |
| `Estimate(point, interval=None)` | Finite positive timing point with either no interval or one complete `ConfidenceInterval`; nullable `lower`, `upper`, and `confidence_level` properties support flat presentation columns |
| `Sample(estimates, statistic="median", unit="ns")` | Immutable sorted `(benchmark, Estimate)` pairs; duplicate or invalid names fail |
| `Statistic`, `Unit` | Literal aliases: `mean`/`median` and `ns`/`us`/`ms`/`s` |
| `collect_sample(criterion_dir, sample, *, statistic="median", unit="ns")` | Read relative benchmark paths whose immediate parent directory is the selected sample |
| `compare_samples(baseline, current)` | Pair common benchmarks and retain both incomplete inventories |
| `parse_comparison(payload)` | Parse and validate shared comparison JSON bytes |
| `parse_estimate(payload, *, statistic="median")` | Read a selected Criterion statistic from JSON bytes |
| `read_estimate(path, *, statistic="median")` | Parse one Criterion file with path-qualified errors |
| `render_comparison(comparison)` | Deterministic Markdown derived entirely from retained data |
| `serialize_comparison(comparison)` | Deterministic JSON bytes containing full samples and explicit statistic/unit |
| `serialize_comparison_csv(comparison)` | Full inventories, coverage, unit/statistic, points and optional marginal bounds/confidence as UTF-8/LF CSV |
| `serialize_sample(sample)`, `parse_sample(payload)` | Validated retained sample bytes using `SAMPLE_SCHEMA`, `research-repo-tools/criterion-sample/v1` |

In v0.2.7 Python callers construct a complete interval separately, for example
`Estimate(10, ConfidenceInterval(8, 12, 0.95))`, instead of passing nullable bounds
and confidence fields to `Estimate`. The shared sample/comparison JSON and CSV
representations retain their existing flat fields. Bootstrap intervals need not
contain the point estimate, and an interval may have an unknown confidence level.

Criterion's default wall-time measurement records nanoseconds, but custom
measurements choose their own numeric scale. Units cannot be inferred from
`estimates.json`; the caller must supply the harness's timing unit. Non-timing
measurements require a consumer adapter and are not accepted as durations.
See [Criterion's measurement contract](https://bheisler.github.io/criterion.rs/book/user_guide/custom_measurements.html).
Comparisons require identical units and statistics; no implicit conversion or
pooling occurs. The point ratio is baseline/current. Time reduction is
`100 * (baseline - current) / baseline`, positive for less current time.
Derived values that overflow or underflow out of the positive finite ratio range
fail before returning a comparison.

Intervals may be absent. A bootstrap interval need not contain the point estimate.
No ratio interval, significance test, workload eligibility, or scientific
acceptance is inferred. Consumers own those policies and their report prose.
An existing empty sample is valid in Python; a missing root or unreadable tree
fails. The CLI additionally rejects comparisons without a common benchmark.
Sample names are single directory components. Benchmark IDs use relative POSIX
paths; symlinks and Windows directory junctions are rejected. Names must be
nonempty with no surrounding whitespace or ASCII control characters. The collector includes every matching
benchmark; consumers select eligible cases before comparison when necessary.

Criterion parser reads permit extra Criterion fields but reject duplicate JSON
keys, malformed UTF-8, and non-finite JSON numbers. Shared comparison v1 requires
exact document and row field sets, rejects duplicate rows and unsupported schema
versions, and preserves confidence levels. It stores measurements, not redundant
derived coverage or ratios. Reading accepts arbitrary row order; writing sorts.

## Evidence and provenance

Import from `research_repo_tools.evidence`:

| Name | Contract |
| --- | --- |
| `Compatibility` | Requested `fields`, `differences`, and a `compatible` property |
| `Difference` | A requested `field` with `baseline` and `current` values; `None` means unknown |
| `Evidence(payload, payload_schema, sources, correctness_sha256=None)` | Immutable bytes, schema ID, named provenance pairs, and an optional digest of the release checks that gated acquisition |
| `Provenance(revision, source_sha256=None, harness_sha256=None, context=())` | Full lowercase Git commit ID, optional source/harness SHA-256 digests, sorted unique string context pairs |
| `compare_provenance(baseline, current, *, fields)` | Compare a nonempty explicit field selection and report missing or unequal values |
| `deterministic_json(value)` | UTF-8, sorted keys, two-space indentation, LF and final newline; finite JSON only |
| `fingerprint_files(root, paths)` | Exact-byte fingerprint of a nonempty explicit relative regular-file inventory, including filenames |
| `load_evidence(payload_path, manifest_path)` | Load exact bytes and verify envelope/hash |
| `parse_evidence(payload, manifest)` | Validate envelope structure and the original payload's SHA-256 |
| `publish_evidence(evidence, payload_path, manifest_path, *, reports=None, immutable=())` | Transactionally publish verified evidence and pre-rendered reports |
| `serialize_evidence(evidence)` | Return `(payload_bytes, manifest_bytes)`, preserving both loaded inputs exactly |
| `sha256(payload)` | Hash bytes without transformations |
| `verify_sha256(payload, expected)` | Raise on malformed digest or an exact-byte mismatch |

The `research-repo-tools/evidence/v1` envelope contains `schema`, `payload_schema`, `payload_sha256`, and `sources`.
Acquisitions with release correctness gates use `research-repo-tools/evidence/v2`, which adds the required `correctness_sha256` digest.
Each named source
contains `revision`, `source_sha256`, `harness_sha256`, and `context`.
Unknown/missing fields and duplicate keys fail. At least one named source is
required. Digests are lowercase 64-digit hexadecimal values. A revision is a
full 40- or 64-digit lowercase Git commit ID. Payloads remain opaque: consumers
must call the schema's parser before using measurements. A hash establishes
integrity relative to the supplied sidecar, not authenticity or provenance truth.

Compatibility fields are `revision`, `source_sha256`, `harness_sha256`, and
`context.KEY`. Unknown values differ even when both sides lack the value. Callers
select required machine/tool/harness context for compatibility and compare recorded
versus freshly captured source identity to detect stale evidence. Different
revisions alone do not make benchmark comparisons ineligible. The API never
silently overrides an incompatibility or invents missing historical metadata.

`fingerprint_files` uses SHA-256 seeded with `research-repo-tools/files/v1` plus
a NUL byte, then sorted UTF-8 relative POSIX names and file bytes, each framed
with its eight-byte big-endian length. It rejects traversal, duplicate paths,
symlinks, and Windows directory junctions, and preserves LF/CRLF/binary distinctions.
It excludes permissions, Git attributes, and files not in the supplied inventory. It is not a Git tree
hash. Consumers own inventory discovery, additions/deletions, executable-mode
evidence where relevant, and exclusion of concurrent changes. Capture source and
harness separately, including applied uncommitted source and any substituted
harness. Use the [byte process API](process-api.md#python-process-api) for Git filters
and binary patches. Existing digest schemes remain distinct and unchanged.

New envelopes use `deterministic_json`; it is a package convention, not RFC 8785.
Loaded payload and sidecar bytes survive promotion unchanged, including whitespace,
newlines, and key order. Verification always precedes decoding or reserialization.
Both arguments to `parse_evidence` must be immutable `bytes`; mutable buffers raise
`TypeError` before any manifest is retained.
Use distinct new filenames when migrating to a different payload schema.

Publication validates the envelope and every target before replacement. The payload,
sidecar, and all report paths must be distinct and non-overlapping, including aliases.
Case and Unicode normalization collisions are rejected on every platform, including
for missing files or parents. Rendering uses the same rules to protect retained inputs.
Every immutable path must be a publication target. Publication reuses identical
files in place and rejects conflicting archive content before writing. If another
writer creates a missing immutable target during staging, publication preserves
that file and rolls back its own creations. Consumers pre-validate payload semantics, compatibility,
and all report/index bytes, then publish the whole group in one call.
The operation shares [file-publication rollback](files-api.md#python-file-publication-api),
including `RecoveryError` backups when restoration fails. It requires exclusive
writer control and is not crash-atomic across files. No Git state is changed.

## Published archives

For marked document sections, selected tables, and generated figures, use the
[publication API](publication-api.md). It adds reference and tagged-blob checks,
preview/check modes, and byte-preserving document replacement on top of these
retained-evidence and file-transaction primitives.

Import from `research_repo_tools.archives`:

| Name | Contract |
| --- | --- |
| `ArchiveLimits(archive_bytes=268435456, members=100000, content_bytes=1073741824)` | Positive compressed-input, member-count, and expanded-file-byte limits |
| `download_asset(url, destination, *, expected_sha256, limits=ArchiveLimits(), timeout=60)` | Bounded HTTPS retrieval; verify the required digest before replacing a file |
| `extract_archive(archive_path, destination, *, limits=ArchiveLimits(), expected_sha256=None)` | Preflight and privately stage tar/ZIP contents, then publish into an absent directory |

Retrieval permits HTTPS redirects only, rejects embedded credentials, and uses a
positive finite per-socket timeout rather than a total transfer deadline. It
reads at most the archive byte limit plus one before rejecting oversize input.
For `download_asset`, callers supply the URL and an independent trusted digest.
The [workflow APIs](workflow-api.md#release-assets) additionally provide release
discovery and authenticated GitHub asset retrieval, including historical assets
without an independent digest. `download_release_asset` checks the asset size,
uses the common verifier for any available or caller-supplied digests, and saves the
asset without extracting it. Callers must invoke `extract_archive` separately to
unpack the downloaded file with the extraction protections below.

Extraction rejects absolute/traversing paths, links, special files, sparse tar
members, encrypted ZIP files, duplicate members, file/directory overlaps, and
names that collide or are unsafe on supported platforms. This includes Windows
drive/UNC/alternate-stream paths, reserved device names, case aliases, and Unicode
normalization aliases. Common leading `./` components and root directory entries
are accepted. In v0.3.0, member paths have at most 128 components after removing
leading `./` prefixes. Extraction writes ordinary files and directories and
omits archive ownership, permissions, and timestamps. The parent directory must
exist and the destination must be absent. Failures leave the destination absent
and attempt to remove staging files. Cleanup failures log the retained staging
path without masking the original error. Callers must exclude concurrent
destination and parent directory writers.

Extraction uses a private sibling directory rather than merging into an existing
tree. Python's extraction filters alone do not address every resource or overwrite
risk; see the [standard library guidance](https://docs.python.org/3/library/tarfile.html#extraction-filters).
Limits bound input bytes, declared expanded file bytes, and accepted members;
they do not provide CPU deadlines or an operating-system memory sandbox.

XZ and Zstandard decoder failures after a valid first header raise `ValueError`.
Compression support follows the available standard-library
decoders; Python builds without a decoder still support unrelated operations.

Invalid data normally raises `ValueError`; wrong Python argument types may raise
`TypeError`. Filesystem/transport errors propagate as `OSError`, and publication
may raise an exception group with recovery information. CLI errors use the
package's usual stderr/exit-status contract. No heavy optional dependencies,
or network operations on import are introduced. Explicit configured measurement,
worktree and release-asset operations are documented separately in the
[workflow API](workflow-api.md).

## Complete acquisition and read-only sources

The schema-4 complete acquisition API is
`common_measurement.CompleteMeasurementPlan(..., harness_mode="independent",
backend="export")`, loaded declaratively through `measurement.load_measurement`
with schema 4. `measurement.measure_pair` returns complete-run v3 evidence after
cleanup. `source_exports.capture_source` and `export_source` expose the verified
read-only source boundary independently. References resolve locally; exports
contain no Git metadata and never fall back to worktrees.

Schema-5 suites and schema-6 scheduled trials compose that acquisition boundary
and produce complete-run v4 and v5 respectively; see the
[complete-run APIs](complete-run-api.md).
The first-release path uses an unscheduled schema-5 plan and emits
complete-run v6 evidence for the current phase only.
A declared benchmark series with no eligible predecessor emits current-only
complete-run v7 evidence, including the series selection and workload identity.
With a predecessor, `history-policy = "current-only"` uses the same v7 layout
and records the verified predecessor and explicit policy in the metadata. See the
[series policies](REUSING_BENCHMARKS.md#choosing-a-history-policy-for-a-successor).

`complete_runs.ratio_incompatibilities` returns retained diagnostic reasons
without probing today's host. `validate_run_evidence` establishes acquisition
validity; `common_measurement.validate_run_policy` checks independently supplied
policy. For releases the default is strict comparison eligibility. The compatible policy checks each ratio independently. Complete raw
files, both inventories and absolute results remain inspectable when ratios are
ineligible. See the [schema-4 contract](DECLARING_PERFORMANCE.md#complete-acquisition-contract-schema-4)
for modes, counts, supplemental/saved files, source guarantees and limitations.
