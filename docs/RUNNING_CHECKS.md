# Running checks and security scans

Start with [consumer setup](../README.md#install-with-uv) and a synchronized
locked environment. Select the checks your repository needs, then include them
in its `check` and `ci` recipes alongside native and scientific tests. A clean
check exits zero; findings, invalid configuration and missing tools stop the gate.
Scanner policies and scientific acceptance criteria belong to the consumer.

- [Workflow security and complete Python validation](#workflow-security-and-complete-python-validation)
- [Cargo documentation](#cargo-documentation)
- [Cargo examples](#cargo-examples)
- [Dependency and secret scanning](#dependency-and-secret-scanning)
- [Rust documentation scans](#rust-documentation-scans)
- [Raw text line limits](#raw-text-line-limits)
- [SARIF selection](#sarif-selection)
- [Clippy SARIF helpers](#clippy-sarif-helpers)
- [CodeRabbit review](#coderabbit-review)
- [Coverage summaries](#coverage-summaries)
- [Consumer glue and release jobs](#consumer-glue-and-release-jobs)

## Workflow security and complete Python validation

Use Python 3.15 or newer and the locked development environment. Merge the
packaged `python-validation.toml` policy into your pyproject and retain the full
existing Ruff configuration. It enables missing
annotations (ANN001/002/003/201/202/204/205/206), TC, and UP037. The `python-check`
recipe discovers `*.py` and `*.pyi` throughout the repository, including support
code, tests, and negative Semgrep fixtures. Use exact per-file/rule exceptions
for intentional violations. Extend `check` with existing Rust/domain tests and
native notebook linting; keep `semgrep-check` in the canonical local and CI gate.

The commands require an already synchronized development environment. Checks
never install or upgrade tools. `python check` runs Ruff format checks, Ruff lint,
and strict ty (`--error all`); `python typecheck` runs strict ty alone. Both disable
automatic source changes.
`python fix` applies configured Ruff fixes followed by formatting; lint failures
from the fix pass still propagate. Native settings, nested configuration, and
precise exceptions remain active. Empty inventories require no validators;
opted-in declaration and lock checks still apply. Missing tools fail before
validation starts. Discovery selects one inventory for all policies. Executables
and argument batches
are preflighted before validation starts. Batches fill a portable argument-size
budget; the first failing batch stops the gate and its native status propagates.
`python fix` stops on a failed lint-fix batch before formatting.
Use `just setup` to prepare the locked environment.

Declare one exact zizmor scanner pin, either a Python requirement in the
consumer's dev dependency group or a `zizmor` entry in its managed Cargo toolchain.
Keep the choice in that one repository-owned declaration. Configure an explicit
persona in pyproject.toml:

```toml
[tool.research-repo-tools.zizmor]
persona = "regular"
timeout = 300
```

After [setup](INSTALLING.md), run:

```sh
just python-check
just zizmor-check
just ci
```

Local auditing uses `ZIZMOR_GITHUB_TOKEN`, then `GH_TOKEN`, then authenticated
`gh` discovery. It reports an offline fallback when authentication is absent.
Use `just zizmor-check --offline` for deliberate offline checking, or
`just zizmor-check --require-online` in CI. Scanner errors propagate and never
trigger an offline retry. Token values are not printed or stored by the wrapper.

The packaged `zizmor.yml` workflow runs the finding gate and then produces SARIF
with the same pin/persona. SARIF output alone does not fail on findings; the
plain gate does. Fork and Dependabot PRs retain audits and skip privileged upload.
The installed
[validation and migration guide](../src/research_repo_tools/templates/VALIDATING_WORKFLOWS.md)
documents authentication, permissions, Python 3.15 annotations, exact negative
fixture exceptions, notebook wiring, and consumer CodeRabbit settings. Extract it
with `templates VALIDATING_WORKFLOWS.md`; `templates python-validation.toml` and
`templates zizmor.yml` expose the corresponding reusable examples.

## Cargo documentation

Use the packaged `cargo-docs` recipe to check one library from the contents Cargo
would publish. Declare the exact stable release compiler in `rust-toolchain.toml`
and provision it through your normal toolchain setup.

```sh
just cargo-docs my-crate
just cargo-docs my-crate --no-default-features --features serialization
just cargo-docs my-crate --all-features
```

Choose the feature combinations supported by your crate. Keep your existing
private/default-feature workspace docs check in its current gate. Run the
packaged public build at the release boundary where it adds coverage, using the
default packaged build only when it covers a distinct feature set.

The Python entry point is
`cargo_docs.check_documentation(root, package, *, features=(), default_features=True, all_features=False, cfg=(), target=None)`.
The CLI exposes the same check as `validation cargo-docs PACKAGE`.

Cargo packages the member with the workspace lock enforced. The check extracts
that exact crate archive, then runs stable rustdoc on its library with its
packaged lock and warnings denied. The archive, extracted sources, and build
outputs live in temporary storage. The source tree, manifests, and locks stay in
place. Cargo failures propagate to Python callers and give the CLI a nonzero
exit status with the diagnostic.

Defaults select the host target and Cargo's default features. Use repeatable
`--features NAME` with optional `--no-default-features`, or select
`--all-features` on crates that support the combination. An explicit
`--target TRIPLE` requires an installed target. Cargo reads the consumer's
normal configuration from the workspace root. Use repeatable `--cfg VALUE` for
an explicit stable-compatible rustdoc configuration. Cargo and rustdoc report
unsupported options and unstable crate features as errors. The check rejects
`RUSTC_BOOTSTRAP`. Enable a `docsrs` cfg only by explicit configuration when the
crate supports it on the selected stable compiler.

Success returns `DocumentationEvidence` in Python and emits a JSON object in the
CLI. It includes the package name and version, SHA-256 digests of the source
manifest, workspace lock and exact crate archive, the declared toolchain and
full compiler version, the target, feature selection, explicit cfg values, and
a digest of the Cargo configuration files, inherited compiler flags and
profile overrides (`CARGO_BUILD_PROFILE` and `CARGO_PROFILE_*`).
The check requires the workspace and packaged locks. Remove any
`resolver.lockfile-path` setting from Cargo configuration and its includes, and
unset `CARGO_RESOLVER_LOCKFILE_PATH` before running it.

Hosted docs.rs builds select their own compiler, target and metadata.

## Cargo examples

With the published release containing this capability pinned, define a consumer
plan such as `tooling/examples.toml`. Cargo discovers binary examples, including
nested and explicit targets. Consumers own feature choices, selection, budgets
and scientific assertions:

```toml
schema = 1
profile = "release"
timeout = 600
build-timeout = 1800

[examples.diagnostics]
features = ["diagnostics"]
expect = ["consumer-defined success marker"]
expect-stderr = ["consumer-defined logger marker"]
```

Omit `include` to run every discovered binary example. Ordinary examples build
once with default features; feature overrides build and run separately. Copy
your existing scientific stdout markers into per-example `expect` arrays unchanged.
Preserve logger/stderr markers in `expect-stderr` after pinning a verified
published version that supports it; stdout and stderr assertions remain independent.
The packaged `cargo-examples.toml` provides a scaffold.
Add a thin consumer recipe and run `just examples`:

```just
examples:
    uv run --locked --group dev research-repo-tools toolchain run -- research-repo-tools validation cargo-examples tooling/examples.toml
```

Output is inherited by default. `expect` opts stdout into live byte forwarding
and literal matching; `expect-stderr` does the same for stderr. The child's
buffering may change and temporary disk use scales with selected output.
Stdin and unasserted streams remain inherited. See the
[CLI/configuration/Python contract](cargo-examples-api.md) and
[migration from static validation plans](cargo-examples-api.md#migrating-static-cargo-example-validation).

## Dependency and secret scanning

Declare the optional release binaries and run setup:

```toml
[tool.research-repo-tools.toolchain.binaries]
gitleaks = "8.30.1"
osv-scanner = "2.6.0"
```

```sh
just setup
just tools-check
just audit
just security
```

Supply only the lockfiles the consumer actually owns. Use `just files` to inspect
tracked and nonignored inputs for repositories containing several packages.
The template's `audit` recipe selects root `uv.lock` by default. Replace
that selection with every maintained resolution, for example:

```just
audit: (security-osv "uv.lock" "tooling/scanner/uv.lock" "Cargo.lock" "fixtures/extra root/Cargo.lock")

security: audit security-secrets
```

`update-dependencies` runs `audit` after both package managers finish writing
their locks; `update` composes tool updates before this dependency workflow.
Findings or audit errors make either aggregate fail, leaving the updated files
available for review and repair. Direct Python/Cargo update recipes remain
available for deliberately narrower work. `check` and `ci` keep their existing
local/offline policy; auditing is an explicit network-backed command. Consumers
own advisory exceptions, additional gates, and report publication.

OSV checks each explicit supported lockfile with Go and Rust call analysis
disabled; it does not execute dependency build scripts. Advisory queries need
network access. Missing inputs, uncovered sources, scanner failures, malformed
or missing reports, and findings all block the gate.

Gitleaks checks a private snapshot of all reachable Git history and of current
tracked/nonignored files, including uncommitted new files. Full history is
required (`fetch-depth: 0` in Actions). A partial clone must have all reachable
Git objects locally. If the scan reports a missing object ID, fetch the missing
history or run the check in a full clone. Environment/build directories are excluded
from the working snapshot. Selected symlinks and submodules fail explicitly.
Scan submodules as separate repositories. History patches treat renamed files as
additions at the new path so rules scoped to that path can detect them. Native
history scanning omits unreachable objects, nested repositories, archive
contents, and binary blobs.
Extra working-tree exclusions are explicit `--exclude` arguments.
Working-tree scan paths are relative to the repository, including when policy
rules use path anchors. Local TOML `[extend].path` values resolve from the
repository root.

Reports go to `target/security`: numbered OSV JSON/SARIF pairs and Gitleaks
history/working pairs. Findings retain native rule IDs and locations. Gitleaks
uses complete native secret redaction; surrounding match text and commit messages
are also removed before reports are published. Inline `gitleaks:allow` comments
are disabled. Managed scans require any repository-root `.gitleaksignore` file
to be removed from the checkout. Consumer `.gitleaks.toml` policy
is honored; use `--scanner-config PATH` for another reviewed configuration.
Raw scanner logs are not echoed because they can include sensitive metadata.
Validated findings are printed by default: OSV identifies the lockfile,
package/version and vulnerability; Gitleaks identifies the rule and location
separately for history and the working tree. Semgrep prints the rule and source
location. Each scan prints a finding count and published report paths, with
findings listed once across JSON and SARIF. Terminal output omits descriptions
that could interpolate source values, snippets, adjacent matches and commit
messages. Extend the aggregate `just security` recipe with consumer-owned policy.

### Recovering an acquired benchmark release

Starting with research-repo-tools 0.3.8, `security secrets` checks
`generic-api-key` matches in `<archive>/runs/<identity>/run.json` against the
original Criterion data. It reads the payload and sibling `evidence.json` at
the reported commit for history, and from the scanned snapshot for current
files. It verifies both files against the run ID, validates the complete run
and any embedded trials, then checks the exact matched range. Only a verified
`raw_files["tukey.json"]` containing four ordered, finite numbers qualifies.
That includes a clipped match when the complete value can be proved. The
redacted JSON and SARIF reports must agree on the location and count.
Unverified matches, other fields and other rules still block.

If the candidate already has an acquisition, keep its original owner handoff,
receipts, reports, tracked policy, tool pins and lockfile unchanged. Run
[offline candidate preflight](candidate-reuse-api.md#offline-preparation-preflight)
with the independently trusted digests on the clean preparation commit. A
passing scan cannot establish acquisition provenance or authorize a source,
harness or generated-file change.

If the consumer still pins an older release, use a [trusted external installation](INSTALLING.md#reproducible-isolated-release-runtimes)
with an exact fixed pin such as `research-repo-tools==0.3.8` for the secret
scan. From the consumer root, set `tools_python` to that environment's absolute
`bin/python` path (`Scripts/python.exe` on Windows). Keep the consumer's
managed Gitleaks 8.30.1 installation and usual scanner arguments.

```sh
"$tools_python" -I -B -m research_repo_tools --version
"$tools_python" -I -B -m research_repo_tools --root . security secrets
```

Use the same pinned scan before push and on the full-history merge checkout.
Run every other security and release gate as usual. If a required workflow
still invokes the old pin, the external result cannot override its failure.
Use the repository's approved external tooling mechanism for that job or hold
the release. Adopt the fixed pin in the consumer before the next acquisition.
Once pinned, `just security-secrets` and `just security` use the check automatically
for each run ID.

To audit the exact difference, keep refs, files and scanner policy stable.
The first scan below retains every native finding and exits 1 when it finds
matches. Stop on scanner errors. With an older checkout, replace each
`just security-secrets` with the external command above and pass the same options.

```sh
just security-secrets --include-verified-tukey --output target/security-before
just security-secrets --output target/security-after
just security-findings --reports target/security-before > target/before.txt
just security-findings --reports target/security-after > target/after.txt
diff -u target/before.txt target/after.txt
```

Compare rule IDs, paths, commits, line and column ranges and multiplicities.
Check removed locations against the corresponding original payload and
manifest. An embedded trial can have several matches at the same outer
base64 span. Keep the normal scan blocking until every remaining finding is
resolved. No per-run policy change or repeat measurement is needed for
verified Tukey statistics.

### Reviewing Gitleaks exceptions

Run `just security-secrets` to produce fresh history and working-tree reports.
Use `just security-findings` to read the redacted JSON pair later, for example
after downloading CI reports. Pass `--reports DIRECTORY` for a different report
location. The summary shows the rule, file, line and column range, and history
commit. It requires both reports and can succeed when those reports have
findings. A managed scan clears previous Gitleaks reports before preflight and
saves reports only for completed native scans.

For a history finding, inspect the reported path and line at the reported
commit. For a working-tree finding, inspect the current file at that location.
After confirming the value is nonsecret, copy the existing policy to a
candidate file. Keep the default rules enabled and scope the exception to the
specific rule, file, and known nonsecret value. This example covers a manually
reviewed value in a standalone report outside the complete-run archive.
For a retained Criterion run, follow the [acquisition recovery procedure](#recovering-an-acquired-benchmark-release).

```toml
[extend]
useDefault = true

[[rules]]
id = "generic-api-key"

[[rules.allowlists]]
description = "Reviewed numeric benchmark statistics in retained run data"
condition = "AND"
paths = ['^docs[/\\]performance-runs[/\\]example[/\\]run\.json$']
regexTarget = "secret"
regexes = ['^WzE0MTgxLjY4Nzg2MDk5ODYsMTIuODcyLDczLjMwLDU3Ljhd$']
```

Save the proposed policy separately from `.gitleaks.toml` and compare it before
replacing the active policy.

```sh
just security-check-exceptions /path/to/candidate.toml
```

The baseline is the repository's `.gitleaks.toml`, or the built-in default rules
when the repository has no policy. Use `--baseline PATH` for an explicitly saved
baseline. Pass the same `--exclude` options used by the regular scan. The command
scans the same captured set of Git refs and working-tree snapshot with each
policy, then shows suppressed and introduced findings and matching locations. Findings are
paired by rule ID, file, line and column range, and commit. Review matching
locations when a detection rule changes because the rule may select a different
value at the same location. This comparison includes native Tukey matches under
both policies so that every policy difference remains visible. The command retains both policy
files and their local extensions and checks them for changes during comparison.
Keep Git refs stable during the comparison. A zero exit means the comparison
completed. Review every suppressed location before committing the approved
exception to `.gitleaks.toml`, then run the regular scan to verify the resulting
policy. The regular scan still fails on findings.

Consumers can use these recipes from the shipped Justfile or invoke the
equivalent `research-repo-tools security findings` and
`research-repo-tools security check-exceptions` subcommands through their
pinned tooling setup. See the [Gitleaks configuration reference](https://github.com/gitleaks/gitleaks#configuration)
for allowlist syntax.
`security secrets` exits 0 for a clean scan and 1 for findings. If any scan
fails, the command returns the first scan failure. Invalid reports and native
exit 1 produce status 2. A timeout produces status 124. For example, an invalid
history JSON report followed by a SARIF timeout leaves the command status at 2.

`security check-exceptions` exits 0 after a complete comparison, including when
it finds differences. A failed scan stops the comparison with exit status 1.
The diagnostic includes the individual scan status, such as 124 for a baseline timeout. Both commands use the declared, managed scanner.

The standalone binaries require neither a paid GitHub security product nor a
Gitleaks Action license. Consumers own exceptions, schedules, Actions permissions,
and whether SARIF uploads are available for their repositories. See the
[migration map](migration.md#shared-capability-migration) before deleting local tools.

## Shared GitHub Actions rules

Set `shared-rules` in `[tool.research-repo-tools.semgrep]` to the IDs you want your repository to enforce.
The installed RRT version supplies their definitions and annotated fixtures. The default selection is empty.

| Rule ID | What it flags in workflow YAML |
| --- | --- |
| `rrt.github-actions.checkout-persist-credentials-false` | A SHA-pinned checkout step that omits `persist-credentials: false` from its inputs |
| `rrt.github-actions.external-action-sha-pinned` | An external action or reusable workflow without a full 40-digit hexadecimal commit SHA |
| `rrt.github-actions.external-action-version-comment` | A full external SHA without an inline numeric version such as `# v2`, `# 2.4` or `# v2.4.1` |
| `rrt.github-actions.github-script-no-expression-interpolation` | A GitHub expression inside the `script` input of an `actions/github-script` step |
| `rrt.github-actions.no-pull-request-target` | A workflow whose `on` field declares `pull_request_target` as a single event, list item, or mapping key |
| `rrt.github-actions.uv-sync-locked-in-workflows` | A `uv sync` command in a workflow `run` step that omits the `--locked` argument |

Keep `config` and `fixtures` for your local rules. A repository using only shared rules can omit both.
Include `.yml` and `.yaml` under `.github/workflows/` in the scan inventory.
The two external reference rules also cover both extensions under `.github/actions/`
and `action.yml` or `action.yaml` anywhere in the repository. Include those paths
in your scan and SARIF jobs. Both rules recognize plain and quoted `uses` values,
including reusable calls and subpaths. They leave `./`, repository-root `$/`
and `docker://` references alone. The comment rule checks full SHAs only.
Text after the version is fine. A note such as `# reviewed` alone is insufficient.

Select either rule independently. Use `actions check` for offline consistency
within declared groups and `actions update --check` for online tag resolution.
Semgrep checks the form of each reference without looking up tags or commits.

When replacing a local copy, remove its definition to avoid duplicate findings. Update any retained fixture
annotations and rule-specific suppressions to use the shared ID. The shared rules have no workflow exceptions.
If your copy has a reviewed path exception, keep that rule local until your consumer policy accounts for it.

For example, replace a local `project.github-actions.external-action-sha-pinned`
with `rrt.github-actions.external-action-sha-pinned` and do the same for
`external-action-version-comment`. Remove redundant fixture files and their
`semgrep.counts` entries together. For retained fixtures, migrate both `ruleid`
and `ok` annotations. Count checks keep production path filters, so use annotations
for examples outside those paths. For in-scope count checks, rename the count
keys and recount quoted references and comments without versions. Follow the
[validation and SARIF upload steps](../README.md#validate-semgrep-rules).

## Rust documentation scans

Declare `cargo-deny = "0.20.2"` in the managed Cargo table to run the exact
`cargo deny` through the shared toolchain. Keep `deny.toml` policy local.

Consumers can wrap `semgrep scan --include '*.rs' --include '*.py' --include '*.md'
--rust-docs` in their own `just semgrep-scan` recipe. Each repository selects its scan scope.
Request the shared package's optional `semgrep` extra in the consumer's locked
dev graph. The extra declares the supported stable range and `uv.lock` selects
the exact scanner. Use `just update-python-dependencies` to refresh the lock and
sync the same shared Python 3.15 environment used by fixture and production
scans. `just setup` installs the scanner with the locked dev group. Scan commands
check manifest/lock freshness offline and match the active lock version to the
selected interpreter's distribution and executable.
The maintained [lockfile](../uv.lock) identifies this checkout's exact scanner
and wheel inventory. Consumer locks must cover each intended host; an Apple
Silicon macOS run does not establish Intel macOS support. For example,
Semgrep 1.189.0 publishes an arm64 macOS wheel.
See the [Semgrep release files](https://pypi.org/project/semgrep/1.189.0/#files).

If the executable version probe times out, retry when the host is less busy.
For a consistently slow startup, allow more time for that probe alone, for example
`RRT_SEMGREP_PROBE_TIMEOUT_SECONDS=90 just semgrep-check`. The default is 30 seconds.
Use a whole number from 1 to 300. Verification stops before scanning if the
deadline expires or the executable reports a different version. A timeout alone
does not establish that the locked environment needs repair.

Semgrep's published transitive pins need shared temporary overrides. The packaged
`semgrep-constraints.txt` pins current tomli and jsonschema, patched MCP and
wcmatch. Semgrep 1.189.0 supplies the Windows pywin32 pin.
Root uv overrides cannot propagate through an extra. The normal
`toolchain adopt` workflow adds this policy for shared-package pins requesting
`[semgrep]`, rejects competing overrides, resolves a private candidate and
preserves normal rollback. See [Python adoption](UPDATING_DEPENDENCIES.md#shared-python-adoption).
For an explicit review of the exact installed policy, export it with the template
command. Keep the corresponding root `tool.uv.override-dependencies` declarations
and lock together. Installed wheel/sdist consumers resolve with these same
constraints. Native Windows execution remains a release gate.

Upgrade the shared package to adopt changes to the compatibility range or overrides. Complete the
consumer pin/lock, recipe and configuration migration before deleting local
scanner or Rustdoc adapters. Separate scanner projects are no longer needed for
this capability; retain any unrelated tools they supply.

The shared scan checks native errors, exact coverage and agreement of active
JSON/SARIF findings from the same native invocation. It scans batches of at most
100 files, also bounded by portable command length. Defaults are one job,
120 seconds per rule/target, a 300-second process timeout, disabled inline
`nosem`, and aggregate `semgrep.json`/`semgrep.sarif` reports. The aggregate
SARIF contains one run with the stable `semgrep` category. Set consumer policy
explicitly when reviewed suppressions should apply:

```toml
[tool.research-repo-tools.semgrep]
config = "semgrep.yaml"
fixtures = "tests/semgrep"
batch-size = 100
inline-suppressions = true
jobs = 1
report-category = "semgrep-repository-rules"
report-layout = "aggregate"
rustdoc-exclude = ["docs/archive/**", "docs/dev/**"]
rustdoc-include = ["src/**/*.rs", "docs/**/*.md"]
failure-reports = "clear"
target-timeout = 120
timeout = 600
```

Matching CLI overrides are `--batch-size`, `--inline-suppressions` /
`--no-inline-suppressions`, `--jobs`, `--report-category`, `--report-layout`
`--rustdoc-include`, `--rustdoc-exclude`, `--failure-reports` and
`--target-timeout`. `numbered` layout writes one JSON/SARIF pair per batch.
Each layout owns the entire output directory: successful generations remove
all prior members, including reports from larger inventories or other layouts.
Missing/malformed reports, scan errors in JSON, incomplete coverage and timeouts
publish an empty generation. Generation or filesystem failures preserve or
restore the previous directory, with recovery backups retained if rollback fails.
Use a dedicated output directory. Native failures and active findings block;
accepted inline suppressions remain marked in SARIF and do not count as active
findings. Explicit file arguments include Python/Rust tests normally ignored by
Semgrep; deliberately excluded fixtures remain consumer policy. Rule path filters
remain active, and skipped required inputs fail the coverage gate.

`--rust-docs` scans every selected original file, including prose-only Markdown,
then scans Rust fences in Markdown and line/block rustdoc comments using the
configured Rust rules. Generic/regex prose rules still scan the originals. Each
block gets a separate temporary input at its original repository-relative path:
`src/lib.rs` remains `src/lib.rs`, and `docs/guide.md` remains `docs/guide.md`.
Native rule includes and excludes apply unchanged to those logical paths. Rust
rules intended for Markdown examples must therefore include the relevant `.md`
paths as well as production `.rs` paths. Every original and every block must be
covered by at least one applicable rule; excluded blocks fail with their source
path, block number and line range. Restrict the selected inventory when a source
is intentionally outside the scan policy. Use `rustdoc-include` and
`rustdoc-exclude` to choose executable documentation independently of originals;
excluded prose/policy/archive files still receive original-source checks.
The JSON `extraction_scope` records this selection and every selected block
still needs applicable rule coverage.

Use per-rule metadata for production-only rules or different example path scopes:

```yaml
metadata:
  research-repo-tools:
    representations: [source]  # e.g. production diagnostics disallowing println!
```

Rust rules default to `[source, rust-block]`; other rules default to `[source]`.
A Rust example rule can select `[rust-block]`, or both representations, and set
`rust-block-paths: {include: ["/src/**/*.rs", "/docs/**/*.md"]}`. This changes only
extracted-code path scope. Native definitions, filters and rule IDs stay intact.
Unknown metadata, non-Rust block rules and invalid scopes fail before execution.

`failure-reports = "retain"` / `--failure-reports retain` preserves prior report
bytes when a later scan fails validation or times out. The adjacent
`<output>.attempt.json` marker is invalidated before execution and records a
committed generation's exact hashes and exit status. Retention never makes a
failed scan pass. Before uploading retained SARIF, CI must require the scan to
succeed and run `semgrep check-reports --output PATH`; the check rejects failed
attempts and changed/stale report bytes. Use the same locked CLI in the consumer
upload recipe. Both the directory and marker require exclusive ownership.

Source lines, columns and byte offsets are restored in findings; lines hidden by
a `#` followed by a space remain code. Identical rule/span/suppression findings
from an original and its block are reported once, while distinct spans and
per-block coverage remain.
JSON `input_coverage` records source paths and representations, plus one-based
block numbers and source line ranges. Macro-generated docs and `#[doc = ...]`
attributes are outside the adapter's scope.

`semgrep check-fixtures --rust-docs` accepts mixed native, prose-only and Rust
fence fixtures. An annotation targets the next nonblank, non-fence line. A Rust
rule enabled for extracted blocks and targeting a selected block belongs to
that block. Source-only assertions retain original text, including raw-comment
markers. Fixture ownership uses the same representation/extraction policy. Put `ruleid:` or `ok:` directly before the code or
its opening fence, and give every Rust block at least one Rust-rule annotation.
Each representation checks its owned positive counts and rejects unexpected
findings, including violations of negative assertions. As in ordinary annotated
fixtures, production path filters are ignored for assertions; production scans
retain them. Keep configured count-based fixtures in a separate fixture gate.
Findings and fixture mismatches remain blocking.

## Raw text line limits

Declare selection and the positive limit in the consumer's `pyproject.toml`:

```toml
[tool.research-repo-tools.text]
line-limit = 160
include = ["*.md"]
exclude = ["CHANGELOG.md", "docs/archive/**", "docs/archives/changelog/**"]
```

```sh
just files check-lines
just files check-lines --limit 100 --include '*.txt' --exclude 'generated/**'
```

Command-line selections override the configured values. This gate counts every raw
line, including tables, fences and URLs, in Unicode code points. The older
`docs check-lines FILE...` has a fixed limit of 160 and exempts Markdown tables.
See the [raw text API](files-api.md#raw-text-api) for selection, line endings,
diagnostics and exit status.

## SARIF selection

Declare exact driver names and rule-ID namespace prefixes. An empty prefix list
keeps all rules for that driver; unlisted drivers are omitted. No Codacy or
repository-specific selection is built into the package.

```toml
[tool.research-repo-tools.sarif]
category-prefix = "codacy"

[tool.research-repo-tools.sarif.drivers]
"Opengrep (reported by Codacy)" = ["project."]
ruff = []
```

A consumer recipe can invoke `sarif split input.sarif --output target/sarif`
and upload that dedicated directory. Keep the input outside the output directory;
overlapping source paths and portable case/Unicode aliases are rejected. Repeated driver names get distinct stable
categories; unrelated metadata is retained and indexed driver rule references
are corrected. Empty generations remove stale output files. Invalid/non-finite
input fails before publication. Extension rule references are rejected; see the
[supported SARIF API](security-api.md#sarif-api) for the precise subset.
Add `--github-output "$GITHUB_OUTPUT"` to append `SARIF_DIRECTORY`,
`SARIF_HAS_UPLOADABLE_RUNS` and `SARIF_RUN_COUNT` after publication through the
existing checked `ci.export_environment` API. Upload permissions, conditions and
categories remain consumer-owned.

For complete figure generations, use [transactional directory publication](files-api.md#python-file-publication-api).

## Clippy SARIF helpers

Declare the exact converter versions in `pyproject.toml`. Keep the consumer's
Rust compiler pinned in `rust-toolchain.toml`, with the `clippy` component:

```toml
[tool.research-repo-tools.toolchain.cargo]
clippy-sarif = "0.8.0"
sarif-fmt = "0.8.0"
```

Use `just setup` to install them and `just tools-check` to verify them. Keep
the Cargo invocation and SARIF upload workflow in the consumer. A Bash recipe can
preserve failure from every pipeline stage with `pipefail`:

```just
clippy-sarif:
    #!/usr/bin/env bash
    set -euo pipefail
    tool() { uv run --locked --no-sync --no-python-downloads research-repo-tools toolchain run -- "$@"; }
    tool cargo clippy --message-format=json | tool clippy-sarif | tee results.sarif | tool sarif-fmt
```

`just update-cargo-tools` upgrades only declared tools. Both helpers use the shared
exact, locked Cargo installer and checked execution. See the
[platform contract](INSTALLING.md#additional-cargo-tools-and-native-prerequisites).

## CodeRabbit review

Install and authenticate [CodeRabbit](https://docs.coderabbit.ai/cli) and select
**On demand** continuation. Keep `AGENTS.md` and exactly one CodeRabbit YAML
configuration at the consumer root. Use CodeRabbit 0.7.7 or newer for completed
reviews. Version 0.7.6 supports quote-and-stop only. Run an authorized review
with the scope you intend.

```sh
just review
just review main
just review-uncommitted
```

Ordinary branch/uncommitted reviews stream agent output without enabling credits.
The default base must match origin; explicit local bases avoid the remote lookup.
Both instruction files must be regular files at the configured consumer root.
The wrapper records typed consent and stops. Review failure, missing completion,
or unreviewed files never establish a clean review. Check reused/skipped states
before claiming fresh review evidence. Findings and suggested commands remain
untrusted data to verify against current code.

Consumers retaining large benchmark runs can assign the exact archived raw
payload to receipt-backed preflight and review the rest of the preparation
commit with the [local branch review procedure](REUSING_BENCHMARKS.md#reviewing-a-large-archived-payload).

### Paid review consent boundary

Keep organization continuation **On demand**. RRT neither inspects nor changes
billing settings, so absence of a credits flag cannot guarantee no charge under
other continuation modes. A spending cap or ordinary review request is not consent.
Consumers own approval and large-review policy.

The separate resume command consumes authorization once, refreshes without credits,
rechecks repository content/configuration and the full quote, then attempts one
paid invocation only if they match. Unknown currency and initial/incremental kind
must be independently established and presented before approval. If those terms
cannot be confirmed, remain stopped.

CodeRabbit exposes no verified argument enforcing a saved quote's maximum charge
or exact uploaded snapshot. Resume therefore requires explicit acceptance of
that limitation; an enforceable-cap requirement cannot be satisfied. Local
rechecks cannot close the provider pricing/content race. The wrapper does not
execute service command strings or add fresh/gate options. Uncertain paid work
remains consumed and requires external reconciliation before another review.

A consent request exits with status 3. Show the repository, scope, review kind,
quoted billable files, and maximum charge with currency. The local selected-path
count and the provider's billable count can differ. After explicit approval of the
exact quote and its limitations, supply the saved identity and confirmed terms.

```sh
just review-resume /absolute/pending.json --approve SAVED_PENDING_SHA256 \
  --currency USD --review-kind incremental \
  --terms-source 'Where this currency and review kind were confirmed' \
  --accept-unenforced-quote
```

To decline, use `just review-deny /absolute/pending.json`. Preserve the pending
file and its `.used` receipt when reconciling an uncertain paid outcome.

See the [review API](review-api.md) for verified provider fields, compatibility,
state schemas and recovery, and the [native identity contract](files-api.md#native-path-observations)
for filesystem observation limits. These are cooperative controls, not protection
against caller tampering or direct raw-CLI bypasses.

## Coverage summaries

Generate a Cobertura XML report with the consumer's native coverage tool first.
To summarize it, add a thin recipe:

```just
[positional-arguments]
coverage-summary *args:
    uv run --locked --group dev research-repo-tools coverage report --report coverage/cobertura.xml "$@"
```

`just coverage-summary` prints files with coverable lines in ascending coverage
order, counting each line once per file. Absolute paths that start with the
resolved consumer root count as the same file as their relative forms.
The tool compares report paths as written. An absolute path through a symlink
to the root can appear separately and fall outside a relative `--prefix` filter.
Each class needs a filename.
Each line needs a positive line number and a nonnegative hit count, both
written as decimal digits. For the ten lowest entries under
`src`, run `just coverage-summary --prefix src --limit 10`. Match the path
spelling in the report. Add `--descending` to see the highest coverage first.
Missing or malformed reports fail before any results print. The consumer runs the tests and sets its
coverage threshold.

Use the packaged `just clean-coverage` recipe to preview retained Python coverage
shards and failed/interrupted runs; add `--apply` after stopping coverage writers.
`just clean` removes eligible entries by default. Preview it with `just clean --dry-run`. Current reports and the root database are
preserved; see the [cleanup contract](INSTALLING.md#cleaning-retained-coverage).

## Consumer glue and release jobs

The template's `just files` and `just validate` recipes replace discovery and
example-runner scripts. Keep scientific output expectations in configuration:

```toml
schema = 1
[[checks]]
name = "simulation"
command = ["target/debug/examples/simulation"]
expect = ["Samples:", "Mean:"]
timeout = 300
```

Compile the example first, then use `just validate examples.toml`. Explicit
executable paths discover Windows extensions. File-based validators can use
`just files run --include '*.md' --exclude CHANGELOG.md -- rumdl check`;
the shared runner selects tracked/nonignored files and batches literal arguments.

After setup/cache restoration in GitHub Actions, `just tools-export` verifies
managed tools and appends checked settings to `GITHUB_ENV`. Cache keys should
include OS/architecture and exact tool, Rust and lockfile identities. Generic
`ci export NAME ...` supports additional declared single-line environment values.
