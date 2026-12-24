# Contributing

Clone this repository to develop features or fix bugs in the shared package.
Users install releases from PyPI with uv in their own projects; see
[installation](README.md#install-with-uv).

## Development environment

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) first,
using the version declared in `pyproject.toml`. From this checkout, run the
package setup command. It installs the pinned user-level Just command,
configures PATH, and synchronizes the locked development environment.
Recipes require a POSIX `sh` on PATH; on Windows, expose Git for Windows' `bin`
directory as described in the [toolchain guide](docs/INSTALLING.md).
The Dependabot and release workflow tests also require Bash and [jq](https://jqlang.org/download/)
on PATH. On macOS, the system Bash is sufficient and Homebrew provides jq
(`brew install jq`). On Debian/Ubuntu, install both with `sudo apt-get install bash jq`.
On Windows, use Git for Windows' Bash and install jq with `winget install jqlang.jq`,
then open a new terminal. The Python setup command below does not install these
system executables; missing prerequisites fail the tests with setup guidance.
Rustup must also be on PATH. The root `rust-toolchain.toml` pins the compiler for
the dependency-free Rust fixtures, packaged documentation regressions, and native
setup checks. Install it from this checkout with
`rustup toolchain install --no-self-update` before running `just ci`. Local and
hosted package checks use this same pin on Linux, macOS, and Windows.

```sh
uv run --locked --managed-python research-repo-tools setup
```

Open a new terminal if PATH changed, then use the recipes directly:

```sh
just help
just check
```

No virtual-environment activation is required. The manifest and lockfile own
Python, Ruff, ty, pytest, and the other development dependencies; recipes invoke
uv internally. Run `just setup` again after changing tool declarations.

The installed `python_baseline.DEVELOPMENT_PYTHON` authority selects Python 3.15;
`.python-version` mirrors it and CI reads that file. `project.requires-python`
declares the separate runtime contract, now `>=3.15`: selected CLI/handler modules
use explicit `lazy` import syntax. The standard-library adoption bootstrap can still start on older Python.
The Ruff target and packaged policy select `py315`. Advance these mirrors together
and regenerate the universal lock with uv; keep distribution versions fixed unless
the interpreter requires a dependency change.

## Maintainer commands

These recipes belong to this package's root justfile. Consumer setup and daily
commands start in the [README](README.md#common-workflows), with the full
[consumer command reference](docs/RUNNING_COMMANDS.md#just-recipes) linked there.
Run `just help` or
`just` for the complete lexicographically sorted command list,
including changelog and release recipes.

| Recipe | Purpose |
| --- | --- |
| `just audit` | Audit locked Python dependencies against online vulnerability advisories |
| `just bench-python-workflows [ARGS...]` | Measure prepared source/interpreter pairs and write raw review evidence |
| `just build` | Build the wheel and source distribution |
| `just changelog-setup` | Install the declared external git-cliff version with Cargo |
| `just changelog-test` | Require the declared git-cliff version and test generator contracts |
| `just check` | Check the lock, Justfiles, Python/newline policies, then workflows |
| `just check-dist` | Check isolated installations of existing build artifacts |
| `just check-dist-changelog` | Test real changelog CLI generation from existing wheel and sdist installations |
| `just check-setup` | Exercise real setup on disposable GitHub-hosted runners only |
| `just ci` | Run checks, tests, builds, and installation checks before a PR push |
| `just clean [--dry-run]` | Remove obsolete tools, old coverage and stale review proofs, then prune the shared uv cache. Preview with `--dry-run`. |
| `just clean-coverage [--dry-run \| --apply]` | Preview/remove retained coverage shards and runs; preserve current reports |
| `just coverage [PYTEST_ARGS...]` | Run tests with branch and subprocess coverage and write `coverage/cobertura.xml` |
| `just dependency-source NAME [--apply]` | Preview or apply a configured verified dependency source and native lock |
| `just help` | List recipes and arguments in lexicographic order |
| `just install-check` | Build and check isolated installations |
| `just justfile-check` | Check maintainer and packaged recipes with the pinned Just formatter |
| `just lock-check` | Verify the manifest and lock agree without changing dependencies |
| `just newline-check` | Reject implicit newline translation in Python text-file writes |
| `just performance-prepare CONFIG [ARGS...]` | Capture independent performance source assertions |
| `just performance-readme CONFIG [ARGS...]` | Publish README from retained evidence without acquiring measurements |
| `just performance-release CONFIG [ARGS...]` | Measure a prepared pair and retain/promote its report |
| `just publish-check` | Check the current built wheel and sdist with strict Twine validation; no build or upload |
| `just python-check` | Check formatting, lint, and strict types for the complete Python inventory |
| `just release-assets COMMAND...` | Prepare drafts, retrieve original receipts, verify release targets or explicitly upload attachments |
| `just release-benchmarks TAG [ARGS...]` | Dispatch verification of the configured benchmark attachment |
| `just release-check TAG` | Check final release metadata and generated notes |
| `just release-dependencies` | Verify configured upstream tooling provenance before release work |
| `just release-dependency-builds` | Build selected source dependencies and retain authenticated wheel receipts |
| `just release-draft TAG` | Wait for preparation, then capture or revalidate the draft target and print its path |
| `just release-evidence [ISSUE or COMMAND...]` | Save signed CI evidence locally and to a matching tracker if present, or run a shared evidence command |
| `just release-first TAG DATE` | Prepare a first release after checking stable published history |
| `just release-inspect TAG` | Compare the captured draft and changelog with the staged transfer |
| `just release-notes TAG` | Print reviewed generated release notes |
| `just release-publish TAG [ARGS...]` | Publish the reviewed GitHub draft using its frozen inventory |
| `just release-recover ACTION TAG` | Run one [unpublished-candidate recovery step](docs/RECOVERING_RELEASES.md#replace-an-unpublished-candidate): `record`, `notes`, `tag`, or `push` |
| `just release-registry TAG --expect absent\|present` | Check exact version visibility using the configured package and registry |
| `just release-reuse COMMIT ARGS...` | Save verified PR source-check evidence for an explicit squash release commit |
| `just release-review TAG` | Compare the draft inventory with the accepted files and freeze its digest |
| `just release-runtime COMMAND...` | Resolve, record, install or verify a dedicated isolated runtime |
| `just release-stage [ARGS...]` | Stage or resume the authenticated release on its original draft |
| `just release-status [ARGS...]` | Inspect the retained records for the release commit |
| `just release-upload TAG [ARGS...]` | Request the protected registry deployment or resume its existing run |
| `just release-verify TAG [ARGS...]` | Verify the exact registry version and GitHub Release/assets |
| `just release-version-check` | Check synchronized metadata and complete dated release notes |
| `just review [base]` | Run opt-in CodeRabbit review of branch and local changes |
| `just review-deny PENDING` | Consume a saved quote without a provider invocation |
| `just review-resume PENDING ARGS...` | Attempt one explicitly approved review; the provider does not enforce the quote |
| `just review-uncommitted` | Run opt-in CodeRabbit review of local changes only |
| `just security` | Audit locked Python dependencies and scan history/current files for secrets |
| `just security-check-exceptions CANDIDATE [ARGS...]` | Compare proposed Gitleaks exceptions with the baseline policy |
| `just security-findings [ARGS...]` | Summarize the redacted reports from a completed Gitleaks scan |
| `just security-secrets [ARGS...]` | Run the pinned managed Gitleaks scanner |
| `just setup` | Install user Just and synchronize the declared development environment |
| `just sync` | Synchronize the locked development environment |
| `just tag TAG [--commit SHA] [--force]` | Verify the reviewed commit and print the new local tag and annotation (maintainer only). Use `--force` for [guarded unpublished-candidate recovery](docs/RECOVERING_RELEASES.md#9-replace-the-local-tag). |
| `just tag-preview TAG [--commit SHA] [--force]` | Check the reviewed commit and preview the annotation, including for an unpublished replacement |
| `just templates ARGS...` | Export a packaged configuration or workflow template |
| `just test [PYTEST_ARGS...]` | Run the Python test suite or a selected subset |
| `just tooling-run ARGS...` | Exercise the shared exact-release/GitHub-commit wrapper |
| `just update` | Upgrade tools and Python dependencies, synchronize dev, then audit final locks |
| `just update-dependencies` | Run the Python dependency workflow, then audit the final lock |
| `just update-python-dependencies` | Update exact pins across dependency groups, upgrade the full lock, and synchronize dev |
| `just update-tools` | Upgrade uv without repeating shell/bootstrap configuration |
| `just update-uv [ARGS...]` | Reconcile a package-manager upgrade or upgrade uv through its verified owner. Use `--dry-run` to preview. |
| `just update-version TAG [ARGS...]` | Synchronize release metadata before generating notes |
| `just workflow-check` | Run actionlint and shared zizmor audits with reported authentication policy |

The maintainer justfile also exposes the [shared changelog recipes](docs/RUNNING_COMMANDS.md#just-recipes).

When reviewing GitHub Actions pin updates, reconcile the distributed
`src/research_repo_tools/templates/publish-crates.yml` and `zizmor.yml` templates
with the maintained workflows. `just workflow-check` checks both template workflows.
Root and consumer `just release-check TAG` use the same final metadata/notes contract.

Run focused regressions during development and `just check` before review.
Reserve `just security` and `just ci` for the stable changes before each PR
push or an explicit request.
When pytest fails during `just coverage` or `just ci`, the coverage runner retains
its raw data and a JUnit failure report at `coverage/failed-*/pytest.xml`, then
prints the retained directory after the coverage summary. The command still
fails even when coverage aggregation succeeds. An explicit pytest `--junitxml`
argument overrides the default report path. Successful runs remove their
temporary diagnostics. Interrupting the coverage runner during collection
returns status 130, retains raw worker data, and preserves the previous
coverage database and report.
Collection, usage, and internal pytest errors also preserve the previous report
and retain the failed run directory.
Use `just clean-coverage` to preview old root `.coverage.*` files and retained
`coverage/failed-*` or `coverage/.run-*` directories. Stop coverage writers before
running `just clean-coverage --apply`. The shared implementation preserves the
latest `.coverage` and current reports. To preview all cleanup steps, run
`just clean --dry-run`. Bare `just clean` applies them immediately.
See the [selection and failure contract](docs/INSTALLING.md#cleaning-retained-coverage).

The source tests in `just test` and `just coverage` use four pytest workers with
work stealing by default. Set `RESEARCH_REPO_TOOLS_TEST_WORKERS` to adjust the
worker count, or set it to `0` for serial execution. For example,
`just test tests/cargo_docs -n 0` runs that subset serially.

`just ci` runs fast policy checks, builds and validates wheel and sdist artifacts,
then runs source tests with coverage concurrently with isolated installation
checks. Both branches must pass. Use `just --jobs 1 ci` to serialize them on a
resource-constrained host. Installation checks exercise the console entry
point, public process/file-publication/release-plan/performance/document-publication consumer contracts,
imports, packaged templates, runtime dependencies, and the bundled `just` executable.

For release workflow changes, execute the actual shipped shell blocks and
transitive command arguments against isolated wheel and sdist installations.
Keep CLI dispatch, configuration parsing and orchestration real; substitute
bootstrap/provider transports at their external boundaries. Assert successful
completion, retained input/output identities and supported recovery, including
rejection of unrelated installation, builds or acquisition in inspection/retry
phases. A YAML substring assertion alone does not establish command execution.
Preserve root-relative configuration containment and test invalid arguments;
do not add compatibility paths for incorrect consumer calls.

Shared regressions own representative command contracts. Consumers own their
actual recipes, workflows, configuration and published-package integration.
Record source/package identities, native results and authorized hosted cold/warm
setup and complete-job timings in the owning PR or release/adoption tracker.
Provider fixtures and request counts do not establish hosted duration. Keep
unperformed checks pending and reuse evidence only when its inputs and execution
context still match. See the [consumer adoption checks](docs/PREPARING_DRAFTS.md#consumer-adoption-checks)
for release workflow migration requirements.

Installed public suites also cover complete-directory rollback/recovery, SARIF
selection/indexing, and batched Semgrep policy and paired-report coverage.
Git inspection consumers run from source and both installed formats. Disposable
repositories force stale cached timestamps and a same-size racy edit without
sleeps, and jointly check selected paths, index bytes and staged entries. Keep
their native Linux/macOS/Windows coverage when changing the inspection contract.
The source suite and both installed distributions also run real Semgrep scans
for anchored path filters, mixed Rustdoc/Markdown inputs, fixture assertions and
paired reports. The installed `semgrep` extra defines the supported stable
range and `semgrep-constraints.txt` owns its compatibility overrides. Native
suites verify the exact scanner selected by the synchronized lock under Python
3.15. Installed wheel and sdist checks upgrade an earlier real scanner lock
through the managed updater before running fixture and production scans.
Validate source and installed suites on Linux, macOS and Windows before
releasing changes to the range, overrides or native scan contract. `just security` combines this checkout's Python audit
and shared Gitleaks gate. Consumer templates expose `audit` (OSV) and `security`
(OSV plus Gitleaks); both scanner implementations live in the shared package.
See [Validation](docs/VALIDATING.md) for check coverage and agent restrictions.
New Git-mutating pytest fixtures must depend on `git_mutations_allowed`.
Installed pytest suites must skip those fixtures before setup when
`RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS=1`, including during installation checks.
Hosted CI builds once, then runs source tests, distribution installation checks,
and fresh setup as independent native jobs on all three platforms. Every stage
retrieves the same immutable build artifact. The existing `check (OS)` required
checks aggregate all native stages and fail if any stage fails or is skipped.
Release evidence verifies the individual stage jobs and their required steps,
as well as these aggregate checks. Linux uses `just coverage`; macOS and Windows use
`just test`. CI calls the reusable `codecov.yml` workflow to upload the Linux
report without rerunning tests. The required platform jobs also run `just check-setup`
against the built wheel, installing real tools and updating the disposable
runner user's shell configuration. It also runs the packaged Cargo dependency-update
recipe with pinned cargo-edit, verifies that a tiny crate's requirements and lock
resolution advance, and compiles the result with managed Rust and `--locked`.
The native check also installs both Clippy SARIF helpers and checks conversion and failure propagation.
This check is excluded from local `just ci`. Only Cargo compilation output is
cached between setup runs; interpreter, manager and tool installation homes stay
fresh. The harness exclusively creates a fixed workspace under `RUNNER_TEMP`,
rejects preexisting state, and removes it on exit. Stable paths let Cargo reuse
dependency fingerprints after the empty installation homes are recreated.
Cache keys include the host and the fixture/toolchain declarations; Cargo
fingerprints decide which compiled dependencies can be reused.
Successful main-push runs retain immutable distributions and signed
producer/validation evidence for 30 days. The [release workflows](docs/RELEASING.md)
select that exact commit's complete main-push attempt and attach the same bytes
with original validation and promotion provenance to a draft GitHub Release.
Publishing the GitHub release triggers provenance verification. After it succeeds,
use `just release-upload TAG` to request the approval-gated PyPI upload of those
same distributions without rebuilding or rerunning the native test matrix.

`just check` checks formatting, then lint, then strict types for every tracked and nonignored Python
file using shared selection, including `src`, `scripts`, and `tests`. It also runs
the lock and Justfile checks, newline guard, and locked actionlint and zizmor workflow validators.
Lock, recipe formatting, and Python policies run before network-backed workflow
audits. These component recipes can also be run independently. `just ci`
coalesces the lock check shared by `check` and `build` within that invocation.
The repository's `.gitattributes` keeps Justfiles at LF on every platform so
the formatter sees the same recipe bytes on Windows checkouts.
`just audit` audits locked third-party requirements across dependency groups
and optional extras using the network-backed Python advisory service.

The Python gate selects one complete inventory, resolves each validator once, and
preflights all argument batches before execution. It stops at the first failure;
`ty --error all` promotes configured warnings to errors. Fixing runs lint fixes
before formatting and also stops on failure. Both platforms' argument encodings
bound each batch; files are never split or dropped to meet the limit.
Strict ty also enables optional diagnostics that the earlier gate left disabled.
Keep generic parameters and overrides explicit, and narrow validated dynamic data
at its boundary. Deliberate runtime checks for untyped callers retain narrowly scoped
`redundant-condition-strict` exceptions; do not remove those guards or suppress
the rule across a module. Cleanup flags modified on exception paths also need
precise exceptions when the checker cannot see that control flow.

GitHub repository settings and required checks are documented in
[GitHub setup](docs/CONFIGURING_GITHUB.md); their API payloads live in `.github/settings/`.

## Measuring Python workflows

Use `just bench-python-workflows --help` for prepared source/interpreter pairs.
The harness creates identical nested Unicode/space-containing fixtures, models
only Git's NUL inventory, and invokes native Ruff/ty. It records raw warm trials,
alternating pair order, source hashes, interpreter/tool versions, JIT availability,
LibYAML availability, validator invocations, and untimed resolution-call counts.
It verifies source and harness identities around every worker, records native
validator paths, versions and hashes, and checks the complete fixture selection.
Invalid source directories, import-origin mismatches, input drift, and
incomplete or nonfinite worker measurements stop JSON publication. The output
path must be separate from the measured sources, harness, and executables.
Selection/validation timing excludes installation and imports; help/version timing
includes process startup. Write JSON to a review-evidence location, not to a current
guidance document. Compare before/after within 3.15; cross-version timings are descriptive, not proof
of an interpreter gain. Run timing separately from tests and installation work.
Use `--jit-pair` with an already prepared JIT-capable interpreter to alternate
`PYTHON_JIT=0/1` within the same build. The harness verifies both settings were
honored and adds a warmed selection probe: five untimed calls, then twenty timed
calls per worker. This probe models repeated use in one process; help/version
still measure fresh CLI processes. Keep JIT evidence separate from comparisons
between interpreter builds and from the ordinary development baseline.

Explicit lazy imports defer CLI handlers and selected release/publication
dependencies in `cli`, `performance`, `performance_workflows`, `changelog`,
`release_interfaces`, and `candidate_publication`. Imports used for
exception handling, class construction, registration, or side effects remain eager.
The parser still builds all commands before parsing. Handler dependencies resolve
on first use inside the existing CLI error boundary; public imports, complete
package import smoke checks, and frozen-module modes are exercised by both installed
distributions. No global lazy-import mode or filter is enabled. Application bundlers
must still discover the statically declared dependencies and validate their bundle;
CPython's frozen-module checks do not prove third-party bundler support.

Run `just update` to reconcile a package-manager uv upgrade or upgrade uv through its owner,
then advance the main project's exact dependency-group pins, including build and audit tools, through
this package's `deps update-python --all-projects` command, refresh `uv.lock` within the resulting manifest
constraints, and sync the development environment. Both `just update` and
`just update-dependencies` then run `just audit` against the final lock. Findings
or scanner errors make the update command fail; the audit leaves the updated
manifest and lock available for review. Review those changes, then validate them
with `just ci`. The recipe preserves exact runtime pins in `project.dependencies`.
Ruff, ty, and pytest are pinned
once in the published `python-tools` extra; the maintainer dev group selects that
extra through a self dependency. The aggregate update advances eligible pins
in that extra. Review the resulting versions together and validate them with
`just ci` before publishing the profile. The narrow `deps update-python`
command updates direct dev pins only. See the
[dependency and tool updates](docs/UPDATING_DEPENDENCIES.md#dependency-and-tool-updates) guidance for
declaring and updating independent consumer projects.

## Local package evaluation

For pre-publication checks or debugging across local checkouts, build a wheel:

```sh
just build
```

The build clears `dist/` before writing one wheel and one sdist. Install the
wheel in a disposable consuming project:

```sh
uv add --dev /path/to/research-repo-tools/dist/research_repo_tools-*-py3-none-any.whl
uv run --locked research-repo-tools --help
```

An editable install with `uv add --dev --editable /path/to/research-repo-tools`
also supports local development. For setup evaluation, use the `tooling`
group described in the [toolchain guide](docs/INSTALLING.md). Local wheels and
editable installs are development aids. Consumers can also use a reviewed
exact Git commit through the [development-pin workflow](docs/UPDATING_DEPENDENCIES.md#development-pins-and-release-dependencies).
Release validation requires the selected upstream tooling to be published.

## Generated changelog

This repository uses its own shared changelog implementation and packaged
git-cliff template. Write Conventional Commit subjects and useful commit bodies;
they are the source of release notes. Generate `CHANGELOG.md` rather than adding
entries by hand:

```sh
just changelog-preview
just changelog
```

These commands require git-cliff. With Cargo on PATH, run `just changelog-setup`
to install the version declared once in the root Justfile. CI and native setup
fixtures use that same pin. `just changelog-test` rejects a missing or mismatched
generator before running its contracts, and `just check-dist-changelog` adds
only the installed generation checks against existing distributions.
Run generation after committing substantive changes
when preparing release notes, then review and commit the generated file.
Uncommitted changes cannot appear in a changelog generated from Git history.
Generation includes the shared normalization and validation steps.

## Shared implementation

The package's runtime `__version__` and CLI `--version` come from installed
distribution metadata, whose source is `project.version` in `pyproject.toml`.
Use the uv environment so imports see the matching installed distribution.
See [Supported interfaces](docs/api.md) for the CLI, configuration, and public
Python entry-point contract.

Maintain one implementation per common capability under `src/research_repo_tools/`.
Organize tests by capability under `tests/`, including `cargo_examples`,
`changelog`, `dependencies`, `notebooks`, `papers`, `performance`,
`publication`, `releases`, `review`, `security`, `semgrep`, `toolchain`, `utilities`, `validation`,
and `zizmor`. Fixtures should be small representative inputs generated in temporary
directories. Preserve meaningful regression assertions against this package;
merge duplicates instead of maintaining historical implementations or repository
snapshots. Use actual child processes for byte transport and minimal disposable
repositories for Git behavior.
The optional Python tool profile is exercised by installed wheel/sdist consumer
checks, including exact native versions and real adoption candidate resolution.

Offline dependency-update fixtures use Python 3.15.0 so their original
`>=3.15,!=3.15.1` regression also succeeds when the test runner uses 3.15.1.
They locate and verify an existing interpreter, or provision one in a disposable
directory before the offline phase. Provisioning may require a download; the
dependency update itself still uses only the local wheel registry with network
access and interpreter downloads disabled. User Python aliases and the Windows
registry are not changed.

Notebook tests use synthetic files and real fresh kernels for interpreter,
working-directory, cell-error, and timeout behavior. They require local socket
access for Jupyter. Optional notebook dependencies are pinned in the development
group but remain absent from maintenance-only distribution installations.
The public notebook consumer suite runs against both installed distributions:
inspection runs without extras, and advisory checks run in the locked notebook
environment with native Ruff. It covers repair inventories, source suppression,
policy configuration, strict warning status, IPython skips, and unchanged inputs.
Installed consumers also cover full-match cell-ID spelling, locked JupyterLab
launch with a stand-in server, and opt-in source-reset/deletion maps. Reset Git
fixtures follow the shared mutation control; preflight and modeled failure tests
remain runnable without Git mutations.

The public notebook fixture suite also runs with the notebook extra after both
installations, using fresh kernels for success, cell failure and timeout reports,
temporary-root boundaries, borrowed interpreters and environment preservation.
The base installations exercise Just metadata and dry-run inspection with the
package's pinned executable. Keep these public integration checks capability
focused; consumer scientific assertions and recipe policies stay downstream.

Use `newline="\n"` for portable text-file writes, or bytes for exact serialized
fixtures. Intentional CRLF output must select that policy explicitly. The AST
guard in `just newline-check` checks Python under `src`, `scripts`, and `tests`,
including parseable embedded child-script literals. It rejects missing or literal
`None` newline arguments on `write_text`, recognized text-writing `open` calls,
text temporary files, and `TextIOWrapper`. Read-only and binary opens are allowed.
Computed modes on unknown receivers, method aliases, dynamically assembled code,
and computed newline values still require review. The guard does not check source
file line endings or replace native Windows tests. Deliberately invalid snippets
for the guard live in its data fixture; keep their expected failures intact.

A new capability needs a shared purpose and a consistent contract. Repository
names must never select behavior. Standardize common defaults; leave scientific
algorithms, datasets, notebook content, benchmark cases, and custom workflows in
consumers. Do not add compatibility flags merely to retain old script differences.

Normal CLI failures should identify the relevant input without a traceback.
Imports must have no network or consumer-file side effects. Changes involving
multiple files must validate candidates before replacement and preserve originals
on caught failures; incomplete rollback must report recovery files.

Follow [AGENTS.md](AGENTS.md): agents need explicit task authorization for Git
mutations, including staging, commits, tags, pushes, and branch changes. Authorized
tests exercise Git mutations only in disposable fixtures; without that authorization,
use the documented fixture skip control. Validation leaves source repositories
unchanged. Package publication requires an explicit request;
follow [Releasing research-repo-tools](docs/RELEASING.md) for review, tagging
and deployment approval. Keep one-time account setup in the maintainer's private task.

## Common Windows issues and how to avoid them

Review the encoding, path representation, and fixture cleanup used by both the
checkout tests and the isolated consumers before changing package checks.

- **Shell discovery:** Portable shell probes use the required POSIX `sh`, resolved
  through `get_safe_executable`, with POSIX arguments. Bare `bash` on Windows can
  select the WSL launcher. If a probe requires Bash features, resolve the intended
  Git for Windows executable explicitly. Assert expected diagnostics as well as
  exit codes so shell-startup failures cannot satisfy a rejection test.
- **Isolated Python and captured output:** `-I` ignores every `PYTHON*`
  environment variable, including `PYTHONUTF8` and `PYTHONIOENCODING`. If the
  parent decodes output as UTF-8, select that encoding in the child's startup
  flags with `-I -X utf8`. Installation checks use `run_isolated` in
  `scripts/check_install.py` for this contract, with `-B` preserving the
  no-bytecode policy because isolation also ignores `PYTHONDONTWRITEBYTECODE`.
  Include non-ASCII output on both
  streams and conflicting inherited Python settings in transport regressions.
  For CLI status messages in a caller-selected encoding, escape unsupported
  characters so reporting a completed write cannot turn success into failure.
- **Consumer suite budgets and progress:** Installation commands and smoke
  probes have a five-minute limit; complete installed pytest suites have a
  separate fifteen-minute limit on every platform. Run suites through
  `run_consumer_suite` so test names, stdout, stderr, and elapsed time remain
  visible in CI, including on failure. Diagnose a timeout using native suite
  timings and the last reported test; keep the ordinary command budget bounded.
  Wheel and sdist checks run concurrently in separate consumer trees and empty
  caches; `RUN ARTIFACT` and `END ARTIFACT` report their durations. Each artifact
  retains its suite and dependency-installation order; live output can interleave.
- **Shell paths and filesystem paths:** Just's `invocation_directory()` can
  return a Unix-style `/c/...` path on Windows. Use
  `invocation_directory_native()` when comparing its result with `Path`.
  Preserve the native representation when testing argument and path transport;
  shell conversion is a separate behavior.
- **Traversal guards and cleanup:** A mock of `os.scandir` affects temporary
  directory cleanup as well as package traversal. Windows cleanup uses paths
  where another host may use file descriptors. Limit the guard to the tested
  walk operations, and let cleanup inspect ordinary modeled directories.
  Exercise the path-based cleanup implementation locally when diagnosing this
  difference, then verify the native Windows job.
- **Published notifications:** A renamed file can become visible before its
  publisher closes the rename handle. A subsequent read can fail without
  compatible `FILE_SHARE_DELETE`, even after an existence check. Keep process
  completion metadata observable without a conflicting file open; see
  [Microsoft's rename-stage explanation](https://devblogs.microsoft.com/oldnewthing/20211022-00/?p=105822).

Python's [startup flags](https://docs.python.org/3.15/using/cmdline.html#cmdoption-I)
and Just's [Windows path rules](https://just.systems/man/en/paths-on-windows.html)
define these behaviors. Use `just check` before review and `just ci` before
a PR push. Inspect all required native package jobs for the current
commit, including their distribution installations and setup checks, before
reporting merge readiness. Keep validation results in review notes or CI logs;
this guide records current practices rather than a history of failures.

## Documentation conventions

Keep installation, consumer commands, and usage examples in README.md; keep
coding and package-development guidance here. Use `docs/` for detailed guides
and informational references.

Documents containing operational commands use UPPERCASE gerund filenames, such
as `INSTALLING.md` and `VALIDATING.md`. Informational documents use lowercase
names, such as `api.md` and `migration.md`. Preserve established root filenames
such as README.md, AGENTS.md, SECURITY.md, and the generated CHANGELOG.md.

Document uv as a prerequisite and setup that installs a user-level Just command, then
use `just ...` for routine commands without environment activation. Keep uv invocation details inside the recipes.

Keep recipe definitions, CLI help, and command-reference lists in lexicographic
order. Generate Just help from recipe descriptions so it stays current.
Multi-step workflow examples follow the order required to execute them.

Keep `docs/` focused on current behavior and procedures.
Record validation results and limitations in PR descriptions, review notes, or
CI logs. Fixes and release history belong in the generated
[CHANGELOG.md](CHANGELOG.md); other documents should link to it instead of
maintaining parallel logs. Keep one top-level LICENSE.
