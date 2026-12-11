# research-repo-tools

[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.23744167.svg)](https://doi.org/10.5281/zenodo.23744167)
[![PyPI version][pypi-badge]][pypi]
[![License][license-badge]][license]
[![CI][ci-badge]][ci-workflow]
[![CodeQL][codeql-badge]][codeql-workflow]
[![zizmor][zizmor-badge]][zizmor-workflow]
[![Codecov][codecov-badge]][codecov-dashboard]
[![Audit dependencies][audit-badge]][audit-workflow]

Shared setup, checks, performance evidence, and release tooling for research software repositories.

## Contents

- [Why use research-repo-tools?](#why-use-research-repo-tools)
- [Quick start](#quick-start)
- [Common workflows](#common-workflows)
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

After setup, run these commands from the consumer root. Each recipe uses the
locked environment. Run `just help` to see the recipes in your project's Justfile.

| Command | Use |
| --- | --- |
| `just actions-check` | Check that configured GitHub Actions use consistent pins. [Wire the offline check][actions-wiring]. |
| `just changelog-preview --tag v1.2.3 --date YYYY-MM-DD` | Print the proposed root changelog for a tag and date. |
| `just check` | Run the checks configured by your project. |
| `just notebook-inspect notebooks/analysis.ipynb --no-preview` | Inspect notebook structure without executing cells or printing source. |
| `just review-uncommitted` | Request an opt-in CodeRabbit review of local changes. [Setup, results and paid consent][review-guide]. |
| `just tools-check` | Verify the installed tools against their declared versions. |
| `just update` | Upgrade declared tools and dependencies, then audit the updated locks. |

To check a downloaded dependency archive, run
`research-repo-tools deps verify-artifact PACKAGE VERSION FILE` from the directory containing its lockfile.
For example, `research-repo-tools deps verify-artifact PyYAML 6.0.3 dist/pyyaml-6.0.3.tar.gz`
checks the file's SHA-256 against `uv.lock` and PyPI without running a build.
The same command accepts a wheel for any platform or a Rust `.crate` with its `Cargo.lock`.

### Inherit the shared Rust compiler

Set `inherit-rust = true` under `[tool.research-repo-tools.toolchain]` to adopt the compiler shipped by the selected RRT release.
Run `just update` to install the new managed compiler and its declared tools and update the channel in the checked-in `rust-toolchain.toml`. Use `toolchain adopt --dry-run` and
`--apply` for explicit adoption. If your published minimum supported Rust version follows this channel, also set
`inherit-rust-msrv = true`. Adoption updates the declared `package.rust-version` or `workspace.package.rust-version` in the root
`Cargo.toml`, and `toolchain check` reports drift. Members can keep `rust-version.workspace = true`.
Omit a separate `msrv` setting from Clippy configuration to use Cargo's declaration. Leave the new option at its default
of `false` when your development compiler is newer than your supported minimum.

### Validate Semgrep rules

Select shared rules by ID alongside your repository's rule file in `pyproject.toml`:

```toml
[tool.research-repo-tools.semgrep]
config = "semgrep.yaml"
fixtures = "tests/semgrep"
shared-rules = ["rrt.github-actions.uv-sync-locked-in-workflows"]
```

Run `just semgrep-validate` to validate the combined rules and `just semgrep-check` to run their fixtures.
Every shared rule is opt-in. RRT ships its fixtures with the rule.
See the [four GitHub Actions rules and migration guidance](docs/RUNNING_CHECKS.md#shared-github-actions-rules).

### Fingerprint a Cargo benchmark build

Add the installed CLI to the suite's measurement declaration. Run it from the Cargo workspace root
with the same environment as the benchmark.

```toml
[suites.measurement.probes]
build-policy = ["research-repo-tools", "performance", "cargo-fingerprint"]
```

The v1 record contains SHA-256 digests for manifest profiles and features, ordered Cargo compiler settings,
and relevant environment overrides. It includes bytes of configured compilers, wrappers, linkers, runners
and custom JSON targets. Runner arguments and compiler flags contribute only through their digests.
The probe reads configuration without launching Cargo or rustc. It records potential inputs across
targets, including fallback build flags and the first matching JSON file on `RUST_TARGET_PATH`.
An unused fallback or a JSON file shadowed by a built-in target can therefore affect the fingerprint.
When passing `-fuse-ld` or `--ld-path` through compiler flags, supply the linker's absolute path.
Drivers can search different locations for a name such as `lld`, so the probe rejects named selections.
When migrating a local probe, also remove its script from measured sources, start a new acquisition
and retain historical evidence under its original probe identity.

### Pin Actions from the same release

Use `just actions-check` to catch different commits or version comments for
Actions that must come from one release, such as an initializer and analyzer.
To reconcile a Dependabot proposal, preview the exact Action tag across the
configured workflows, composites, and reviewed policy records.

```sh
just update-actions --candidate github/codeql-action@v4.39.5 --dry-run
just update-actions --candidate github/codeql-action@v4.39.5 --apply-plan "$PLAN_ID"
just actions-check
```

Set `PLAN_ID` to the ID from the diff you reviewed. Supply the proposed commit
as `ACTION@TAG=FULL_SHA` when available. [Configure the grouped pins][grouped-actions].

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

Declare the `notebooks` extra at the same version as the tooling pin, add your
analysis dependencies and the Ruff/ty checkers, then refresh the lock.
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
[Staged benchmark adoption](docs/REUSING_BENCHMARKS.md#adopt-the-v037-staged-benchmark-workflow)

After the release PR merges, `just release-evidence` saves the verified original CI artifacts
before tagging. After the explicit tag push, `just release-stage` records the draft and its
assets. Inspect the draft with `just release-inspect "$TAG"`, then run `just release-review "$TAG"` and check the reported inventory.
Publish the approved draft with `just release-publish "$TAG"`. For a registry release, run `just release-upload "$TAG"` and approve the deployment.
Run `just release-verify "$TAG"` to check the published files against the reviewed bytes.
The [consumer release guide][consumer-release-guide] includes the full sequence and recovery commands.

## Release availability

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
[license]: https://github.com/acgetchell/research-repo-tools/blob/main/LICENSE
[license-badge]: https://badgen.net/github/license/acgetchell/research-repo-tools
[line-checks]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RUNNING_CHECKS.md#raw-text-line-limits
[migration]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/migration.md
[notebooks-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RUNNING_NOTEBOOKS.md
[papers-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/BUILDING_PAPERS.md
[calibration-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/CALIBRATING_CRITERION.md
[performance-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RECORDING_PERFORMANCE.md
[pypi]: https://pypi.org/project/research-repo-tools/
[pypi-badge]: https://badgen.net/pypi/v/research-repo-tools
[recovery-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RECOVERING_RELEASES.md
[release]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/UPDATING_RELEASE_METADATA.md
[reports-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/PUBLISHING_REPORTS.md
[reuse-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_CI.md
[review-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/RUNNING_CHECKS.md#coderabbit-review
[security-policy]: https://github.com/acgetchell/research-repo-tools/blob/main/SECURITY.md
[series-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#starting-a-benchmark-series-after-earlier-releases
[raw-review]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/REUSING_BENCHMARKS.md#reviewing-a-large-archived-payload
[timing-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/TIMING_COMMANDS.md
[toolchain]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/INSTALLING.md
[updates-guide]: https://github.com/acgetchell/research-repo-tools/blob/main/docs/UPDATING_DEPENDENCIES.md
[zizmor-badge]: https://github.com/acgetchell/research-repo-tools/actions/workflows/zizmor.yml/badge.svg?branch=main
[zizmor-workflow]: https://github.com/acgetchell/research-repo-tools/actions/workflows/zizmor.yml
