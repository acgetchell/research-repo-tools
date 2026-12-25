# Evidence-backed document publication

This reference describes current source; check
[release availability](../README.md#release-availability) before adoption.
Consumer commands and complete configuration examples live in the
[task guide](PUBLISHING_REPORTS.md#document-publication). Historical-schema adoption is covered
in [publication migration](performance-migration.md#document-publisher-migration).

## Python API

Import from `research_repo_tools.publication`:

| Name | Contract |
| --- | --- |
| `GitCheck(tag, paths=(), revision=None, allow_missing=False)` | Local tag, ordered root-relative blob paths, optional full lowercase source commit ID; explicit future-tag allowance is rechecked before publication |
| `GlobCheck(patterns, paths, *, case_sensitive=True)` | Root-relative glob patterns and their complete expected regular-file inventory. Set the case rule explicitly when replaying a measured inventory. Every path must have validated bytes in planner inputs. |
| `MarkerPair(begin, end)` | Nonempty single-line UTF-8 delimiters, distinct and not containing one another |
| `PublicationPlan` | Planner result with `root`, immutable `outputs` and `originals` path/byte tuples, `git_checks`, `glob_checks`, `run_checks`, and absolute `changed_paths` |
| `RunSelectionCheck(archive, identity)` | Validated complete history and its selected content-derived run ID, rechecked before publication; outputs cannot enter that archive |
| `TableLayout(rows, baseline_label, current_label, unit)` | Nonempty ordered `(benchmark, display_label)` pairs with unique benchmark IDs and an explicit recorded timing unit |
| `plan_outputs(root, outputs, *, inputs, immutable=())` | Snapshot root-relative byte outputs and inputs. The iterable of immutable output names is consumed once, and existing protected files must match the proposed bytes. |
| `plan_publication(root, document, markers, content, *, inputs, figures=None, references=(), git_checks=(), glob_checks=(), run_checks=(), formatter=None)` | Validate exact retained inputs, document markers, optionally formatted candidates, reference captures, Git identities, glob inventories and retained run selections without writing |
| `preview_publication(plan)` | Show text diffs, including new empty files, and SHA-256 summaries for other bytes. Reads only the saved plan. |
| `publish_publication(plan)` | Recheck snapshots and Git identities, transactionally publish changed outputs, return their absolute paths |
| `render_svg(comparison, layout)` | Deterministic UTF-8 SVG bytes with XML-escaped labels, point-ratio bars and a reference at one; standard library only |
| `render_table(comparison, layout)` | Deterministic Markdown string with selected paired estimates, recorded confidence bounds, point ratios, reductions, and full coverage counts |
| `replace_section(document, markers, content)` | Require exactly one ordered pair and replace only its interior; document is bytes, content is text |
| `verify_tagged_files(root, tag, files, *, revision=None)` | Compare raw regular-file blobs at a required local tag with supplied bytes; optionally require its commit ID; return the resolved commit |

Import `load_publication(root, configuration, *, identities=None, artifacts_only=False, crate_archives=None)` from
`research_repo_tools.publication_config` to parse a publication TOML file,
validate shared comparison evidence, and return a `PublicationPlan`.
The [declarative contract](DECLARING_PERFORMANCE.md#reusable-publication)
defines runtime identity assertions, recorded phase version labels, optional
measurement eligibility, artifact-only rendering and candidate formatting.
`root` is a `Path`; configuration, document, figure, input, link, and reference
names are normalized root-relative POSIX strings. Paths cannot traverse, alias,
overlap, contain symlinks or Windows directory junctions, enter `.git`, or use
Windows-reserved spellings.
Case and Unicode normalization aliases are rejected on every platform, even when
the target does not yet exist. The root itself is resolved once.

Use the planner to construct plans; the public result record is not an
independent evidence authenticator. Supply every validated input's original bytes
in `inputs`, including historical payloads, provenance, reports, and any source
files used by a custom adapter. At least one retained input is required. The
planner checks those bytes still match disk. Outputs cannot alias inputs.
Additional reference files are snapshotted automatically. Figure values must be
bytes and can come from consumer renderers. The built-in renderer creates SVG;
the generic planner also accepts other figure formats.

`references` uses the existing public
[`ReleaseRule`](publishing-api.md#python-release-api) selector type, with
`replacement=FixedValue(expected_text)` assertions only. In v0.2.7, import
`FixedValue` alongside `ReleaseRule` from `research_repo_tools.releases`;
derived `ReleaseSource` replacements are not accepted by this planner.
Each rule must find exactly its configured number of nonempty
named `value` captures and every capture must equal the expected value. Rules
selecting outputs inspect candidate bytes. This supports release/report identity
and active-link checks without rewriting historical references.

Marker replacement searches literal UTF-8 delimiter bytes and rejects missing,
duplicate, reversed, or overlapping markers. Content cannot introduce a delimiter.
Without a formatter, only content newlines are normalized to LF; two LF bytes
separate each delimiter from the body. Every byte outside the delimiters' interior survives unchanged,
including a BOM, mixed line endings, historical links, and non-UTF-8 bytes.
The optional [formatter](DECLARING_PERFORMANCE.md#reusable-publication) requires
UTF-8 and formats the whole candidate document, including content outside markers.
When publishing figures or CSV alongside it, final validation requires rumdl 0.3.0
or newer and uses its
`--stdin-batch` and `--stdin-batch-targets` support to resolve planned outputs
before they exist. Other links still resolve against the workspace. Markdown
outputs supplied as figures are checked using their candidate content, including
fragment targets; they must also satisfy the formatter policy. No candidate
files or output directories are created during formatting.
References require their selected files to decode as UTF-8.

Renderers require every selected benchmark in both retained samples and require
`layout.unit` to equal the samples' unit. They preserve explicit selection order,
permit repeated display labels without merging bars, and perform no conversion,
measurement, eligibility selection, significance testing, or scientific inference.
The table shows recorded intervals and their confidence level when available;
it never invents an interval for a ratio. SVG is deterministic across runs and
platforms because it serializes geometry directly, with no timestamps or font
outlining. Its visual text metrics depend on the viewer's sans-serif font.

Publication rechecks every input, reference, and output against its snapshot,
including expected absence, immediately before calling `replace_many` once.
File snapshots are checked again after staging and before the first replacement,
so intervening edits remain intact and reject publication.
It also repeats configured Git checks and expands each `GlobCheck` again to
reject added, removed, renamed, unsafe, or aliased matching paths. The TOML adapter
uses the measured case rule for `current-sources` and `current-harness` when the
evidence records it. Otherwise it uses native glob matching on the publication host.
Files outside those patterns do not change the selected inventory. Caught failures
roll back earlier writes. Incomplete rollback exposes `RecoveryError` backups through the
[file-publication contract](files-api.md#python-file-publication-api).
No-op outputs are not rewritten. Concurrent writers must be excluded by the
caller: snapshot comparisons provide neither locking nor crash atomicity.

## Publication configuration v1

The TOML adapter is deliberately specific to
`research-repo-tools/criterion-comparison/v1` payloads and the shared evidence
sidecar. Both `baseline` and `current` sources must be present. It validates the
original payload hash before parsing measurements, then compares independently
configured provenance expectations. Unknown fields, absent required fields,
non-integer schema/count values, and empty required arrays fail before writes.

| Field | Meaning |
| --- | --- |
| `baseline-label`, `current-label` | Optional display labels; default to the expected release tags |
| `begin`, `end` | Required literal marker strings |
| `current-sources`, `current-harness` | Optional glob inventories checked against current shared fingerprints and included in stale-input snapshots |
| `document` | Existing document to update |
| `formatter` | Optional root-relative rumdl configuration for validating and formatting candidate Markdown |
| `links` | Optional nonempty array of `{label, path}` tables; paths must exist or be candidates |
| `manifest`, `payload` | Existing retained sidecar and comparison payload |
| `prose-file` | Optional consumer interpretation, included in the input snapshot |
| `provenance.baseline`, `provenance.current` | Required independently maintained source expectations |
| `references` | Nonempty selector array covering `previous-tag`, `tag`, and `version` |
| `repository` | Optional GitHub `owner/repository`; selects verified links at the current release tag |
| `rows` | Nonempty array of `{benchmark, label}` tables in the desired publication order |
| `schema` | Integer `1` |
| `svg` | Optional generated SVG path; also inserts its image link |
| `tag-policy` | `existing` by default; explicit `prepare` requires a repository and verified prospective working-tree inventories |
| `unit` | Explicit evidence timing unit: `ns`, `us`, `ms`, or `s` |

Each provenance table requires `revision` (full Git commit ID) and `release`
(`v`-prefixed SemVer). The latter must match the retained source's `context.release`.
Optional `source-sha256`, `harness-sha256`, and `context` pins add required equality
checks. Missing retained values never establish equality. The `context` table
cannot repeat `release`. Pins compare retained evidence to expectations; they do
not recapture today's source tree or authenticate the person who supplied it.

Set `verify-tag = true` in a source's provenance table only when the evidence
promises measurement of that exact tagged commit. This resolves its local release
tag and requires the recorded commit ID. A measurement with applied working-tree
changes or a substituted harness needs the consumer's corresponding source/harness
validation; a matching commit alone does not prove those bytes. Configure
`current-sources` and `current-harness` to verify shared fingerprint framing.

Reference tables require `path`, `pattern`, and `source`; optional `count` defaults
to one and `exclude` filters complete matches. Patterns use Python MULTILINE
regex syntax and a named `(?P<value>...)` capture, as in `ReleaseRule`.
`previous-tag` resolves to the baseline release, `tag` to the current release,
and `version` to the current release without its leading `v`. All three selectors
must be represented. Consumers choose precise package and report patterns;
this adapter does not infer report layouts or benchmark eligibility.

Without `repository`, links are URL-encoded relative paths from the document.
With `repository`, the adapter creates GitHub blob links and a raw SVG link at
the current release tag, and requires a locally present tag containing exact
payload, manifest, reference, linked-file, and figure bytes. Generated figures
are checked as candidates, before writes. The explicit `prepare` policy permits
an absent future tag under the [workflow requirements](workflow-api.md); any
existing tag is still checked exactly, including one created after planning.
A linked document or reference to the publication document must match its
candidate at that tag too. Existing-release repairs that differ from stored blobs
remain local or require a new release.

Tag verification uses read-only Git operations at the repository root, checks
regular file modes, and compares raw blobs without newline decoding, Git
clean/smudge filters, or replacement objects. It never fetches. Local tag checks do not verify the remote
repository, a GitHub release asset, or a remote URL's availability. Network asset
retrieval and digest verification remain explicit separate `performance fetch`
operations. Independently establish the intended repository and trusted local tags.

The command supports mutually exclusive `--check` and `--preview` modes. Both
perform the same preflight as publication, including configured Git checks.
Check exits `0` when outputs match and `1` when stale or invalid; preview exits
`0` for valid candidates and prints diffs. Neither creates directories or files.
Default mode publishes the document and figures together. Invalid data raises
`ValueError`, wrong Python types may raise `TypeError`, and I/O/subprocess failures
retain the package's standard diagnostics. CLI failures use stderr without a
traceback; a successful check is silent.

## Publication configuration v2

Schema 2 accepts complete-run v1–v5 and current-only benchmark-series v7 evidence, with the same independent provenance pins, source/harness
checks, references, markers, tagged links, preview/check and transaction contracts
as schema 1. The [task guide](PUBLISHING_REPORTS.md#complete-run-document-sections-and-coordinate-plots)
owns commands and the packaged `complete-publication.toml` provides an editable
configuration example. Schema 1 continues to require comparison evidence.
First-release complete-run v6 evidence is explicitly rejected by this document
publisher; use [schema-2 report promotion](complete-run-api.md#first-release-acquisition)
for its current-only absolute timing report. A v7 series baseline or current-only successor uses only the
current provenance and references for `version` and `tag`. It can publish absolute
timings to a document. Comparisons, ratio SVGs and baseline references are invalid.
See [starting a benchmark series](REUSING_BENCHMARKS.md#starting-a-benchmark-series-after-earlier-releases).
Suite v4 evidence preserves availability and observation-level comparison rules.
Scheduled v5 evidence requires an explicit one-based `trial`; validation checks
the entire schedule before selecting that trial, labels the selected trial in
the document, and links the original full evidence. It does not pool trials or
infer significance. A `trial` setting on nonscheduled evidence is rejected.
Independent v3 measurements can be published even when their phases are not
comparable. Tables mark incompatible cross-phase ratio and reduction cells
unavailable while retaining same-phase comparisons. A configured incompatible
cross-phase ratio SVG rejects the publication before any output writes. See the
[complete-run presentation contract](complete-run-api.md#configured-presentation).

Required common fields are `schema`, `document`, `begin`, `end`, `unit`, `rows`,
`provenance`, and `references`; schema 2 additionally requires `statistic` and
`series`. Select exactly one input mode: `payload` plus `manifest`, or `archive`.
An explicit incomplete or missing scratch pair fails before rendering and never
selects an older run. Archive mode validates the complete retained history and
latest pointer after scratch cleanup. It snapshots all history inputs and adds
a `RunSelectionCheck`, so newly added partial or unindexed runs are also rejected
before publication. Document and artifact outputs cannot enter the selected
archive. Publication does not promote a new run; use the report promotion command
first when immutable archival is required.

| Field | Meaning |
| --- | --- |
| `archive` | Complete history directory, mutually exclusive with explicit evidence paths |
| `comparisons` | Optional nonempty array of `{numerator, denominator}` selecting two distinct configured retained series names |
| `csv` | Optional selected timing CSV path, linked from the document |
| `manifest`, `payload` | Both required in explicit-input mode; original full evidence is linked automatically |
| `measurement` | Optional independent measurement declaration; document publication then requires immutable `archive` selection |
| `missing` | `error` by default; `unavailable` explicitly permits unmapped cells |
| `plot` | Optional coordinate figure table with `path`, `title`, `x-label`, `y-label`, optional `x-scale` and `y-scale` (`linear`/`log`) |
| `release` | Requires `measurement`; defaults to true for document publication and false for artifact-only rendering; false permits policy-checked absolute evidence |
| `rows` | Ordered nonempty array of `{key, label}` with optional finite numeric `coordinate`; coordinates required and unique for a plot |
| `schema` | Integer `2` |
| `series` | Ordered nonempty array of `{name, label, rows}` with optional `label-version` of `release` or `dependency.NAME`. The name selects a retained view and rows map keys to exact benchmark IDs within it |
| `statistic` | Explicit recorded `mean` or `median` |
| `svg` | Optional point-ratio figure; requires exactly one comparison |
| `table` | Optional Markdown style table; controls headings, interval placement, shared timing legend and independently selected comparison columns; see [style fields](complete-run-api.md#configured-presentation) |
| `trial` | Required one-based trial selection for scheduled v5 evidence; prohibited for other evidence |
| `unit` | Must equal the recorded timing unit; no conversion |

The remaining optional common fields are `formatter`, `links`, `repository`, `tag-policy`,
`prose-file`, `current-sources`, and `current-harness`. Schema-1-only
`baseline-label`/`current-label` fields are replaced by explicit series labels.
Unknown fields, ambiguous mappings and duplicated/aliased output paths fail.
The optional `table` controls customize presentation; omitting
them preserves the default output. Table options never change CSV,
figures, source estimates or comparison arithmetic. Nested unknown keys, invalid
types and mismatched comparison heading counts fail before any output writes.
Missing mappings require explicit unavailable policy; unmeasured or out-of-view
mapped IDs always fail. Tables summarize distinct selected measurements,
omitted cases and unavailable cells once for the view.

For `dependency.NAME`, `crate_archives` maps the full selected series name
to a root-relative crate file. The [peer publication guide](PUBLISHING_REPORTS.md#publishing-peer-identities)
describes the lockfile checks, supplemental metadata and appended CSV fields.

Tables, CSV and figures preserve original phase, revision, release and complete
run identity. A peer view of baseline data is never relabeled as a current-phase
measurement. Configured paired comparisons remain presentation views of that
same run; no derived evidence envelope or fabricated measurement is produced.
Ratios and percentage signs follow the
[presentation contract](complete-run-api.md#configured-presentation). Figures show
recorded marginal timing intervals; no ratio intervals or significance claims
are inferred. CSV includes confidence bounds and phase/source/harness identities.

All outputs render before one transaction. Evidence links reference the original
complete payload and envelope; tagged-link checks include CSV and SVG candidates
and the complete retained history inputs. Surrounding document bytes, immutable
history and every previous output survive rejected inputs and caught publication
failure under the shared rollback/recovery contract. Offline preview/check
performs the same validations without writes, measurement or network calls.
