# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.8] - 2026-12-25

### Merged Pull Requests

- Support optional benchmark history and unified cleanup on Rust 1.101.0 [#393](https://github.com/acgetchell/research-repo-tools/pull/393)
- Allow benchmark retries and align recovery guides [#392](https://github.com/acgetchell/research-repo-tools/pull/392)
- Verify retained Criterion Tukey matches in secret scans [#391](https://github.com/acgetchell/research-repo-tools/pull/391)
- Preserve benchmark provenance across Cargo checks and retained report publication [#390](https://github.com/acgetchell/research-repo-tools/pull/390)
- Keep shared Python workflow pins aligned and check external Action references [#389](https://github.com/acgetchell/research-repo-tools/pull/389)
- Isolate notebook sync and distinguish Semgrep probe timeouts [#388](https://github.com/acgetchell/research-repo-tools/pull/388)
- Synchronize selected Rust minimums and preserve toolchain adoption settings [#387](https://github.com/acgetchell/research-repo-tools/pull/387)
- Verify reviewed release tags and improve changelog and release tooling [#384](https://github.com/acgetchell/research-repo-tools/pull/384)
- Resolve historical SemVer tags and consolidate Git fixtures [#383](https://github.com/acgetchell/research-repo-tools/pull/383)
- Simplify Python workflows and strengthen validation and recovery [#381](https://github.com/acgetchell/research-repo-tools/pull/381)
- Bump the github-actions group with 3 updates [#380](https://github.com/acgetchell/research-repo-tools/pull/380)
- Bump astral-sh/setup-uv [#360](https://github.com/acgetchell/research-repo-tools/pull/360)

### Added

- Support optional benchmark history and unified cleanup on Rust 1.101.0 [#393](https://github.com/acgetchell/research-repo-tools/pull/393)
  [`25acb7c`](https://github.com/acgetchell/research-repo-tools/commit/25acb7cedf12998bf14018187feac3e65afc54f5)

  - Support optional benchmark history and unified cleanup on Rust 1.101.0

  Retain published series history when collecting current results and limit
  historical ratios to compatible workloads. Check Cargo inputs and lockfile
  selection, exercise path trimming and default managed Cargo to Git CLI.

  Remove obsolete tools, coverage and stale review runs by default. Verify
  ownership before deletion and let uv prune unused cache entries.

  - Validate shared benchmark baselines and honor cleanup settings

  Check fixed baseline inventories before preparation and replay, and narrow per-case counts to the shared workloads. Use the configured uv for pruning,
  preserve managed Python in offline tests and exercise native cleanup preview explicitly.

- Inherit Cargo path trimming defaults [`ab8baa5`](https://github.com/acgetchell/research-repo-tools/commit/ab8baa58ef1ff027f44c32bca7849dfd3f097146)

  With `inherit-rust = true`, toolchain adoption and `just update` set
  `trim-paths = "all"` in the root Cargo manifest’s `dev` and `release`
  profiles. Tests and benchmarks inherit these defaults unless they
  override them.

  Report profile drift in `toolchain check` even when the compiler is
  current. Leave repositories without a root `Cargo.toml` unchanged.

### Changed

- Simplify Python workflows and strengthen validation and recovery [#381](https://github.com/acgetchell/research-repo-tools/pull/381)
  [`569de41`](https://github.com/acgetchell/research-repo-tools/commit/569de415f67a1b0ec70e3e3c506442a6eadf33ce)

  - Simplify Python workflows and strengthen validation and recovery

  Model acquisition and release states explicitly, centralize CLI diagnostics, and preserve original files when dependency updates or publication fail.

  Consolidate test fixtures and overlapping cases, remove unused helpers, and refresh the locked Python development tools.

  - Roll back interrupted evidence publication and resolve handoff paths once

  Keep exclusive file rollback active during cleanup. Exercise interrupted publication with and without a report, relative release roots, and the full registry
  dispatch path.

  - Commit evidence and reports together before backup cleanup

  Reject hidden workflow subtrees and allow unrelated file links in glob prefixes. Document coverage path matching and exercise interrupted journal writes,
  competing release outputs, and retained evidence invariants.

  - Preserve Windows paths in newline scan diagnostics

  Render the failing filename separately from the OS message so a partial scan reports the original path and still checks readable stubs.

  - Keep creation identities through transaction cleanup

  Use one rollback pass for exclusive creations and replacements. Publish ZIP recordings with the extracted files and reuse exclusive creation for pending
  review records. Exercise teardown interrupts with and without a competing writer.

- Resolve historical SemVer tags and consolidate Git fixtures [#383](https://github.com/acgetchell/research-repo-tools/pull/383)
  [`5d12b90`](https://github.com/acgetchell/research-repo-tools/commit/5d12b908b5752b701fe64c0caf998bac8901d565)

  - Resolve historical SemVer tags and consolidate Git fixtures

  Expose full SemVer validation and local tag resolution for archived evidence. Preserve stable release policy and use the same commit checks for both lookup
  paths.

  Share Git fixture setup across checkout and installed tests. Consolidate duplicate JSON, publication and measurement checks while retaining their regression
  coverage.

  Refs #366

  - Keep tag lookups in the requested repository and cover Git failure paths

  Clear inherited repository selectors during local resolution and tag existence checks. Preserve explicit caller environments for general Git inspection.

  Exercise redirected lookups, batch framing and size boundaries, linked release outputs, and the installation checker Git policy.

- Verify reviewed release tags and improve changelog and release tooling [#384](https://github.com/acgetchell/research-repo-tools/pull/384)
  [`031196b`](https://github.com/acgetchell/research-repo-tools/commit/031196b8d597057e53a049049feb641d21d4074d)

#### feat(release): verify reviewed tags and harden shared tooling

  Bind optional acceptance paths to the reviewed candidate, run tagging in the managed environment and verify the written annotated tag before reporting
  success.

  Preserve CommonMark links and code in changelogs, check release inputs and archive failures, and tighten measurement and workflow contracts. Exercise those
  behaviors in source and installed consumer tests.

#### fix(changelog): format wildcard names immediately before pipe tables

#### fix(changelog): follow rendered links and table boundaries and cover review gaps

- fix(changelog): preserve physical line endings when formatting archived entries

---

- Synchronize selected Rust minimums and preserve toolchain adoption settings [#387](https://github.com/acgetchell/research-repo-tools/pull/387)
  [`df1a629`](https://github.com/acgetchell/research-repo-tools/commit/df1a62948c5e31a812708cfa92630fed2895202d)
  Closes [#371](https://github.com/acgetchell/research-repo-tools/issues/371), [#372](https://github.com/acgetchell/research-repo-tools/issues/372),
  [#386](https://github.com/acgetchell/research-repo-tools/issues/386).

#### feat(toolchain): synchronize selected Rust minimums and preserve overrides

  Extend Rust version checks, previews and rollback to opted-in Cargo projects, and report conflicting Clippy minimums.

  Preserve comments, formatting and line endings when adding missing Semgrep constraints. Validate the dev group includes tooling during setup, checks and
  adoption.

  Protect concurrent edits during dependency updates, preserve Git failure diagnostics and reject incomplete registry responses. Refresh bracex and starlette in
  the development lockfile.

#### fix(selection): omit deleted children of replaced directories

  Keep selecting a replacement file when Git still lists its deleted descendants. Continue to surface access errors and reject non-file Clippy configuration.

#### fix(toolchain): recheck aligned Rust inputs after synchronization

  Reject concurrent changes even when no Rust edits are planned. Preserve edited compiler pins on rollback and validate both Clippy paths during standalone
  input capture.

  Use a real child process for raw Git diagnostics and keep the dependency group and Rust adoption examples in the README.

#### fix(toolchain): preserve local Rust edits during adoption

  Check ignored Clippy settings and capture absent files. Recheck the source inventory after installing tools and verify the captured inputs after staging.
  Leave concurrent edits intact if publication stops.

---

- Isolate notebook sync and distinguish Semgrep probe timeouts [#388](https://github.com/acgetchell/research-repo-tools/pull/388)
  [`5db102f`](https://github.com/acgetchell/research-repo-tools/commit/5db102f5159541d3de84fb9d6ea5eea50b3d8657)

  - Isolate notebook sync and distinguish Semgrep probe timeouts

  Use the selected notebook environment and give the Semgrep version probe a bounded startup budget. Normalize extras and replace embedded programs with
  testable probes and shared fixtures.

  Refresh the audited PDF and Semgrep dependencies. Preserve offline release builds and test byte transport through an isolated child.

  - Reap the Windows stream forwarder directly and verify tool selection

  Bypass the venv launcher for the stdlib forwarder and direct-child test workload so timeout cleanup releases both spool handles. Preserve caller commands and
  immediate cleanup assertions.

  Exercise supplier extra spelling, missing local extras and the real validators recorded by the measurement worker.

- Keep shared Python workflow pins aligned and check external Action references [#389](https://github.com/acgetchell/research-repo-tools/pull/389)
  [`2f2eadb`](https://github.com/acgetchell/research-repo-tools/commit/2f2eadbc134f85f0bc464a3377d8024e95a10d4b)

  - Reconcile supplier workflow pins and check external Action references

  Include declared signer and reusable workflow edits in reviewed shared Python adoption plans. Ship opt-in Semgrep checks for external Action SHAs and version
  comments.

  Preserve complete CLI output, validate process inputs before launch and share scalar validation and regression fixtures.

  Refs #370, #373

  - Reject setup-uv interpreter overrides and recognize external Action subdirectories

  Exercise the isolated runner, release evidence and managed adoption checks through installed consumer regressions.

  - Exercise adoption rollback during concurrent edits and reject invalid inputs
  - Check signer container overrides and verify release evidence during adoption

  Keep consumer Semgrep instructions in the README and cover no-change maintenance and both sides of release verification.

  - Check Docker environment options and cover supplier snapshot and metadata boundaries
  - Follow Actions runner quoting and Docker option arity in signer checks

- Preserve benchmark provenance across Cargo checks and retained report publication [#390](https://github.com/acgetchell/research-repo-tools/pull/390)
  [`88fe7ca`](https://github.com/acgetchell/research-repo-tools/commit/88fe7ca79e7954679f274e20cc2f4b80afd4e6d1)

  - Verify Cargo dependencies and preserve provenance in retained benchmark reports

  Bind offline report checks to the indexed run’s original declaration. Keep explicit promotions on the active policy and check opted-in Cargo records before
  timing.

  Attribute peer libraries to verified packages in Markdown, CSV and SVG. Count distinct observations and describe only the comparison columns shown.

  Refs #376, #375, #362

  - Protect profiling lockfiles and verify the captured publication inputs

  Record local package digests for profiles without a phase export. Use the same fingerprint framing for the exact bytes captured by the archive verifier.
  Exercise both failures in the installed consumer suite.

  - Cover retained policy rejection and verified peer publication across lockfile sources

  Exercise legacy checksums, record selection, policy changes and unavailable cross-suite comparisons through the installed consumer tests.

  - Protect every suite’s lockfiles during profiling and document peer publication in the README

  Exercise output collisions with later suites and distinguish matching harness overlays from absent exported lockfiles.

  - Run the synthetic review writer directly and cover invalid report inputs

  Avoid a Windows venv launcher retaining the test directory on early output failure. Verify promotion rejects an absent policy or non-boolean release flag, and
  schema 1 rejects peer archives without changing files.

### Fixed

- Verify retained Criterion Tukey matches in secret scans [#391](https://github.com/acgetchell/research-repo-tools/pull/391)
  [`c00aef4`](https://github.com/acgetchell/research-repo-tools/commit/c00aef4dfec43801e583045985ff08cffaa17e79)
  Closes [#363](https://github.com/acgetchell/research-repo-tools/issues/363).

  Check complete runs and embedded trials against the scanned evidence before clearing full or clipped findings from both redacted reports. Keep ambiguous
  matches and other rules blocking.

  Expose the original findings for audits and document how to scan an acquired release without changing tracked policy or repeating measurements.

- Allow benchmark retries and align recovery guides [#392](https://github.com/acgetchell/research-repo-tools/pull/392)
  [`24b0f64`](https://github.com/acgetchell/research-repo-tools/commit/24b0f64ba1fe311cc0506e0ab13896f46693d233)
  Closes [#385](https://github.com/acgetchell/research-repo-tools/issues/385), [#377](https://github.com/acgetchell/research-repo-tools/issues/377),
  [#364](https://github.com/acgetchell/research-repo-tools/issues/364), [#368](https://github.com/acgetchell/research-repo-tools/issues/368).

  Reserve time for recovery markers after the final annotated tag read.
  Bound fetch and confirmation retries across the entire operation.

  Pair each release step with its recovery procedure and preserve old links.
  Explain how to revalidate an amended candidate, check the merge commit
  and follow the original run through manual registry approval.

- Require Rust 1.101 for trimmed Cargo profiles [`7efc93d`](https://github.com/acgetchell/research-repo-tools/commit/7efc93d613356c6fc3c61b7833d47473e17dd229)

  Check declared root minimums before applying trim-paths. Explain how to
  raise rust-version manually or opt into supplier-managed minimums.

  Register Cargo and compiler rollback before the first rename so an
  interrupt during backup cleanup cannot leave a partial update. Cover
  recovery, profile placement and invalid release asset responses.

### Maintenance

- Bump astral-sh/setup-uv [#360](https://github.com/acgetchell/research-repo-tools/pull/360)
  [`cb44391`](https://github.com/acgetchell/research-repo-tools/commit/cb44391315ac6067475d3a1663741af585810de3)

  Bumps the github-actions group with 1 update: [astral-sh/setup-uv](https://github.com/astral-sh/setup-uv).

  Updates `astral-sh/setup-uv` from 10.4.0 to 10.4.2

  - [Release notes](https://github.com/astral-sh/setup-uv/releases)
  - [Commits](https://github.com/astral-sh/setup-uv/compare/1db35dd8eee11c5894872e0b383ae6c406cf738d...36300bab3f61b84e19f32b6bd26b7897f3c7e951)

- Bump the github-actions group with 3 updates [#380](https://github.com/acgetchell/research-repo-tools/pull/380)
  [`b1dd64b`](https://github.com/acgetchell/research-repo-tools/commit/b1dd64b5f63b87837bce37bb8ae871ce19d6e14a)

  Bumps the github-actions group with 3 updates: [github/codeql-action/init](https://github.com/github/codeql-action),
  [github/codeql-action/analyze](https://github.com/github/codeql-action) and [github/codeql-action/upload-sarif](https://github.com/github/codeql-action).

  Updates `github/codeql-action/init` from 4.39.5 to 4.39.6

  - [Release notes](https://github.com/github/codeql-action/releases)
  - [Changelog](https://github.com/github/codeql-action/blob/main/CHANGELOG.md)
  - [Commits](https://github.com/github/codeql-action/compare/915412ff23e8b7659517e607487dbeae018f2934...819595899d1cfe1cc8699600736abce75d59edb3)

  Updates `github/codeql-action/analyze` from 4.39.5 to 4.39.6
  - [Release notes](https://github.com/github/codeql-action/releases)
  - [Changelog](https://github.com/github/codeql-action/blob/main/CHANGELOG.md)
  - [Commits](https://github.com/github/codeql-action/compare/915412ff23e8b7659517e607487dbeae018f2934...819595899d1cfe1cc8699600736abce75d59edb3)

  Updates `github/codeql-action/upload-sarif` from 4.39.5 to 4.39.6
  - [Release notes](https://github.com/github/codeql-action/releases)
  - [Changelog](https://github.com/github/codeql-action/blob/main/CHANGELOG.md)
  - [Commits](https://github.com/github/codeql-action/compare/915412ff23e8b7659517e607487dbeae018f2934...819595899d1cfe1cc8699600736abce75d59edb3)

## [0.3.7] - 2026-12-11

### Merged Pull Requests

- Prepare exact GitHub Actions updates and clarify Python API contracts [#358](https://github.com/acgetchell/research-repo-tools/pull/358)
- Fingerprint Cargo builds, validate Semgrep rules, and synchronize opted-in MSRVs [#357](https://github.com/acgetchell/research-repo-tools/pull/357)
- Verify staged benchmarks and recover release evidence [#356](https://github.com/acgetchell/research-repo-tools/pull/356)
- Model measurement, release, and review states explicitly [#355](https://github.com/acgetchell/research-repo-tools/pull/355)
- Number recoverable steps in the guide and template [#350](https://github.com/acgetchell/research-repo-tools/pull/350)

### Changed

- Model measurement, release, and review states explicitly [#355](https://github.com/acgetchell/research-repo-tools/pull/355)
  [`fb16e34`](https://github.com/acgetchell/research-repo-tools/commit/fb16e343b57228056a7e2223e5f131f3859725c3)

  Distinguish unbound calibration targets from runnable studies and make sampling policies and baseline modes explicit. Reject conflicting sample names and
  incomplete release evidence before acquisition or provider calls.

  Separate review quotes from saved consent requests, model registry publication states, and simplify workflow action references and trial recovery. Cover the
  supported constructors and failure paths in installed consumer tests.

- Verify staged benchmarks and recover release evidence [#356](https://github.com/acgetchell/research-repo-tools/pull/356)
  [`180223d`](https://github.com/acgetchell/research-repo-tools/commit/180223d23d98d8566c53b9e2108389b0eb57bd91)

#### feat(release): verify staged benchmarks and recover release evidence

  Bind verification to provider-backed run attempts, confirm the live draft inventory, and recover interrupted benchmark and published-event receipts. Run
  installed consumer contracts directly through pytest.

#### fix(release): enforce attempt deadlines and preserve benchmark recovery evidence

#### test(release): cover recovery races and verify timed-out workloads stop

#### fix(benchmarks): retain transient recovery read failures across reruns

- test(benchmarks): verify workload termination and exact draft rejection reasons

---

- Fingerprint Cargo builds, validate Semgrep rules, and synchronize opted-in MSRVs [#357](https://github.com/acgetchell/research-repo-tools/pull/357)
  [`f8ecc98`](https://github.com/acgetchell/research-repo-tools/commit/f8ecc987aad9db6a5851af1a4250c8aed8e11a25)

#### feat: fingerprint Cargo builds and validate consumer tooling

  Add Cargo build provenance, verified Semgrep rule validation, and opt-in MSRV synchronization. Repair release, calibration, notebook, and portability defects
  found in the whole-repository review.

#### fix: track Cargo build inputs and preserve concurrent manifest edits

  Resolve deferred Python writers in their lexical scopes, bound release polling and retries by one deadline, and rebuild notebook kernels after a probe
  timeout. Restore the native source job order and cover the review regressions in source and installed-package tests.

#### fix: respect global rebinding order and Cargo environment precedence

  Follow direct Python calls when global bindings affect writer detection. Resolve compiler wrappers through the configured Cargo PATH and fingerprint ambient
  overrides of declared build inputs. Verify manifest rollback with a failure after publication.

---

- Prepare exact GitHub Actions updates and clarify Python API contracts [#358](https://github.com/acgetchell/research-repo-tools/pull/358)
  [`e04abf8`](https://github.com/acgetchell/research-repo-tools/commit/e04abf8bf19020cf7b78cfcf30bec602f04e9fa8)

  - Prepare exact GitHub Actions updates and model Python tooling contracts explicitly
  - Recheck wrapper versions, preserve native measurement globs, and verify consumer guidance

  Protect scanner destinations from separate Git metadata and isolate the uv workspace probe. Exercise the reviewed Actions plan during concurrent input changes
  and document tested changelog and dataset workflows.

  - Replay measured glob rules and resolve wrapper pins from their configuration source

### Documentation

- Number recoverable steps in the guide and template [#350](https://github.com/acgetchell/research-repo-tools/pull/350)
  [`cbf7109`](https://github.com/acgetchell/research-repo-tools/commit/cbf71094391658d5a554074e94e065b0b0fe236c)

## [0.3.6] - 2026-12-07

### Merged Pull Requests

- Run native Criterion studies and verify split uv index markers [#342](https://github.com/acgetchell/research-repo-tools/pull/342)
- Gate release measurements, preserve published changelogs, and validate dependency updates [#340](https://github.com/acgetchell/research-repo-tools/pull/340)
- Bump the github-actions group with 3 updates [#339](https://github.com/acgetchell/research-repo-tools/pull/339)
- Share verified Cargo signing and benchmark workflows [#338](https://github.com/acgetchell/research-repo-tools/pull/338)
- Stream authenticated native wheel verification [#334](https://github.com/acgetchell/research-repo-tools/pull/334)
- Recover original release evidence and correct Criterion calibration [#333](https://github.com/acgetchell/research-repo-tools/pull/333)
- Verify staged benchmarks, preserve build indexes and retire OpenTelemetry pins [#331](https://github.com/acgetchell/research-repo-tools/pull/331)
- Resume staging with a stable controller environment [#328](https://github.com/acgetchell/research-repo-tools/pull/328)
- Qualify Criterion families and share the native adapter [#327](https://github.com/acgetchell/research-repo-tools/pull/327)
- Calibrate Criterion protocols and preserve release acquisitions [#324](https://github.com/acgetchell/research-repo-tools/pull/324)
- Verify individual archives and update dependency-group pins [#323](https://github.com/acgetchell/research-repo-tools/pull/323)

### Added

- Verify individual archives and update dependency-group pins [#323](https://github.com/acgetchell/research-repo-tools/pull/323)
  [`25376b5`](https://github.com/acgetchell/research-repo-tools/commit/25376b52f8f0bf83b5c470fb0d266ba31a7d1ad9)
  Closes [#320](https://github.com/acgetchell/research-repo-tools/issues/320).

#### feat(deps): verify individual archives and update dependency-group pins

- Add `deps verify-artifact` to check a wheel, sdist, or Rust crate
  against its lockfile and registry without running package code.
- Verify installed Python files against a compatible published wheel
  or, for configured source builds, the wheel recorded in the build receipt.
- Update exact registry pins across the main project's dependency groups in one resolution. Advance matching build-backend pins alongside the build group and
  preserve explicit local versions.
- Reconcile the project uv pin when an external package manager has
  already upgraded uv.

---

- Qualify Criterion families and share the native adapter [#327](https://github.com/acgetchell/research-repo-tools/pull/327)
  [`f3ac965`](https://github.com/acgetchell/research-repo-tools/commit/f3ac96536ace83e972ac96297f9a3c33c76d51e3)
- Share verified Cargo signing and benchmark workflows [#338](https://github.com/acgetchell/research-repo-tools/pull/338)
  [`ef4b25b`](https://github.com/acgetchell/research-repo-tools/commit/ef4b25b481a6f8412512df4bf4c576143f78a626)

#### feat(release): share verified Cargo signing and benchmark workflows

  Select the exact consumer uv for release recipes and hand off a minimal verified runtime to credentialed jobs. Ship the Cargo CI signer, draft writer, and
  staged benchmark verifier with installed consumer tests.

#### fix(release): authenticate ref-qualified workflow run paths

  Accept the expected branch or tag suffix while retaining a canonical workflow path in signed evidence. Exercise the producer, signer, staged verifier and
  runtime rejection paths in installed-consumer tests.

#### fix(release): preserve verified runtime and handoff identities

  Select the active locked index and the recorded interpreter variant. Canonicalize equivalent main-run paths during promotion, preserve receipt compatibility
  and partial-write errors, and report failed producer checks.

#### fix: preserve the selected Justfile across release recipes

#### fix(release): preserve native launcher arguments and isolate signing outputs

#### test(release): observe native uv commands in installed consumer fixtures

#### fix(release): honor native policy selection throughout draft preparation

#### docs(release): explain staged benchmark trust and artifact visibility

#### fix(release): reject malformed uv declarations and moved tag refs early

#### fix(release): protect checkout inputs and support offline Python launchers

#### fix(release): validate hosted dispatch inputs and reserve draft recovery time

#### docs(test): identify release workflow shell prerequisites

#### test(release): diagnose missing workflow tools and verify symlink rejection

#### test(windows): find Git Bash independently of unrelated shell entries

#### test(release): exercise the producer digest and retained dispatch receipt

### Changed

- Calibrate Criterion protocols and preserve release acquisitions [#324](https://github.com/acgetchell/research-repo-tools/pull/324)
  [`4f9625c`](https://github.com/acgetchell/research-repo-tools/commit/4f9625ce80f112eef5a8b3c10f2d0e7957e81d65)

#### feat(performance): calibrate Criterion protocols with independent trials

  Compare false alarms and slowdown detection across protocols and workload families, retain raw sessions, and resume interrupted studies. Share the release
  acquisition owner across preparation, capture, and acceptance.

  Verify source-build receipts in multi-project Python consumers and stream retained evidence during supplier adoption.

#### test(performance): isolate release acquisition recovery fixtures

  Create the checkpoint parent in the calibration walkthrough and exercise the default owner independently of operator shell settings.

#### fix(performance): stop calibration workloads on timeout

  Run consumer controls and measurements in a separate POSIX process group or a Windows job so a timed-out subprocess cannot contaminate a resumed session.

#### fix(performance): verify effective Criterion settings before scoring

  Require the measured harness to identify its applied group settings, retain those settings with each arm, and verify them again on replay. Reject
  unrepresentable durations and confidence levels before starting a study.

#### fix: reap calibration workloads and verify virtualenv version claims

#### fix(performance): stop calibration workers when the supervisor disconnects

#### fix: verify calibration outcomes and bind nested Python selection to its environment

- fix(performance): distinguish exited workers from live cleanup groups

---

- Gate release measurements, preserve published changelogs, and validate dependency updates [#340](https://github.com/acgetchell/research-repo-tools/pull/340)
  [`4baedfd`](https://github.com/acgetchell/research-repo-tools/commit/4baedfda0ab174e5d5073763315d90dda32bbffc)

#### feat(release): gate measurements on correctness and preserve published notes

  Track checkpoint inputs across acquisition and retries, report Python dependency pins across projects, and verify downstream development pins with
  importlib_metadata loaded. Use the consumer workflow name in evidence recovery and migrate the toolchain to ty 1.2.

#### fix(deps): retain hashes on uv build constraints during updates

#### test(deps): exercise aggregate updates at the minimum uv version

#### fix(release): verify retained correctness on promotion and preserve linked changelog history

#### test: cover archived introductions and unpinned audit exports

#### fix: preserve publication checks and safe dependency diagnostics

#### fix: retain release boundaries and track Cargo build scripts

#### test: load the shared Git fixture in isolated changelog checks

#### fix: preserve linked changelog images and clarify acquisition recovery

#### fix: preserve multiline references when rotating published notes

#### fix: retain changelog navigation and legacy note references

#### refactor: share dependency and changelog parsing across workflows

#### fix: preserve rendered changelog references and honor inherited uv policy

#### fix: retain destination semantics when archiving changelog links

#### fix: retain exact Git subdirectories through dependency updates and promotion

#### fix: verify changelog reference meaning before splitting release history

#### fix: preserve container depth for legacy Markdown references

- fix: retain reference links used only in an archive introduction

---

- Run native Criterion studies and verify split uv index markers [#342](https://github.com/acgetchell/research-repo-tools/pull/342)
  [`af11da7`](https://github.com/acgetchell/research-repo-tools/commit/af11da7d9229b7d87a6f9c39e2f5409d130ea1b8)

#### feat(performance): run native Criterion studies and verify split uv markers

  Build calibrated Cargo targets and resume declared benchmark series. Accept equivalent marker unions while verifying locked Python index sources. Consolidate
  shared subprocess, virtual environment, and consumer test code.

#### fix(performance): preserve Visual Studio discovery for Cargo calibration

  Keep the Windows installation paths needed to find the MSVC linker in isolated Cargo builds. Exercise native result handling, build cleanup, readiness
  timeouts, uv marker limits, and project-local Semgrep setup.

### Fixed

- Resume staging with a stable controller environment [#328](https://github.com/acgetchell/research-repo-tools/pull/328)
  [`3be171b`](https://github.com/acgetchell/research-repo-tools/commit/3be171ba49118f84474f1bc2861e000bc075d18c)

  Keep the locked controller at a checkout-specific path across staging retries. Document recovery of partial v0.3.5 journals and verify reuse of the original
  asset IDs across processes.

  Include the pending regression tests for source builds, resolver inputs, calibration sessions and release acquisitions.

- Verify staged benchmarks, preserve build indexes and retire OpenTelemetry pins [#331](https://github.com/acgetchell/research-repo-tools/pull/331)
  [`07eb914`](https://github.com/acgetchell/research-repo-tools/commit/07eb9141c87a27938530a7a98b5995ce71b6ac30)

#### fix(release): require benchmark verification before publishing a draft

#### test(release): cover verifier recovery and publication rejection paths

#### fix(release): preserve dangling benchmark receipt claims

#### fix(deps): preserve verified index mappings during build-tool export

#### test(release): make benchmark failure assertions portable and specific

#### fix(release): bind verifier policy to the released commit and align source builds

#### fix(release): use the same committed policy for benchmark staging and dispatch

#### fix(release): preserve committed workflow selection through registry handoff

#### test(release): model committed policies in synthetic publication checkouts

#### fix(semgrep): retire shared OpenTelemetry pins with Semgrep 1.188.0

- test(semgrep): isolate trace export from caller telemetry settings

---

- Recover original release evidence and correct Criterion calibration [#333](https://github.com/acgetchell/research-repo-tools/pull/333)
  [`344e08c`](https://github.com/acgetchell/research-repo-tools/commit/344e08ccea4c123f5ae261e0bb8640cfbd39f28e)

#### fix(release): recover original release evidence and correct calibration boundaries

#### fix(release): authenticate captured draft targets during recovery

#### fix(release): recheck local recovery evidence immediately before retention

#### test(release): run installed registry and GitHub workflow suites separately

- test(performance): bound installed acquisition and publication suites independently

---

- Stream authenticated native wheel verification [#334](https://github.com/acgetchell/research-repo-tools/pull/334)
  [`7f664c0`](https://github.com/acgetchell/research-repo-tools/commit/7f664c0c9dad055f8d746161375b47a0eba6b243)

#### fix(deps): stream and bound authenticated native wheel verification

#### fix(deps): preserve native deadlines and scope metadata lookup

#### fix(deps): validate installed record fields and bound legacy metadata discovery

#### fix(deps): bound runtime package discovery and accept HTTP length whitespace

#### fix(deps): discover selected identities once per observation phase

#### fix(deps): enforce deadlines between relocated file reads

#### fix(deps): preflight launcher-prefixed runtime ZIP indexes

#### fix(deps): resume truncated wheel downloads and retry registry reads

#### fix(deps): verify live file identities and diagnose short ZIP reads

#### fix(deps): snapshot runtime indexes and preserve native file spelling

#### fix(deps): propagate runtime ZIP read failures through final metadata checks

#### fix(deps): inspect bounded runtime ZIP subdirectories

#### fix(deps): preserve installed link names and check the final archive read

#### fix(deps): verify embedded launchers and bound each freshness pass

#### fix(deps): recheck installed ownership and count only HTTP body bytes

### Maintenance

- Bump the github-actions group with 3 updates [#339](https://github.com/acgetchell/research-repo-tools/pull/339)
  [`a1bd32c`](https://github.com/acgetchell/research-repo-tools/commit/a1bd32caa78fb3f03f8b15c6c8dbdd667ea09d5e)

  Bumps the github-actions group with 3 updates: [github/codeql-action/init](https://github.com/github/codeql-action),
  [github/codeql-action/analyze](https://github.com/github/codeql-action) and [github/codeql-action/upload-sarif](https://github.com/github/codeql-action).

  Updates `github/codeql-action/init` from 4.39.4 to 4.39.5

  - [Release notes](https://github.com/github/codeql-action/releases)
  - [Changelog](https://github.com/github/codeql-action/blob/main/CHANGELOG.md)
  - [Commits](https://github.com/github/codeql-action/compare/1bd86f2fdb4b86187fa4059f16f31a3202acc9ea...915412ff23e8b7659517e607487dbeae018f2934)

  Updates `github/codeql-action/analyze` from 4.39.4 to 4.39.5
  - [Release notes](https://github.com/github/codeql-action/releases)
  - [Changelog](https://github.com/github/codeql-action/blob/main/CHANGELOG.md)
  - [Commits](https://github.com/github/codeql-action/compare/1bd86f2fdb4b86187fa4059f16f31a3202acc9ea...915412ff23e8b7659517e607487dbeae018f2934)

  Updates `github/codeql-action/upload-sarif` from 4.39.4 to 4.39.5
  - [Release notes](https://github.com/github/codeql-action/releases)
  - [Changelog](https://github.com/github/codeql-action/blob/main/CHANGELOG.md)
  - [Commits](https://github.com/github/codeql-action/compare/1bd86f2fdb4b86187fa4059f16f31a3202acc9ea...915412ff23e8b7659517e607487dbeae018f2934)

## [0.3.5] - 2026-12-01

### Merged Pull Requests

- Publish reviewed GitHub releases and inherit Rust toolchains [#302](https://github.com/acgetchell/research-repo-tools/pull/302)

### Added

- Publish reviewed GitHub releases and inherit Rust toolchains [#302](https://github.com/acgetchell/research-repo-tools/pull/302)
  [`c967a58`](https://github.com/acgetchell/research-repo-tools/commit/c967a584cddeeca7dfc015ae8fd33b07ef5b0923)
  Closes [#296](https://github.com/acgetchell/research-repo-tools/issues/296), [#297](https://github.com/acgetchell/research-repo-tools/issues/297),
  [#298](https://github.com/acgetchell/research-repo-tools/issues/298), [#299](https://github.com/acgetchell/research-repo-tools/issues/299),
  [#300](https://github.com/acgetchell/research-repo-tools/issues/300), [#301](https://github.com/acgetchell/research-repo-tools/issues/301).

#### feat: publish reviewed GitHub releases and inherit Rust toolchains

  Inspect draft wording, asset identities and digests before publication.
  Resume interrupted staging from the original handoff and verify the
  immutable release before dispatching an optional registry upload.

  Allow consumers to adopt the Rust compiler shipped by their selected
  tooling release. Compare equivalent Python versions across dependency
  and publication checks while retaining the locked artifact identity.

  Correct Unicode diagnostic columns and changelog links, bound benchmark
  heartbeat waits, and enable Codecov's default pull request comments.

## [0.3.4] - 2026-11-29

### Merged Pull Requests

- Unify verified releases for Python and Cargo and support trusted uv indexes [#294](https://github.com/acgetchell/research-repo-tools/pull/294)
- Bump the github-actions group with 4 updates [#289](https://github.com/acgetchell/research-repo-tools/pull/289)
- Validate release handoffs and preserve case in coverage reports [#284](https://github.com/acgetchell/research-repo-tools/pull/284)

### Changed

- Unify verified releases for Python and Cargo and support trusted uv indexes [#294](https://github.com/acgetchell/research-repo-tools/pull/294)
  [`b4e0b20`](https://github.com/acgetchell/research-repo-tools/commit/b4e0b204c728a3cc6919d8d3610947e27eed79f5)

#### feat(release): unify verified publication and dependency provenance

#### fix(release): tighten handoff recovery and index validation

#### fix(release): revalidate publication decisions across approval steps

#### fix(release): bind approval retries and verify native package workflows

#### fix(release): recover dispatch receipts and resolve workspace metadata

#### fix(release): select the configured Cargo package across publication

#### fix(release): preserve reviewed evidence through registry approval

#### fix(release): handle unsent dispatches and Simple API variants

#### fix(release): reconcile rejected requests and verify provider metadata

#### fix(release): recheck verified archives and isolate workflow fixtures

#### fix(release): preserve backup and dispatch receipts across publication failures

#### fix(release): check dispatch capacity before publishing reviewed assets

#### fix(release): verify pending approvals and preserve recoverable evidence

#### fix(release): recheck the approved release and recover advancing registry runs

#### fix(release): recover benchmark receipts and recheck publication inputs

#### fix(release): reverify stopped registry runs before renewed approval

### Fixed

- Validate release handoffs and preserve case in coverage reports [#284](https://github.com/acgetchell/research-repo-tools/pull/284)
  [`9efa8d4`](https://github.com/acgetchell/research-repo-tools/commit/9efa8d4c439eb8c4bce36ccd73a7a3364b9c10da)

#### fix: validate release handoffs and preserve case in coverage reports

- Reject malformed GitHub listings before accepting a prepared draft or
  posting release evidence, and distinguish the final publishing check.
- Keep case-distinct Cobertura filenames and prefix matches separate on
  Windows when a report comes from a case-sensitive checkout.
- Simplify the maintainer and consumer release checklists, document the
  v0.3.3 upgrade, and consolidate Actions and benchmark publishing guidance.

#### fix: verify signed draft assets before publishing GitHub releases

### Maintenance

- Bump the github-actions group with 4 updates [#289](https://github.com/acgetchell/research-repo-tools/pull/289)
  [`0277b85`](https://github.com/acgetchell/research-repo-tools/commit/0277b850049855b95178c5e4cbc0607eb7226fef)

  Bumps the github-actions group with 4 updates: [astral-sh/setup-uv](https://github.com/astral-sh/setup-uv),
  [github/codeql-action/init](https://github.com/github/codeql-action), [github/codeql-action/analyze](https://github.com/github/codeql-action) and
  [github/codeql-action/upload-sarif](https://github.com/github/codeql-action).

  Updates `astral-sh/setup-uv` from 10.3.3 to 10.4.0

  - [Release notes](https://github.com/astral-sh/setup-uv/releases)
  - [Commits](https://github.com/astral-sh/setup-uv/compare/68559e99cc807c1eb7e9238fd43a15bba460eec2...1db35dd8eee11c5894872e0b383ae6c406cf738d)

  Updates `github/codeql-action/init` from 4.39.3 to 4.39.4
  - [Release notes](https://github.com/github/codeql-action/releases)
  - [Changelog](https://github.com/github/codeql-action/blob/main/CHANGELOG.md)
  - [Commits](https://github.com/github/codeql-action/compare/33d7b85da1a04171e211befe2c739303b9a4c066...1bd86f2fdb4b86187fa4059f16f31a3202acc9ea)

  Updates `github/codeql-action/analyze` from 4.39.3 to 4.39.4
  - [Release notes](https://github.com/github/codeql-action/releases)
  - [Changelog](https://github.com/github/codeql-action/blob/main/CHANGELOG.md)
  - [Commits](https://github.com/github/codeql-action/compare/33d7b85da1a04171e211befe2c739303b9a4c066...1bd86f2fdb4b86187fa4059f16f31a3202acc9ea)

  Updates `github/codeql-action/upload-sarif` from 4.39.3 to 4.39.4
  - [Release notes](https://github.com/github/codeql-action/releases)
  - [Changelog](https://github.com/github/codeql-action/blob/main/CHANGELOG.md)
  - [Commits](https://github.com/github/codeql-action/compare/33d7b85da1a04171e211befe2c739303b9a4c066...1bd86f2fdb4b86187fa4059f16f31a3202acc9ea)

## [0.3.3] - 2026-11-26

### Merged Pull Requests

- Streamline release checklists and recovery procedures [#282](https://github.com/acgetchell/research-repo-tools/pull/282)
- Reverify published benchmark series and preserve report evidence [#280](https://github.com/acgetchell/research-repo-tools/pull/280)
- Verify staged release assets and clean Cargo packages [#278](https://github.com/acgetchell/research-repo-tools/pull/278)

### Added

- Verify staged release assets and clean Cargo packages [#278](https://github.com/acgetchell/research-repo-tools/pull/278)
  [`51e98d3`](https://github.com/acgetchell/research-repo-tools/commit/51e98d32d68cb98d8543d22e6e9eb48e92185638)

  - Verify Cargo's default and all-feature archives in separate build directories and retain the matching package bytes.
  - Bind release review to the original signed Cargo selection, draft and staged asset IDs. Recheck the live source, required checks and asset inventory when
    publishing.
  - Validate portable asset names before staging and enforce a reviewed tag and commit across grouped GitHub Actions.
  - Preserve the registry download deadline when a native DNS wait wakes early on Windows.
  - Document release recovery and show how to configure the Actions checks.

### Documentation

- Correct setup order, benchmark provenance, and release checks
  [`b1e07b8`](https://github.com/acgetchell/research-repo-tools/commit/b1e07b80a99948a187f4c333d369c6e187a7545c)

  - Use `uv add --no-sync` so setup installs declared tools before syncing
    the development environment.
  - Explain which tooling versions support grouped GitHub Actions pins and post-publication benchmark series verification.
  - Clarify how benchmarks record source revisions, when worktrees need mutation permission, and how archived reports select their renderer.
  - Document when Python type hints load optional dependencies.
  - Describe the digest returned by Cargo archive verification and how
    publication checks staged assets against the reviewed inventory.

- Streamline release checklists and recovery procedures [#282](https://github.com/acgetchell/research-repo-tools/pull/282)
  [`821c913`](https://github.com/acgetchell/research-repo-tools/commit/821c91355a226dad192e5e91376615f4585ce541)

#### docs: streamline release checklists and recovery procedures

  Organize the maintainer and consumer checklists around selecting a tag, preparing the release PR, and publishing the reviewed commit. Link interrupted
  releases to recovery steps for the original run, draft, and registry files.

#### docs: clarify recovery of drafts with expired evidence

#### docs: verify draft assets and renew expired release candidates

### Fixed

- Reverify published benchmark series and preserve report evidence [#280](https://github.com/acgetchell/research-repo-tools/pull/280)
  [`2f21d77`](https://github.com/acgetchell/research-repo-tools/commit/2f21d77d54457ee54a070c82a655b3d254d76ab1)
  Closes [#274](https://github.com/acgetchell/research-repo-tools/issues/274), [#275](https://github.com/acgetchell/research-repo-tools/issues/275).

  - Accept an immutable series release at registry approval when its tag,
    commit, workload contract, and earlier history match the acquisition.
  - Report skipped CodeRabbit files with lowercase filename fields and
    document how to review a release with one receipt-verified raw payload.
  - Preserve physical lines in reports, notebooks, TeX dates, and release
    notes. Use renderer 4 for new reports and verify older reports with
    their recorded renderers.
  - Resolve package type hints on demand, combine equivalent coverage paths,
    and fingerprint importable packages under linked directories.
  - Update uv to 0.13.10 and refresh the locked development dependencies.

## [0.3.2] - 2026-11-23

### Merged Pull Requests

- Support benchmark series, candidate preflight, and changelog rebuilds [#271](https://github.com/acgetchell/research-repo-tools/pull/271)

### Added

- Support benchmark series, candidate preflight, and changelog rebuilds [#271](https://github.com/acgetchell/research-repo-tools/pull/271)
  [`50411be`](https://github.com/acgetchell/research-repo-tools/commit/50411bece810360c831413ccb35751b6f8dcd61d)

#### feat(release): support benchmark series and offline candidate checks

  Capture a new workload baseline before tagging, bind later paired acquisitions to published series history, and verify candidate source and report evidence
  before merge.

  Add a preview-first changelog rebuild, retain skipped-file details for incomplete CodeRabbit reviews, and consolidate consumer and release documentation.

#### fix(release): reject shallow rebuilds and recheck candidate source after history lookup

  Cover shallow preview and apply, and reject a tracked edit made during final candidate verification. Clarify how to restore the release commit and reconcile
  an incomplete draft.

#### docs(release): verify evidence before resuming and reconcile partial drafts

  Recover the post-tag verification summary before watching the draft workflow. Identify failed uploads by draft and asset ID, preserve the signed attachment,
  and specify when staging can safely retry.

#### docs(release): route failed draft creation to retry checks

### Documentation

- Clarify consumer setup and release steps [`9bc4cc3`](https://github.com/acgetchell/research-repo-tools/commit/9bc4cc38c9c28fca7c3e1d95edb1ce45aff08dcb)

  Document fresh installs and upgrades to v0.3.1 with the matching Justfile and bootstrap helper. Show maintainers how to find the reviewed merge commit and CI
  run and reuse the captured draft ID through publication and verification.

## [0.3.1] - 2026-11-21

### Merged Pull Requests

- Preserve squash details and link closed issues [#263](https://github.com/acgetchell/research-repo-tools/pull/263)
- Automate supplier adoption and release verification [#262](https://github.com/acgetchell/research-repo-tools/pull/262)

### Changed

- Automate supplier adoption and release verification [#262](https://github.com/acgetchell/research-repo-tools/pull/262)
  [`780ecdd`](https://github.com/acgetchell/research-repo-tools/commit/780ecdd89d47f5144ed5d29d5b635e00fc8477b1)
  Closes [#259](https://github.com/acgetchell/research-repo-tools/issues/259), [#260](https://github.com/acgetchell/research-repo-tools/issues/260),
  [#261](https://github.com/acgetchell/research-repo-tools/issues/261).

#### feat(release): automate supplier adoption and streamline release checks

- Opt in to exact PyPI supplier upgrades and attested Git-pin promotion
  while keeping the manifest, lock, installed tools, and source policy aligned.
- Verify the reviewed commit during tagging, report the new tag and notes,
  and share the managed Cargo cache between locked fetch and release checks.
- Add a configurable registry GET budget and identify the slow package or
  artifact in connection, stalled-read, and deadline diagnostics.
- Reuse authenticated dependency observations and cached crate bytes where
  allowed while refreshing registry yank status before publication.
- Keep GitHub and registry approvals separate and verify the published
  crate checksum against the retained archive on the immutable release.
- Preserve concurrent notebook edits, bind legacy baselines to the bytes
  extracted, and fix timing-only reports and incomplete release discovery.

#### feat(security): add Gitleaks finding and exception review

  Summarize redacted scan reports and compare proposed repository policies against the same working-tree snapshot and Git history. Ship both commands in the
  consumer Justfile and document the exception review workflow.

  Preserve normalized Python pin names and exercise retained crate verification through Cargo upload-timeout recovery.

#### fix(deps): honor Python support when selecting supplier releases

  Filter registry upgrades and automatic Git promotions by the Python range of the supplier declaration, including group constraints. Use the packaging 26.3
  range API to identify releases whose available artifacts cover that range.

#### fix(deps): compare equivalent supplier pin versions

  Accept equivalent PEP 440 spellings in manifest declarations while requiring one exact source and matching lock version.

#### fix: address release and security review findings

  Apply registry deadlines across address attempts and proxy TLS, reject late absence evidence, and normalize the public PyPI origin before transport selection.

  Recheck source policy absence and Python promotion coverage, preserve tag preview recovery options, and improve Cargo cache diagnostics. Clarify Gitleaks scan
  target names identified by CodeQL and put supplier setup in the README.

#### fix: complete registry and Gitleaks review follow-ups

  Bound DNS wait time with a capped set of native resolver workers and cover build-only declarations when selecting a promotion candidate.

  Run the working scanner from its snapshot and retain native TOML policies with their local extension closure. Document the separate PyPI verification step and
  validate anchored paths with the pinned scanner.

#### fix(security): reject ambient Gitleaks ignores

  Fail closed when Gitleaks could load an ambient ignore file. Describe matched locations without implying equal detected bytes, and identify invalid reports
  without exposing their contents. Run the native fixture with isolated Git configuration.

#### fix: bind review inputs and diagnostics to captured paths

  Select supplier versions from the observed manifest bytes, name invalid Gitleaks configs and extensions without printing their contents, and isolate tag
  fixtures from global Git settings.

#### fix: finish timeout and recovery review checks

  Reset the registry socket timeout after TLS and before the request write. Preserve explicit checkout and policy paths in tag retries. Reject scanner reports
  whose rendered bytes would exceed the reader limit.

#### fix(deps): honor Python markers in supplier selection

#### fix(security): retain only completed Gitleaks reports

#### fix: close scanner, registry, and dependency review findings

#### fix: preserve scan failures and workspace Python support

#### fix(security): verify complete exception scan inputs

### Fixed

- Preserve squash details and link closed issues [#263](https://github.com/acgetchell/research-repo-tools/pull/263)
  [`f913d83`](https://github.com/acgetchell/research-repo-tools/commit/f913d83c9f126c1128b50e29b3c65e463eb288ba)

#### fix(changelog): preserve squash details and link closed issues

  Render full squash bodies and link explicit issue closures from the original commits in current and archived releases. Preserve distinct entries with repeated
  titles and validate Markdown links across the complete output before writing.

  Regenerate the project history with the shared rules and use the same 160-column limit in the editor.

#### fix(changelog): retain nested details and resolve escaped archive links

  Keep child subsections attached to repeated titles and recognize generated commit links across wrapped title lines. Validate escaped relative links against
  the existing target when planning new archives.

#### fix(changelog): preserve heading targets and wrapped issue notes

  Retain navigable numbered headings when release notes contain local fragment links. Recognize closing annotations whose first link wraps and reject
  conflicting link destinations on regeneration.

#### fix(changelog): retain subsection prose after link definitions

  Keep body reference definitions and subsequent prose in their generated list item while retaining document-level definitions outside the final item.

#### fix(changelog): decode escaped fragment delimiters before checking paths

  Resolve Markdown escapes before separating the path from its fragment or query. Keep percent-encoded delimiters in filenames and exercise both forms with real
  archive validation.

#### fix(changelog): preserve fenced issue examples and formatted heading targets

  Protect closing directives during commit parsing and distinguish literal examples during Markdown normalization. Use parsed inline heading text to preserve
  navigation, and recognize existing issue notes after blank separators.

#### fix(changelog): retain literal titles and nested archive links

  Preserve Unicode and marker-like subject text when reading issue references. Use CommonMark block boundaries to rebase nested list links while keeping code
  examples intact.

#### fix(changelog): resolve character references in archived links

  Use CommonMark destination decoding for both punctuation escapes and character references before checking archive targets. Cover named and numeric ampersands
  during generation and regeneration.

#### fix(changelog): restore archived squash details and preserve custom issue notes

  Compare title-only archives against the same captured Git history before restoring missing details. Preserve custom closing directives and separate commit
  entries from preceding detail lists.

#### fix(changelog): preserve literal issue examples and linked headings

  Recognize multiline code when collecting and rendering closing directives. Retain heading targets reached by local Markdown links, including path-qualified
  references.

#### fix(changelog): match archived closing directives before migration

  Verify the original archived directive against the prior rendering before replacing it with a link. Reject a changed issue number or edited release text.

#### fix(changelog): remove only directives covered by generated issue links

  Use the original commit to match every target in a closing directive before removing its raw text. Keep custom templates, literal examples and unmatched
  references intact.

#### fix(changelog): attach issue links to their original entries

  Annotate commit entries before their subsections are formatted. Reconstruct retained releases with the notes they already contain, resolve reference-style
  heading labels, and preserve literal indented fence examples during generation and extraction.

#### fix(changelog): preserve authored issue paragraphs and Markdown targets

  Keep linked prose when adding an independent closing note. Count rendered headings when preserving fragment links and keep literal code indented under
  repeated subsections.

#### fix(changelog): retain paragraph breaks and link community repositories

  Preserve paragraph boundaries when removing linked directives, and recognize GitHub repository names such as .github in issue references and shared templates.

#### fix(changelog): keep issue examples in preformatted HTML literal

  Distinguish issue directives in prose from code rendered by Markdown or HTML before adding a closing link.

#### fix(changelog): keep cited commits and code examples in their subsections

  Preserve the displayed indentation of literal examples when a list moves. Keep commit citations in the authored detail so repeated normalization lists only
  genuine entries in the pull request summary.

#### fix(changelog): retain archive heading targets and indented code

  Number repeated headings within each generated document so links from the root or an archive reach the intended subsection. Preserve literal code when nesting
  repeated subsections.

## [0.3.0] - 2026-11-19

### Merged Pull Requests

- Harden release evidence and tooling edge cases [#257](https://github.com/acgetchell/research-repo-tools/pull/257)
- Recover release drafts and reuse benchmark preparation [#256](https://github.com/acgetchell/research-repo-tools/pull/256)

### Fixed

- Make unpublished candidate replacement resumable
  [`8a3c04c`](https://github.com/acgetchell/research-repo-tools/commit/8a3c04ca2c02b4755442d43fafee3cff4cb82570)

  - Forward `--force` through the maintainer and consumer `just tag` recipes so validation runs before the local tag is replaced.
  - Record tag and draft identities so recovery can resume after local tag replacement, draft deletion, or the guarded tag push.
  - Clarify when the replacement push starts draft preparation and when to resume publication.
  - Update locked click-option-group to 0.5.10 and python-multipart to 0.0.34.

- Recover release drafts and reuse benchmark preparation [#256](https://github.com/acgetchell/research-repo-tools/pull/256)
  [`c8ee092`](https://github.com/acgetchell/research-repo-tools/commit/c8ee092deba9d9efff15bcec87c2d11e65216e84)
  Closes [#254](https://github.com/acgetchell/research-repo-tools/issues/254), [#255](https://github.com/acgetchell/research-repo-tools/issues/255).

  - Wait for the captured GitHub draft to become visible without creating a
    second draft. Report exhausted registry retries with recovery guidance
    that preserves the original dependency pins and CI attempt.
  - Add `release visibility` to verify an immutable GitHub release, its
    required assets, and the exact registry version from outside a checkout.
  - Reuse verified benchmark exports and executables within an opt-in
    storage budget while preserving preflight checks and completed pairs.
  - Update the development uv pin to 0.13.9.

- Harden release evidence and tooling edge cases [#257](https://github.com/acgetchell/research-repo-tools/pull/257)
  [`ee5264d`](https://github.com/acgetchell/research-repo-tools/commit/ee5264dd4e1c1192e9b56ec58ab245ad8ab9ae7b)

#### fix: harden release evidence and tooling edge cases

- Reject aliased Cargo archive members and overlapping file and directory paths.
- Summarize command timings at nanosecond precision.
- Separate CI environment assignments and honor Python source encodings in the newline check.
- Document the published tooling pin and the v0.3.0 command and recovery contracts.
- Refresh the locked dependencies.

#### fix: bound archive member path depth

  Reject archive member paths over 128 components before building ancestor spellings for portable path checks.

## Archives

Older releases are archived by minor series:

- [0.2.x](docs/archives/changelog/0.2.md)
- [0.1.x](docs/archives/changelog/0.1.md)

[0.3.8]: https://github.com/acgetchell/research-repo-tools/compare/v0.3.7...v0.3.8
[0.3.7]: https://github.com/acgetchell/research-repo-tools/compare/v0.3.6...v0.3.7
[0.3.6]: https://github.com/acgetchell/research-repo-tools/compare/v0.3.5...v0.3.6
[0.3.5]: https://github.com/acgetchell/research-repo-tools/compare/v0.3.4...v0.3.5
[0.3.4]: https://github.com/acgetchell/research-repo-tools/compare/v0.3.3...v0.3.4
[0.3.3]: https://github.com/acgetchell/research-repo-tools/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/acgetchell/research-repo-tools/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/acgetchell/research-repo-tools/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/acgetchell/research-repo-tools/compare/v0.2.9...v0.3.0
