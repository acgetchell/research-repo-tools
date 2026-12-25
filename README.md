# research-repo-tools

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.23744167.svg)](https://doi.org/10.5281/zenodo.23744167)
[![PyPI version][pypi-badge]][pypi]
[![License][license-badge]][license]
[![CI][ci-badge]][ci-workflow]
[![CodeQL][codeql-badge]][codeql-workflow]
[![zizmor][zizmor-badge]][zizmor-workflow]
[![Codecov][codecov-badge]][codecov-dashboard]
[![Audit dependencies][audit-badge]][audit-workflow]

Generate changelogs from Git history, validate research datasets and notebooks,
record benchmark evidence, and verify release artifacts with a pinned set of Just recipes.

## Contents

- [Why use research-repo-tools?](#why-use-research-repo-tools)
- [Quick start](#quick-start)
- [Common workflows](#common-workflows), including [generating a changelog](#generate-a-changelog) and [checking a research dataset](#check-a-research-dataset)
- [Capability index](#capability-index)
- [Consumer examples](#consumer-examples)
- [Release availability](#release-availability) and [CHANGELOG.md][changelog-history]
- [Contributing](#contributing), [citation](#citation), and [license](#license)

## Why use research-repo-tools?

Teams maintaining scientific software can pin one set of Just recipes and Python
APIs across repositories. Contributors use the same commands to reproduce a tool
environment, check notebooks, or trace a release report back to its samples.
Your project declares its scientific workloads, native builds, correctness gates,
and publication approvals.

## Quick start

### Install with uv

Work in the root of the **consumer's Git repository**. Install Git and
[uv](https://docs.astral.sh/uv/getting-started/installation/) (0.12.10 or newer).
Recipes need POSIX `sh` on PATH. On Windows, add Git for Windows' `bin` directory,
typically `C:\Program Files\Git\bin`. Setup installs Just.

**1. Declare the package and interpreter.** If the repo has no `pyproject.toml`,
create one with `uv init --bare --python 3.15`. In an existing manifest, keep
the project's name and dependencies. Set `project.requires-python` to
require Python 3.15 or later, preserving any stricter bounds and exclusions.
Set `.python-version` to an interpreter version that satisfies that range.

Set `tool.uv.required-version` to `==` followed by the version number reported
by `uv --version`. Then add the published package to the tooling group.

```sh
uv add --group tooling --bounds exact --no-sync research-repo-tools
```

Include `{include-group = "tooling"}` in the existing `dev` group or create that
group. Setup installs the project's declared tools before syncing the
development environment. See [toolchain declarations][toolchain].

**2. Lock the dependencies and export both templates.** For a repo with an existing
Justfile or helper, omit the corresponding `--output` argument and merge the
printed template into the existing file. Run both exports from the consumer root.

```sh
uv lock
uv run --locked --only-group tooling research-repo-tools templates justfile --output justfile
uv run --locked --only-group tooling research-repo-tools templates python-bootstrap.py --output python-bootstrap.py
```

**3. Run setup.** Add any [Rust or optional tool declarations][toolchain] first.

```sh
uv run --locked --managed-python --only-group tooling research-repo-tools setup
```

Setup verifies the declarations, installs a pinned user-level Just and declared
tools, configures PATH and synchronizes the locked development environment.
Open a new terminal if PATH changed. Run `just help` and the [first workflow](#first-workflow)
from the consumer root. Keep the manifest, `uv.lock`, `.python-version`, Justfile
and `python-bootstrap.py` together in version control. See [installation and recovery][toolchain]
if setup reports a missing prerequisite.

### First workflow

List the installed recipes, then check the Markdown files in your repository.

```sh
just help
just files check-lines --limit 160 --include '*.md' --exclude CHANGELOG.md
```

If a line exceeds 160 characters, the checker reports its path, line number
and measured length and exits with status 1. It runs without optional dependencies.
You can [configure the selection and limit][line-checks] in your project.

## Common workflows

After setup, run these commands from the consumer root. The packaged Justfile
supplies the recipes. Your project supplies the files and policies they check.

| Command | Use |
| --- | --- |
| `just actions-check` | Check that configured GitHub Actions use consistent pins. [Wire the offline check][actions-wiring]. |
| `just changelog-preview` | Preview release notes from Git history. [Generate and check the changelog](#generate-a-changelog). |
| `just check` | Run Python, Semgrep fixture and GitHub Actions checks after configuring their tools and inputs. |
| `just files list --include '*.ipynb'` | List tracked and nonignored notebooks matching the pattern. |
| `just notebook-inspect notebooks/analysis.ipynb --no-preview` | Inspect notebook structure without executing cells or printing source. |
| `just review-uncommitted` | Request an opt-in CodeRabbit review of local changes. [Setup, results and paid consent][review-guide]. |
| `just tools-check` | Verify the installed tools against their declared versions. |
| `just update` | Upgrade declared tools and dependencies, then audit the updated locks. |

### Generate a changelog

Keep the Git history and tags available locally. Install git-cliff on PATH, or
declare its exact Cargo version alongside a pinned Rust toolchain and run
`just setup`. Set the GitHub owner and repository in `pyproject.toml` so the
generated entries link to the right commits and pull requests.

```toml
[tool.research-repo-tools.changelog]
owner = "your-org"
repository = "your-project"
```

```sh
just changelog-preview
just changelog
just changelog-check
```

The preview prints the proposed root changelog. Generation writes `CHANGELOG.md`
and moves completed minor series to `docs/archives/changelog/`. The check validates
the root file and its archives. For a planned release, use its actual tag and date
in both commands, then extract the entry for your release page.

```sh
just changelog-preview --tag v1.2.3 --date 2026-04-18
just changelog-release v1.2.3 2026-04-18
just release-notes v1.2.3
```

These commands leave Git tags and releases under maintainer control.
See [changelog generation, date policies and preserving published notes][changelog].

### Check a research dataset

If your repository has a script that validates a dataset, give it a named
check in `tooling/validation.toml`. For example, this plan runs the project's
validator on its observations and requires its success message in stdout.

```toml
schema = 1

[[checks]]
name = "observations"
command = ["python", "scripts/check_dataset.py", "data/observations.csv"]
expect = ["observations verified"]
timeout = 60
```

```sh
just validate tooling/validation.toml observations
```

A failed command, timeout or missing marker fails the check. The script defines
the scientific assertions. For repeated wall-clock measurements of the same command,
use a timing plan and a new JSON output path. [Timing external commands][timing-guide]

### Verify a downloaded dependency

From the consumer root containing `uv.lock`, verify a downloaded archive against
the lock and PyPI before using it in a build.

```sh
just tools-run -- research-repo-tools deps verify-artifact PyYAML 6.0.3 dist/pyyaml-6.0.3.tar.gz
```

The same command accepts a wheel for any platform or a Rust `.crate` with its
`Cargo.lock`. Use the exact name, version and archive from your project.

### Inherit the shared Rust compiler

Set `inherit-rust = true` under `[tool.research-repo-tools.toolchain]` to use
the Rust version declared by your RRT pin. Run `just update` to reconcile
`rust-toolchain.toml` and install the compiler and tools.

Starting with v0.3.8, Rust inheritance also sets `trim-paths = "all"` in
`[profile.dev]` and `[profile.release]` when the repository has a root
`Cargo.toml`. Tests and benchmarks inherit those defaults unless they override
them. See [path trimming and benchmark inputs](docs/RECORDING_PERFORMANCE.md#path-trimming).

Cargo needs Rust 1.101 or newer for these profiles. If the root manifest
declares an older `package.rust-version` or `workspace.package.rust-version`,
adoption stops before applying the profile edits. Raise each older declaration
to `rust-version = "1.101"` or newer by hand, or set `inherit-rust-msrv = true`
alongside `inherit-rust` to update the declared minimums to the supplier's
compiler version in the same operation. With compiler inheritance alone,
RRT leaves an undeclared minimum unset.

To include a separate crate declared as `[projects.diagnostic]` in
`dependency-sources.toml`, use the following settings in `pyproject.toml`.
Other projects keep their own minimums.

```toml
[tool.research-repo-tools.toolchain]
inherit-rust = true
inherit-rust-msrv = true
rust-msrv-projects = ["diagnostic"]
```

Set `VERSION` to the target RRT release and preview the edits with
`just shared-python-plan "$VERSION"`. After adoption, run `just tools-check`
to compare the declarations with the installed supplier.
See [workspace inheritance and Clippy conflicts][msrv-guide].

### Keep workflow pins on the supplier release

With a package and templates that include supplier workflow support, name each
job to update in `pyproject.toml`. Omit either entry if you only need one.

```toml
[[tool.research-repo-tools.toolchain.supplier-workflows]]
path = ".github/workflows/ci.yml"
job = "release-evidence"
runner = "uvx"

[[tool.research-repo-tools.toolchain.supplier-workflows]]
path = ".github/workflows/dependabot-auto-merge.yml"
job = "approve-and-enable-auto-merge"
reusable = "dependabot-approve.yml"
```

Run `just shared-python-workflows-check` to compare the declared jobs with
the current RRT pin without editing the checkout. To change pins, choose
how to select the release, review the diff and use the ID from that preview.

| Release selection | Preview | Apply reviewed changes |
| --- | --- | --- |
| Newest compatible release for the source named by `supplier_update` | `just shared-python-plan` | `just shared-python-update auto ID` |
| Exact release using the standalone bootstrap | `just shared-python-plan VERSION` | `just shared-python-update VERSION ID` |

Automatic selection requires a [configured source][supplier-adoption].
An explicit version works even when `supplier_update` is empty. See the
[supported job shapes and verification steps][supplier-workflows].

### Validate Semgrep rules

To keep Semgrep out of the bootstrap environment, include `tooling` in `dev`
and request the scanner in `dev` only. Replace both `X.Y.Z` placeholders with
the same exact RRT release.

```toml
[dependency-groups]
dev = [{include-group = "tooling"}, "research-repo-tools[semgrep]==X.Y.Z"]
tooling = ["research-repo-tools[python-tools]==X.Y.Z"]
```

With the [Semgrep extra and rule fixtures][shared-rules] configured,
select shared rules by ID alongside your repository's rule file in `pyproject.toml`.

```toml
[tool.research-repo-tools.semgrep]
config = "semgrep.yaml"
fixtures = "tests/semgrep"
shared-rules = [
    "rrt.github-actions.external-action-sha-pinned",
    "rrt.github-actions.external-action-version-comment",
    "rrt.github-actions.uv-sync-locked-in-workflows",
]
```

Run `just semgrep-validate` to validate the combined rules, then
`just semgrep-check` to run their fixtures. In your upload recipe, require
the scan to succeed and run `research-repo-tools semgrep check-reports`
against the same output directory before uploading the SARIF.

Every shared rule is opt-in. RRT ships its fixtures with the rule.
See the [shared GitHub Actions rules and migration guidance][shared-rules].

### Fingerprint a Cargo benchmark build

With v0.3.7, add the installed CLI to the suite's measurement declaration. Run it from the Cargo workspace root
with the same environment as the benchmark.

```toml
[suites.measurement.probes]
build-policy = ["research-repo-tools", "performance", "cargo-fingerprint"]
```

The record fingerprints build inputs such as Cargo profiles, features, compiler
settings and linker bytes. Flags and runner arguments contribute through their
digests. Potential inputs such as fallback flags can change the fingerprint even
when a particular build never uses them. See the [Cargo fingerprint contract][cargo-fingerprint]
for linker paths, configuration discovery and migration from an existing probe.

### Pin Actions from the same release

Use `just actions-check` to catch different commits or version comments for
Actions that must come from one release, such as an initializer and analyzer.
With the v0.3.7 updater, preview a Dependabot proposal across the configured
workflows, composites and reviewed policy records. The template scans
`.github/workflows`. Include your composite action paths in `actions_inputs`
and declare the release group in `.github/action-updates.toml`. [Configure the grouped pins][grouped-actions].

```sh
just update-actions --candidate github/codeql-action@v4.39.5 --dry-run
```

Set `PLAN_ID` to the ID printed with the diff you reviewed, then apply it.

```sh
just update-actions --candidate github/codeql-action@v4.39.5 --apply-plan "$PLAN_ID"
just actions-check
```

Supply the proposed commit as `ACTION@TAG=FULL_SHA` in both commands when available.

## Capability index

| Task | Guides |
| --- | --- |
| Set up or update a repository | [Installation and cleanup][toolchain] · [Dependency updates and Actions pins][updates-guide] · [Migration][migration] |
| Check code and workflows | [Python, Cargo, security scans and review][checks-guide] · [GitHub settings][github-settings] · [Dependabot approvals][dependabot] |
| Work with notebooks and papers | [Run notebooks][notebooks-guide] · [Build reproducible papers][papers-guide] |
| Measure performance | [Time a command][timing-guide] · [Record benchmark evidence][performance-guide] · [Calibrate Criterion protocols][calibration-guide] · [Reuse an acquisition][candidate-guide] · [Publish reports and figures][reports-guide] |
| Prepare a release | [Generate changelogs][changelog] · [Update metadata][release] · [Prepare a draft][draft-guide] |
| Verify and publish a release | [Consumer release guide][consumer-release-guide] · [Verify evidence][evidence-guide] · [Reuse CI checks][reuse-guide] · [Recover an unfinished release][recovery-guide] |

See the [command reference][commands] for the full recipe catalog and
[supported interfaces][api] for configuration, CLI behavior and Python APIs.

## Consumer examples

### Notebooks

Declare the `notebooks` extra at the same version as the tooling pin in your
notebook group, add your analysis dependencies there and declare Ruff and ty
in the development group. Refresh the lock.
Sync the kernel, check the source and execute the notebook.

```sh
just notebook-sync
just notebook-lint notebooks/analysis.ipynb
just notebook-execute notebooks/analysis.ipynb
```

The executed copy and JSON report appear under `target/notebooks`. A failed cell
returns a nonzero status and identifies the cell. [Notebook setup and execution][notebooks-guide]

### Performance

For a release with a published predecessor, configure the measurement, archive
and report paths in `tooling/performance-release.toml`. Declare ordinary and slow correctness suites in
`tooling/release-tests.toml`. Run the suites, acquire the published experiment, then render its README section.

```sh
just test-all --reuse &&
just test-slow &&
just performance-release &&
just performance-readme --preview &&
just performance-readme
```

If candidate handoff capture or report promotion fails, correct the cause and run
`just performance capture tooling/performance-release.toml --release-intent --promote` with the original acquisition owner.
This retains the handoff before promoting the report from the existing measurements.
If only the README step fails, fix the presentation and retry it using retained
evidence. For a [first stable release][first-release], record current timings.
If published releases predate the workload, follow the [benchmark series
procedure][series-guide]. For a preparation PR that includes a large raw payload,
use the [receipt-backed review procedure][raw-review].

### Publish peer identities from a retained run

To add packaged Git revisions and archive checksums to an existing report,
prepare a [local publication view][peer-identities] and supply the original
crate archives by series name. This example uses the la-stack v0.6.0 run.
Run the updated publisher from its own environment to keep the measured
tooling pins and configuration unchanged.

```sh
research-repo-tools --root ../la-stack performance publish target/local-view.toml \
  --current-release v0.6.0 \
  --current-revision 76e4e43977dd00bc4c2fd6b6efcf867ee7015da0 \
  --crate-archive lu-solve/nalgebra target/peers/nalgebra-0.35.0.crate \
  --crate-archive lu-solve/faer target/peers/faer-0.24.4.crate
```

Repeat with `--check` to verify that the README, CSV and SVG are current.

### Historical benchmark evidence

To check which commit an archived benchmark tag identifies, use the
[historical tag API][historical-tags] with a pin that includes it. These
helpers are new since v0.3.7. Run the lookup in a repository that already
has the tag and its commit.

```python
from pathlib import Path

from research_repo_tools.release_tags import resolve_semver_tag

commit = resolve_semver_tag(Path.cwd(), "v1.2.3-rc.1+build.007")
```

Compare `commit` with the revision recorded in the archive. For a syntax-only
check, use `validate_semver(tag)` from the same module. Keep using
`measurement.resolve_revision` for `HEAD` and stable measurement tags.

### Releases

Print the release guide shipped with your pin and adapt it to your repository's
CI workflow, registry and approval environment.

```sh
just templates RELEASING.md
just templates RECOVERING_RELEASES.md
```

The shipped Justfile reads the exact `[tool.uv].required-version` from your manifest.
Replace a local uv launcher with the shipped `release-run` recipe and its release command variables.
Keep using `just tag "$TAG"` and the regular release recipes. For a consumer-specific
recipe use `just release-run RECIPE ...`. The launcher selects the pinned uv for
that invocation and preserves the release controller's external environment and managed Cargo.
For a benchmark-backed release, you can name the reviewed candidate explicitly with
`just tag "$TAG" --commit "$SHA" --acceptance "$HANDOFF/acceptance.json"`.
Use the commit directory printed by `just release-status` for `HANDOFF`.
The command checks the local annotated tag and its target before reporting success. Push separately.

Configure the native evidence and original draft receipt policies for your repository. Registry publication requires signed native evidence.
Install the matching `verify-release-python.yml` or `verify-release-crates.yml` template as `.github/workflows/verify-release.yml`.
For registry publication, install the matching publisher template as `.github/workflows/publish.yml` for PyPI or
`.github/workflows/publish-crates.yml` for crates.io. Configure its protected deployment
environment and registry trusted publisher before preparing a release.

For signed Cargo releases, render the CI handoff and release workflows from the
installed pin. The template command expands the shared runtime and artifact checks.
Merge the jobs from `cargo-ci.yml` into your existing native CI. The
[adoption guide][cargo-release-adoption]
lists the consumer-owned gates, policy declarations and job permissions.

```sh
just templates cargo-ci.yml --owner OWNER --repository REPO
just templates prepare-draft.yml --owner OWNER --repository REPO --output .github/workflows/prepare-draft.yml
just templates release-benchmarks.yml --owner OWNER --repository REPO --output .github/workflows/release-benchmarks.yml
just templates publish-crates.yml --owner OWNER --repository REPO --output .github/workflows/publish-crates.yml
```

When updating the RRT pin in a repository that stages benchmarks, regenerate its checked-in workflow and verify the final `confirm-draft` job.
[Staged benchmark adoption][staged-adoption]

After the release PR merges, `just release-evidence` saves the verified original CI artifacts
before tagging. After the explicit tag push, `just release-stage` records the draft and its
assets. Inspect the draft with `just release-inspect "$TAG"`, then run `just release-review "$TAG"` and check the reported inventory.
Publish the approved draft with `just release-publish "$TAG"`. For a registry release, run `just release-upload "$TAG"` and approve the deployment.
Run `just release-verify "$TAG"` to check the published files against the reviewed bytes.
The [consumer release guide][consumer-release-guide] includes the full sequence and recovery commands.

## Release availability

The examples marked v0.3.7 require the changes tracked in [the v0.3.7 release issue][release-tracker].
Check [PyPI][pypi] for published versions. Take the Justfile and bootstrap helper
from the same release as your pin. For an existing repository, follow the
[migration guide][migration] and run your consumer checks. The [changelog][changelog-history]
records release history.

For a development rehearsal, [pin a reviewed commit][dev-pins]. Before collecting
release evidence, switch to the exact published dependency, refresh the lock and
verify it with `just release-dependencies`. [Dependency source verification][dependency-sources]

## Contributing

See [CONTRIBUTING.md][contributing] for package development, tests and maintainer
commands. [Supported interfaces][api] defines the consumer compatibility boundary.
Report vulnerabilities through the [security policy][security-policy].

## Citation

If you use research-repo-tools in your work, cite the software using
[CITATION.cff](https://github.com/acgetchell/research-repo-tools/blob/main/CITATION.cff).
Include the version used so others can identify the same release. The
[Zenodo concept DOI][doi] covers all versions; use the version-specific DOI from
the corresponding Zenodo record when citing an exact release.

## License

BSD-3-Clause. See [LICENSE][license].

[actions-wiring]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/UPDATING_DEPENDENCIES.md#actions-pin-consistency
[api]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/api.md
[audit-badge]: https://github.com/acgetchell/research-repo-tools/actions/workflows/audit.yml/badge.svg?branch=main
[audit-workflow]: https://github.com/acgetchell/research-repo-tools/actions/workflows/audit.yml
[candidate-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md
[cargo-fingerprint]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RECORDING_PERFORMANCE.md#fingerprint-a-cargo-benchmark-build
[cargo-release-adoption]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/PREPARING_DRAFTS.md#signed-cargo-and-staged-benchmarks
[changelog]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/GENERATING_CHANGELOGS.md
[changelog-history]: https://github.com/acgetchell/research-repo-tools/blob/main/CHANGELOG.md
[checks-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RUNNING_CHECKS.md
[ci-badge]: https://github.com/acgetchell/research-repo-tools/actions/workflows/ci.yml/badge.svg?branch=main
[ci-workflow]: https://github.com/acgetchell/research-repo-tools/actions/workflows/ci.yml
[codecov-badge]: https://codecov.io/gh/acgetchell/research-repo-tools/branch/main/graph/badge.svg
[codecov-dashboard]: https://app.codecov.io/gh/acgetchell/research-repo-tools
[codeql-badge]: https://github.com/acgetchell/research-repo-tools/actions/workflows/codeql.yml/badge.svg?branch=main
[codeql-workflow]: https://github.com/acgetchell/research-repo-tools/actions/workflows/codeql.yml
[commands]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RUNNING_COMMANDS.md
[consumer-release-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/src/research_repo_tools/templates/RELEASING.md
[contributing]: https://github.com/acgetchell/research-repo-tools/blob/main/CONTRIBUTING.md
[dependabot]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/AUTOMATING_DEPENDABOT.md
[dependency-sources]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/UPDATING_DEPENDENCIES.md#verified-dependency-sources
[dev-pins]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/UPDATING_DEPENDENCIES.md#development-pins-and-release-dependencies
[doi]: https://doi.org/10.5281/zenodo.23744167
[draft-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/PREPARING_DRAFTS.md
[evidence-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/VERIFYING_RELEASE_EVIDENCE.md
[first-release]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/candidate-reuse-api.md#first-stable-release
[grouped-actions]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/UPDATING_DEPENDENCIES.md#pin-actions-from-the-same-release
[github-settings]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/CONFIGURING_GITHUB.md
[historical-tags]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/api.md#historical-release-tags
[license]: https://github.com/acgetchell/research-repo-tools/blob/main/LICENSE
[license-badge]: https://badgen.net/github/license/acgetchell/research-repo-tools
[line-checks]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RUNNING_CHECKS.md#raw-text-line-limits
[migration]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/migration.md
[notebooks-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RUNNING_NOTEBOOKS.md
[papers-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/BUILDING_PAPERS.md
[calibration-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/CALIBRATING_CRITERION.md
[peer-identities]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/PUBLISHING_REPORTS.md#publishing-peer-identities
[performance-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RECORDING_PERFORMANCE.md
[pypi]: https://pypi.org/project/research-repo-tools/
[msrv-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/UPDATING_DEPENDENCIES.md#selecting-additional-cargo-minimums
[pypi-badge]: https://badgen.net/pypi/v/research-repo-tools
[recovery-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RECOVERING_RELEASES.md
[release]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/UPDATING_RELEASE_METADATA.md
[release-tracker]: https://github.com/acgetchell/research-repo-tools/issues/348
[reports-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/PUBLISHING_REPORTS.md
[reuse-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_CI.md
[review-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RUNNING_CHECKS.md#coderabbit-review
[security-policy]: https://github.com/acgetchell/research-repo-tools/blob/main/SECURITY.md
[series-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#starting-a-benchmark-series-after-earlier-releases
[shared-rules]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RUNNING_CHECKS.md#shared-github-actions-rules
[supplier-adoption]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/UPDATING_DEPENDENCIES.md#automatically-adopting-a-published-supplier
[supplier-workflows]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/UPDATING_DEPENDENCIES.md#reviewing-supplier-workflow-pins
[staged-adoption]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#adopt-the-staged-benchmark-workflow
[raw-review]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#reviewing-a-large-archived-payload
[timing-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/TIMING_COMMANDS.md
[toolchain]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/INSTALLING.md
[updates-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/UPDATING_DEPENDENCIES.md
[zizmor-badge]: https://github.com/acgetchell/research-repo-tools/actions/workflows/zizmor.yml/badge.svg?branch=main
[zizmor-workflow]: https://github.com/acgetchell/research-repo-tools/actions/workflows/zizmor.yml
