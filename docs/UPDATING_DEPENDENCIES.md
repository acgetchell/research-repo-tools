# Updating dependencies and toolchains

Run setup first, review local changes, and select the update scope below.
`just update` changes declared versions and environments, then audits the final
locks. Review the resulting manifest/lock diffs and run the consumer checks.
Use [installation and recovery](INSTALLING.md) for provisioning failures and
[the adoption map](migration.md) when changing the shared-package pin.

- [Shared Python adoption](#shared-python-adoption)
- [Shared Python tool versions](#shared-python-tool-versions)
- [Dependency and tool updates](#dependency-and-tool-updates)
- [Actions allowlists and opt-in pin updates](#actions-allowlists-and-opt-in-pin-updates)
- [Development pins and release dependencies](#development-pins-and-release-dependencies)
- [Verified dependency sources](#verified-dependency-sources)
- [Source-built Python dependencies](#source-built-python-dependencies)

## Shared Python adoption

Use `just shared-python-plan` with a [configured source](#automatically-adopting-a-published-supplier)
to select a compatible release automatically. Pass an exact version for a
standalone migration, including when the current project environment cannot
run the updater.

Every managed consumer automatically inherits the exact installed release's
published `Requires-Python` minimum. Current releases require Python 3.15.
This language-feature guard applies to installable applications and dependency-only
projects. The selected development minor is also 3.15. No opt-in is required,
and development inheritance controls cannot disable the guard.

Optionally mirror the release's selected development interpreter as well:

```toml
[tool.research-repo-tools.toolchain]
inherit-python = true
```

The installed release's support minimum and selected development minor are
separate authorities. Adoption intersects `project.requires-python` with the
published minimum, preserving stricter lower bounds, upper bounds, and exclusions.
Incompatible ranges fail for review before resolution or publication. Installable
consumers also retain and reconcile uv constraints on the shared tooling groups.
With `inherit-python = true`, `.python-version` mirrors the selected development
minor. Otherwise a compatible local selector remains; an obsolete or missing
selector advances to the shared selection. A stricter range excluding that
selection needs a compatible local selector or an explicit compatibility decision.
Ruff and ty
infer targets from project metadata. Consumer lint rules, fixture exceptions,
notebook policy, and deliberate lower targets remain consumer decisions.

Use the standalone bootstrap from the currently pinned package. If the consumer
already has the helper and adoption recipes, use the exact target version in the upgrade commands below. To add a missing helper, run:

```sh
just templates python-bootstrap.py --output python-bootstrap.py
```

Merge the `shared-python-*` recipes and the `supplier_update` setting from
`just templates justfile` into the consumer's Justfile. Leave the setting
empty for standalone use. If the `templates` recipe itself is missing, use the
[tooling-only template export](../README.md#install-with-uv) with the existing pin.
Set `VERSION` to the selected published release. Review the preview before
applying it. For [workflow edits](#reviewing-supplier-workflow-pins), append
the preview's plan ID to the update command.

```sh
just shared-python-plan "$VERSION"
just shared-python-update "$VERSION"
just python-check
```

If an older updater stops with `source transitions require an unlinked
candidate checkout` on a link inside a generated `.uv-cache` or
`.research-repo-tools` directory, use this exact-version bootstrap once.
Select a published supplier release that includes the cache fix. After
adoption, ordinary `just update` handles subsequent eligible releases.

The bootstrap recipes run the exact target package outside the old project environment,
using the packaged standard-library-only `python-bootstrap.py` beside the Justfile.
Copy both templates when installing this contract. The helper runs on older
uv-supported Python, reads the exact target release's PyPI `Requires-Python`, then
requests a compatible managed interpreter for the isolated target package. The
executing package's installed metadata remains the support authority. An obsolete
selector, lock, environment or Python on PATH cannot control startup. Preview
resolves and installs a temporary candidate; it may download Python/packages
and populate caches, but leaves consumer files and `.venv` unchanged. Apply
updates existing shared-package pins in runtime dependencies, optional extras,
and dependency groups. It preserves extras, runtime and optional markers, group
includes, and supported exact Git overrides. Explicit source transitions are
separate. Apply also updates application metadata, `uv.lock`, the environment,
and the configured notebook group's project kernel.
Resolution and candidate installation must succeed before publication.

For offline bootstrap or local wheel/sdist evaluation, the helper accepts
`--metadata-file PATH` containing saved exact-release PyPI JSON. The same 1 MiB
limit applies to saved and downloaded metadata. Supply the local
artifact registry through uv's `UV_FIND_LINKS`; target name/version are verified,
and the installed distribution still enforces its own metadata before adoption.

A caught failure restores original files and the prior environment. Recovery
errors identify the retained backup; do not delete it before recovering. Close
processes using `.venv` on Windows before applying. This is not a crash-atomic
or concurrent-writer transaction. Include every required source in the tracked
or nonignored inventory; external local path dependencies need a separately
reviewed migration. `just python-check` detects mirror drift without repairing
it or downloading an interpreter. Ordinary Python/toolchain checks and setup
reject insufficient application metadata even with `inherit-python = false`
or no setting. Routine checks do not advance versions or rewrite declarations.

The metadata change is a public compatibility change: rebuild and validate the
consumer wheel and sdist after adoption, then publish those artifacts through
the consumer's reviewed release workflow. Their `Requires-Python` rejects older
interpreters before execution, including installation without tooling groups or
research-repo-tools. Run the ordinary guard in CI before consumer builds.
An implementation merge does not publish this capability; consumer upgrades
require an exact PyPI release containing it. See the [migration guide](migration.md).

## Shared Python tool versions

The optional `python-tools` extra is the single Ruff, ty, and pytest version
authority for each exact shared release. Read that release's optional dependency
metadata for its pins. Base installations do not include these development tools. Opt in independently of `inherit-python`:

```toml
[tool.research-repo-tools.toolchain]
inherit-python-tools = true
```

When `tooling` exists, setup, local Python checks, the full toolchain check
and adoption require a direct include from `dev`. A direct package pin in
`dev` can request additional extras at the same exact release.
See the [Semgrep dependency group example](../README.md#validate-semgrep-rules).

Projects with only a `dev` group can keep that layout. Adoption preserves
includes while updating the supplier pins.
The same standalone adoption recipes prepare the extra, declarations,
lock and environment. For a published target, follow the
[shared Python adoption procedure](#shared-python-adoption)
to preview and apply the upgrade. Then verify the tool versions and run the Python checks.

```sh
just tools-python-check
just python-check
```

Preview prints concrete manifest, selector (when inherited), and lock diffs after
resolving and installing a private candidate. Adoption adds `python-tools` to all
shared-package group requirements, retaining other extras such as `notebooks`.
It converts old simple exact Ruff/ty/pytest pins in dependency groups into
unversioned requirements, so the installed release owns their versions. Compatible
ranges can also be retired; conflicting ranges, conditional requirements, URLs,
extra requests, and uv source/constraint overrides fail before publication.
Public runtime or optional dependencies on these tools require a deliberate
consumer decision: adoption does not rewrite them. Other dependencies, native
lint/type settings, precise fixture exceptions, and notebook packages stay local.

Tool inheritance retains compatible `.python-version` and native Python targets;
the mandatory application minimum still applies. uv constrains the groups
containing the shared package to its runtime requirement while retaining local
restrictions. An incompatible selected interpreter or runtime range fails
explicitly. Both forms of inheritance use the
same candidate verification and recoverable apply process described above.

`just tools-python-check` checks declarations, locked versions, and the actual
executables selected by PATH. `just python-check`, `just python-typecheck`, and
managed tool checks enforce the profile too. They never synchronize or upgrade.
`just setup` synchronizes the existing lock. By default, `just update-python-dependencies`
retains the shared release and its inherited tool versions. When
[supplier adoption](#automatically-adopting-a-published-supplier) advances the
pin, the new release supplies the inherited Ruff, ty, and pytest versions.

To opt out, disable `inherit-python-tools`, remove only `python-tools` from each
shared-package requirement, and choose consumer-owned tool requirements in the
appropriate groups. Keep any `notebooks` extra and `inherit-python` setting you
still need. Run `just update-python-dependencies`, then `just setup` and your
validation gates. Disabling the check alone does not remove the extra's pins.
Retain downstream orchestration until the published pin passes its focused checks.

## Dependency and tool updates

`just update` runs `update-tools` before `update-dependencies`. Every recipe stops
at its first failed command; completed steps remain applied for review and retry.
The aggregate is not a transaction across package managers. Dependency-only
recipes use the installed, declared toolchain and leave uv and Cargo tool pins
unchanged. Run setup first when adopting or changing tool declarations.
Update launchers synchronize only `tooling` and retain installed consumer
dependencies, so they can start before a native consumer is ready to rebuild.

`just update-python-dependencies` advances simple exact registry pins in every
dependency group of the main project, workspace members and declared independent projects, including `build`, `audit`, and groups
included by `dev`. It resolves them together, writes each pin back to its declaring
group, and synchronizes `dev`, even with `default-groups = []`. Use standalone
array assignments for groups the updater edits, such as `dev = ["ruff==0.16.9"]`
under `[dependency-groups]`. When an exact pin in
`build-system.requires` matches the package and version in the `build` group,
the update advances both declarations together. The final sync runs
with checked managed tools so native Python builds can find Rust. To advance the shared package pin
in `tooling`, opt in to [automatic supplier adoption](#automatically-adopting-a-published-supplier).

A uv workspace resolves eligible root and member group pins together against its shared lock. Runtime compatibility ranges
and optional consumer profiles retain their declared constraints. With `inherit-rust = true` and supplier discovery disabled,
the installed shared package supplies the Rust channel. Rust inheritance also
adds or corrects `trim-paths = "all"` in the root `Cargo.toml` for the `dev`
and `release` profiles, even when the compiler is already current. The updater
leaves other profile settings intact and skips this step if the manifest is absent.
If the root manifest declares a package or workspace `rust-version` below 1.101,
raise it manually to at least 1.101 before updating. Alternatively, set
[`inherit-rust-msrv = true`](../README.md#inherit-the-shared-rust-compiler) to update
the declared minimums in the root `Cargo.toml` and any [selected Cargo projects](#selecting-additional-cargo-minimums)
together with `rust-toolchain.toml` and the profile edits.

If the root environment
does not include it, the updater synchronizes the root with a member that declares the supplier as a
dependency, in a dependency group, or in an extra. Unrelated workspace members stay outside that sync.
When groups conflict, uv checks which supplier scope can be installed alongside `dev`. For an editable
workspace supplier the updater reads the compiler from that member's `rust-toolchain.toml`.
Git sources in root and member manifests must select an exact commit. For direct Git requirements in a workspace,
use `name @ git+https://host/repository.git@<full-lowercase-commit>`. A branch, tag or bare `.git` URL can move
between updates. The updater checks these references before changing a manifest or lockfile, including requirements
in optional profiles, dependency groups, resolver metadata and build dependencies. Use literal direct URLs so the updater
can check the source before uv expands environment variables. The same check covers the nearest `uv.toml` or `[tool.uv]` configuration inherited from a parent directory.

Candidate resolution retains named uv indexes, marker-split
package source mappings, explicit-index isolation, overrides, constraints, build
constraints and supported native resolver/build/authentication settings. The updater retains artifact hashes declared
on build constraints through resolution and synchronization. The inventory reports these constraints against the
isolated build, which can use a different version from the project lock. Current managed versions are lower bounds,
including when an override selects a version.
Runtime pins and group inclusion relationships remain consumer-owned. Named-index
credentials continue to use uv's environment/keyring configuration; they are not
converted into requirements or printed by the updater. Relative local index
URLs and `find-links` remain relative to the consumer project.

Pin discovery supports registry requirements and named-index sources with
optional platform markers. Absolute local wheel/sdist source files are also
retained for isolated artifact evaluation; their fixed pins are not upgrade
targets. Exact development Git sources require an uncredentialed HTTPS repository
URL and a full lowercase 40-character `rev`. A package below the repository root
can also specify a normalized, relative POSIX `subdirectory`. Branches, tags,
markers, groups and extra scopes are unsupported. These packages retain their
version requirements, extras, repository, commit and package directory
through candidate resolution, full-lock refresh and synchronization, including
when inherited through `tooling`. They are not registry upgrade targets, even
when the registry has the same version. Development Git pins remain prohibited
at release acquisition, evidence and publication boundaries.

### Selecting additional Cargo minimums

If a separately locked crate shares the compiler and minimum Rust version,
list its project name from `dependency-sources.toml` in `pyproject.toml`.
See the [configuration, preview and verification commands](../README.md#inherit-the-shared-rust-compiler).

The list accepts distinct secondary Cargo project names. The root is already
included. A `cargo-owner` relationship alone leaves the helper's minimum
unchanged. Both standalone adoption and Python dependency updates change
existing `package.rust-version` and `workspace.package.rust-version` strings.
A member using `rust-version.workspace = true` must inherit from a selected
workspace. The member keeps that reference and the owner is updated once.

An explicit `msrv` in `clippy.toml` or `.clippy.toml` beside a selected
manifest must agree with the target compiler, even when Git ignores the
Clippy file. Adoption stops on a conflict and leaves Clippy configuration
untouched. When Clippy should follow Cargo,
remove the duplicate setting so [Clippy reads Cargo's rust-version](https://doc.rust-lang.org/clippy/lint_configuration.html#msrv).
Otherwise align the explicit setting before adoption.

### Automatically adopting a published supplier

Automatic adoption runs the updater from the consumer's locked `tooling` group.
Merge the matching template's `shared-python-*` and `update-python-dependencies`
recipes and `supplier_update` setting into the Justfile. In `dependency-sources.toml`,
declare the exact published package pin from the main project's manifest and
lock. This example uses a single Python project at the repository root.

```toml
schema = 1

[projects.python]
ecosystem = "python"
directory = "."
release-owned = ["."]

[sources.tooling]
project = "python"
package = "research-repo-tools"
version = "0.3.1"
```

Set `supplier_update := "tooling"` to select that entry. Run
`just shared-python-plan` without a version to preview the source, manifest,
lock and any [declared workflow edits](#reviewing-supplier-workflow-pins).
After review, run `just shared-python-update auto ID` with the printed plan ID.
The ID is required even for a source update without workflow declarations.
An explicit version always selects the standalone bootstrap.

For routine maintenance, `just update-python-dependencies` checks for a newer
compatible release. `just update` includes the same check. With the setting
above, the recipe runs `deps update-python --all-projects --adopt-supplier tooling`
in an isolated environment.
For the first upgrade from v0.3.0, follow the
[migration instructions](migration.md#upgrading-from-v030-to-v031).

In v0.3.1 the main project's supplier requirements must be unmarked exact
`==` pins. An environment marker on one of those requirements stops adoption
before the PyPI lookup. To express a Python floor for the entire tooling group,
set `tool.uv.dependency-groups.tooling.requires-python` in `pyproject.toml`.

For a registry pin, the updater checks the newest stable, non-yanked PyPI release
above that pin that supports the running interpreter and the Python range
declared where the supplier is used. For a workspace, the updater intersects
every explicit `project.requires-python` from the root and its members. If
all omit it, the updater uses its default of `>=3.15`. A dependency group's
Python constraint narrows that shared range for its declaration.
Workspace adoption refreshes the shared lock with native uv and
retains exact development pins other than the supplier. The workspace root and
member manifests participate in rollback. The standalone pin resolver continues
to require an independent project. uv resolves the selected candidate and stops
the update on a resolution failure. If exact registry verification confirms a
candidate was yanked, the updater checks the next eligible release. For an exact Git SHA,
the updater applies the same Python compatibility check and uses the signed
promotion proof below, including releases of the same version as the development
pin. If there is no eligible release, it retains the original source and
continues normal dependency maintenance. Provider and integrity errors stop
the update. An absent, null or empty upload
`requires_python` declares no interpreter restriction. A malformed constraint
or an upload without a boolean yank status stops the update.

Successful adoption updates the source declaration, exact manifest requirement,
registry lock, and installed distribution in one recoverable update. Included
groups and extras stay selected and the resolved release supplies any inherited
Python-tool pins. Set `--source-policy dependency-sources.toml --selection tooling`
on isolated recipes and workflows that can trust the same declaration. For
release controllers using an independently reviewed source, verify their exact
selector through that controller's approval process.

### Reviewing supplier workflow pins

Use the [job declarations in the README](../README.md#keep-workflow-pins-on-the-supplier-release)
with the matching Justfile and `python-bootstrap.py`. Each entry selects a
single workflow and job. Other jobs keep their own policy. Leave a supplier
call out of competing Actions update groups. Keep the consumer's approval
and allowlist checks in place.

- `runner = "uvx"` selects one checkout-free job with a SHA-pinned
  `astral-sh/setup-uv` and one literal `with.version`. The version follows
  `tool.uv.required-version` in the main manifest. Omit `version-file`,
  `python-version` and `python-arch` from the setup step so its inputs
  cannot override the versions or architecture used by the isolated probe.
  Keep `UV_*`, `PYTHON*`, `CONDA_PREFIX` and `VIRTUAL_ENV` out of the
  workflow, job, job container and signer step environments. The check
  includes Docker `--env` and `-e` options. Use literal container options
  without `--env-file` so the planner can verify them offline.
  Run the signer in the runner's temporary directory. The command starts with
  `uvx --no-config --isolated --managed-python`, takes a UTC
  `--exclude-newer` and `--from research-repo-tools==X.Y.Z`, and invokes
  `python -I`. A literal `--python 3.15` selector is optional. In a literal
  `run: |` block, end the command with `python -I - <<'PY'` and put
  `PY` on its own line after the Python body. Shell continuations may
  separate the uvx options. For a custom `shell`, end the command with
  `python -I "{0}"` and put Python in `run`. Extra interpreter arguments
  or commands after the closing delimiter stop the update. Only the three
  pins change.
- `reusable` names a workflow in `acgetchell/research-repo-tools/.github/workflows/`.
  The selected job must already call it by full commit SHA with an inline
  version comment. The updater checks the published release, peels annotated
  tags, verifies the commit's package name and version and checks for
  `workflow_call`. A different commit already labeled with the target
  release requires manual review.

The cutoff is the first whole UTC second after the last verified PyPI upload,
including the wheel and source archive. A separate probe uses the pinned uv
outside the checkout to resolve that requirement and check the installed
distribution. It never runs the workflow script. These online checks may
populate uv caches and download interpreters.

Run `just shared-python-workflows-check` (`toolchain supplier-workflows-check`)
for a read-only comparison with the current exact published package pin.
Drift prints a diff and returns nonzero. Invalid targets or failed resolution
also return nonzero. The check does not search for a newer release.

For [automatic adoption](#automatically-adopting-a-published-supplier),
`just shared-python-plan` runs `deps update-python --adopt-supplier SOURCE --dry-run`.
Use `just shared-python-update auto ID` to pass `--apply-plan ID` for that source.
This can repair a stale workflow even when the package is current.
Approval covers the selected project's manifest and lock, including when
they live in a subdirectory.
If no release qualifies for a Git pin, the preview reports retention and
issues no ID. Ordinary maintenance leaves the workflow pins unchanged.
Run `just update-python-dependencies` separately for general upgrades and
inherited Rust settings.

For standalone adoption, `just shared-python-plan VERSION` runs the selected
release. Pass the preview's ID to `just shared-python-update VERSION ID`.
Both CLI paths require a reviewed plan ID before changing workflows. An
ordinary update that would edit a workflow stops before publication. A changed
target or candidate requires a new preview. Missing, ambiguous and aliased
targets are rejected. Unrelated comments, permissions, anchors and line
endings are preserved. Caught failures restore the published files and
environment through the existing adoption recovery path.

### Promoting an exact development pin

From an external installed RRT version that supports promotion, run
`research-repo-tools --root ROOT deps update-python --promote tooling`, where
`tooling` names the Git source in `dependency-sources.toml`. The policy, uv
source override, and lock must agree on the exact repository and commit. Add
`--promotion-versions SPEC` to restrict eligible PEP 440 versions or
`--promotion-prereleases` to include prereleases.

Promotion considers non-yanked PyPI releases at or above the locked version,
newest version first. Candidates must support the running interpreter and the
Python range of the project or dependency group declaring the package.
Promotion requires each distribution's
published bytes to match its signed GitHub release-promotion evidence from
the declaring repository. The signed commit must equal or descend from the
Git pin. Upload dates and version numbers alone cannot establish containment.
The supported publisher uses `.github/workflows/prepare-release.yml` and
retains its `release-attestation.json` asset. A missing eligible release
retains the pin and reports why. Provider or proof errors fail the command.

The updater resolves a private candidate using uv's ordinary source-build
policy, then applies the source declaration,
manifest pins and registry lock together and recreates the selected project
environment. Failed synchronization or installed-byte verification restores
the exact previous declarations and environment. Close consumers of the
environment before applying. As with Python adoption, the rollback applies
to caught failures and requires exclusive access during the update.

To keep an isolated recipe or workflow aligned, point the bootstrap at the
same trusted declaration using `--source-policy dependency-sources.toml
--selection tooling`. The composite `run-tooling` Action accepts
`source-policy` and `selection` inputs. A release-intent invocation still
requires a published version. Keep the source policy under the release
controller's trust boundary, and preserve independently supplied release
assertions and the existing provenance gates.

### Reading the aggregate update report

After all Python locks and environments succeed, the report lists each manifest path, field, requirement and
selected lock versions, including inactive platform branches. Use the entries for a package across groups, extras,
`tool.uv` constraints and overrides to find its controlling declarations. Included groups name their declaration site.
An isolated build backend has its own requirement. An exact backend matching a `build` group pin advances with it.
Other backend constraints apply during isolated builds. In RRT itself, the update also advances the exact tool versions
in the published `python-tools` profile. Consumers inheriting that profile take its versions from their installed supplier.

The narrow `deps update-python` command updates simple exact registry pins declared directly in `dev`.
The recipe uses `--all-projects` to apply the broader inventory and synchronize the environments. Both respect fixed sources
and externally verified pins. The aggregate reports the owner of a retained verified pin in `dependency-sources.toml`.
An incompatible versioned wheel member requires reviewed external-build evidence before the environment can be updated.
The tool-update stage reconciles uv through its installation owner. A resolved lock and successful environment sync precede
the advisory audit. An advisory identifies an affected package and version. A failed advisory service or incomplete scan
leaves the audit outstanding even when the update completed.

### Updating independent Python projects

For independently locked projects, relative paths, source directories, nested workspaces, floating or conditional Git, direct URL, group/extra-scoped
sources, scoped override tables, dynamic dependencies, legacy uv dev dependencies
and conflicting-group policies are rejected before writes. Use explicit uv
maintenance for those forms; the updater never falls back to PyPI to bypass them.

Every retained lock package, including transitive dependencies and inactive
platform branches, is checked for decreases before synchronization. Changed
marker partitions reject when an upgrade cannot be proved; intentional downgrades
need separate maintainer review through uv. The guard accepts subdivisions of categorical platform and implementation markers
when the new branches cover every former platform at the same or a higher version. All selected
Python manifests and locks roll back on candidate, apply, lock or sync failure.
After Python synchronization verifies the workspace manifests, Rust adoption
preserves any later edits to those files if it fails. Rollback restores a manifest
that RRT updated only while it still contains the bytes RRT wrote.
If synchronization had started, the updater restores existing environments from
their original locks and removes newly created environments. If a preserved edit
prevents recovery against the original declarations, the updater reports the
existing environment that needs resynchronization. Recovery failures
remain failures with actionable diagnostics and retained file backups where
needed. This is caught-failure recovery, not crash atomicity or concurrent-writer
coordination; avoid simultaneous edits or environment use during updates.

Declare additional independent uv projects when a tool needs its own environment:

```toml
[tool.research-repo-tools.deps]
python-projects = ["tooling/scanner"]
```

The shared `deps update-python --all-projects` command upgrades each declared
project's lock, validates all locks, then synchronizes each project's own `.venv`.
Additional projects update their eligible group pins and keep their runtime requirements.
They use their own Python version and default dependency groups. Give each one a
compatible `.python-version`; uv workspace members share their workspace lock
and must not be listed as independent projects. No directories are discovered
automatically. To adopt this workflow in an existing repository, upgrade its
shared-package pin, merge the packaged `update-python-dependencies` recipe, and
declare its extra projects. Installing the package does not rewrite copied recipes.

For Semgrep adoption, request the shared package's `semgrep` extra in the root
locked dev environment and adopt its shared compatibility overrides before
locking. Both scanner and wrapper use the common Python 3.15 baseline. The
shared extra declares compatible stable versions and the consumer lock selects
the exact version. Adoption appends missing entries to
`tool.uv.override-dependencies`, preserving existing spelling, order, comments
and line endings. Reconcile conflicting pins before applying the plan.

When adopting RRT v0.3.6, the shared extra requires Semgrep 1.188.0 or later
in the 1.x series. In the consumer's adoption PR, remove the former shared
overrides for the OpenTelemetry API, SDK, OTLP HTTP exporter, and requests and
threading instrumentation from `tool.uv.override-dependencies`. Review any
independent constraints needed by the consumer's own telemetry code.
When upgrading to the shared extra that requires Semgrep 1.189.0 or later,
remove the former shared pywin32 override. Semgrep now declares the Windows pin
itself. Remove calls to `just semgrep-setup` from consumer workflows and delete
the copied recipe. Normal setup installs the scanner, and scans verify its version.
Keep the manifest and refreshed lock together in the adoption PR.

Run `just update-python-dependencies` followed by the
consumer's fixture and production scan recipes to verify a scanner update. Replace
nested `tooling/semgrep` launches with direct wrapper calls, remove redundant
scanner projects only when they have no other consumers, and update lockfile
audit lists accordingly. Merge changed exported Just recipes and run focused
consumer integration checks before deleting version-guarded adapters. See
[representation, extraction and retention migration](RUNNING_CHECKS.md#rust-documentation-scans). Consumer recipes can remain thin:

```just
semgrep-check:
    uv run --locked --group dev research-repo-tools semgrep check-fixtures --rust-docs

semgrep-scan:
    uv run --locked --group dev research-repo-tools semgrep scan --include '*.rs' --include '*.md' --rust-docs

validate-native configuration *names:
    uv run --locked --no-active --managed-python --project . --group dev research-repo-tools toolchain run -- research-repo-tools validation run "$@"
```

Other independent tools can continue to use explicitly declared Python projects.
When upgrading an older consumer, reconcile copied recipes and audit lock
selection, then run focused integration checks against its exact published pin
before removing local source-index or audit workarounds. See
[release availability](../README.md#release-availability) for features that still
require a supplying release.

### Updating Cargo dependencies

For Rust projects, pin `cargo-edit` to an exact version in the managed Cargo tool
table (for example, `cargo-edit = "0.13.13"`) and keep the compiler pinned in
`rust-toolchain.toml`, then run `just setup` to install and verify the declared tool.
For both `cargo upgrade` and direct `cargo-upgrade` invocations, `toolchain run`
rejects missing or non-exact `cargo-edit` declarations even when an unmanaged copy
is on PATH. The default Cargo recipe upgrades
requirements with incompatible releases allowed, then updates `Cargo.lock`.
It skips Cargo when the root has no `Cargo.toml`, keeping Python-only consumers
supported. Additional resolution roots and coupled dependency exclusions belong
in the consumer's `update-cargo-dependencies` recipe. When merging the template,
preserve those decisions; the aggregate calls that recipe by name. For example:

```just
update-cargo-dependencies:
    uv run --locked --only-group tooling --inexact research-repo-tools toolchain run -- \
        cargo upgrade --incompatible allow --exclude coupled-a --exclude coupled-b
    uv run --locked --only-group tooling --inexact research-repo-tools toolchain run -- \
        cargo upgrade --manifest-path "fixtures/extra root/Cargo.toml" --incompatible allow
    uv run --locked --only-group tooling --inexact research-repo-tools toolchain run -- cargo update
    uv run --locked --only-group tooling --inexact research-repo-tools toolchain run -- cargo update --manifest-path "fixtures/extra root/Cargo.toml"
```

Exclusions apply to requirement upgrades; lock resolution still follows all
declared constraints. Keep the required order of these commands and retain
consumer checks for coupled dependencies and additional manifests. Review both
manifests and lockfiles after updating. See [update adoption](migration.md#dependency-and-tool-update-adoption)
for superseded policies and consumer integration requirements.

### Upgrading uv and managed tools

`just update` reconciles the uv pin before running the dependency recipes.
If Homebrew has already upgraded uv, it records the installed stable version
in `[tool.uv].required-version` and proceeds. For other external package managers
such as WinGet, pipx, or MacPorts, upgrade uv with that manager and run
`just update`. A matching pin needs no edit. An older external uv must reach
the pinned version before the update can continue.

`just update-uv --dry-run` previews the change. When Homebrew uv matches or
trails the project pin, the recipe runs `brew upgrade uv` after verifying ownership.
A matching standalone or `uv tool` receipt selects the native upgrade command.
For `uv tool`, the updater verifies the entrypoint, interpreter and retained
requirement constraints before publishing the resulting pin.
Other checkouts sharing that uv may also need their pins reconciled. If writing
the pin fails after a successful upgrade, fix the cause and rerun the update.

`just update-cargo-tools` upgrades declared managed Cargo tools and release
binaries. Preview exact candidates with `toolchain upgrade --dry-run`. The
updater selects stable, non-yanked Cargo releases and stable upstream binary
releases. It retains equal-precedence versions and never downgrades. It checks
Cargo compatibility by building the exact release with
`cargo install --locked --profile release --version =VERSION`. Change Rust compiler pins separately.

Candidates install in separate managed directories. All selected executables
must verify, including unchanged versions. Repair a missing current installation
with setup. A failed upgrade keeps the old pins and installations usable, and a
successful candidate can be reused on retry. Pin publication detects concurrent
configuration edits and preserves comments, line endings, permissions and symlink
targets. Dotted and quoted keys are supported. Expand inline tables to standalone
assignments before upgrading.

### User-installed tool updates

A machine-configuration repository can use the same dependency commands while
owning its user-wide Cargo installations. Keep the shared package's exact pin in
the `tooling` group, included by `dev`, and map only the Just pins the repository
owns:

```toml
[tool.research-repo-tools.deps.tools]
nextest_version = "cargo-nextest"
uv_version = "uv"
```

Merge these thin recipes into the repository's existing update workflow:

```just
# Validate the selected uv executable's stable X.Y.Z version output.
check-uv:
    uv run --locked --only-group tooling --inexact research-repo-tools deps check-uv

# Upgrade user-installed Cargo packages before reconciling the owned Just pins.
update-cargo-tools:
    cargo install-update --all --locked
    uv run --locked --only-group tooling --inexact research-repo-tools deps update-tools

# Advance eligible dependency pins, then upgrade and sync all declared Python projects.
update-python-dependencies:
    uv run --locked --only-group tooling --inexact research-repo-tools deps update-python --all-projects
```

`cargo install-update` requires the separately installed `cargo-update` package.
Its `--all` scope covers the user's Cargo installations; `--locked` retains each
tool's published dependency resolution. A failed Cargo upgrade stops before pin
reconciliation. Successfully upgraded tools remain installed and can be reconciled
on retry. `deps update-tools` reads `cargo install --list` and the selected uv
version, validates every mapped assignment, and updates only those Just pins.
It does not install tools; `--dry-run` previews the pin changes.

`deps check-uv` validates stable version syntax; it does not install uv or assert
equality with a Just pin. Python pin updates preserve intentional ranges, markers,
extras, group includes, and exact local builds such as `engine==1.0+cpu`.
If a group resolves multiple versions of one managed
pin, the updater reports the ambiguity and restores the original manifest and lock.
Even when no direct pin changes, the recipe still upgrades the full lock and
synchronizes `dev`.

Shell bootstrap, Homebrew, stow, and machine-wide update ordering remain consumer
policy. The standard research-project template continues to use isolated managed
Cargo installations through `toolchain upgrade`.

#### Mixed installation owners on Linux and macOS

Declare Homebrew ownership explicitly for mapped user tools. Tools without an
owner entry retain the verified Cargo-inventory contract; a working PATH binary
does not establish ownership. The selected executable must resolve into the
formula prefix and agree with Homebrew's installed inventory before reconciliation:

```toml
[tool.research-repo-tools.deps.tools]
nextest_version = "cargo-nextest"
format_version = "dprint"

[tool.research-repo-tools.deps.tool-owners]
cargo-nextest = "cargo"
dprint = "homebrew"
```

For prebuilt dprint and rumdl, migrate their pins to the managed release-binary
table and remove the corresponding Cargo declaration or Just variable. The
managed store verifies upstream release URLs, SHA-256 digests, and executable
versions before publishing pins. Just remains supplied by the shared package's
exact `rust-just` dependency; remove competing Just pins when adopting this model.

```toml
[tool.research-repo-tools.toolchain.binaries]
dprint = "0.60.1"
rumdl = "0.2.78"
```

Both tools support x86_64/aarch64 macOS and glibc Linux, plus x86_64 Windows;
dprint also supports Windows ARM64. Missing release assets or checksums fail.
Use the explicit Cargo declaration for rumdl on Windows ARM64.

Keep a machine's Homebrew/Brewfile policy conditional in its own recipe. This
example composes the portable stages without invoking shell setup:

```just
update: update-platform update-tools update-dependencies

update-platform:
    if [ "$(uname -s)" = Darwin ]; then brew update && brew upgrade && brew bundle; else echo "Skipped Homebrew/Brewfile stage: macOS policy only"; fi

update-tools: update-uv update-cargo-tools

update-uv *args:
    uv run --no-config --no-sync --no-python-downloads research-repo-tools deps update-uv "$@"
```

Linux needs no Homebrew. Retain the existing dependency recipes, Cargo exclusions,
and additional manifests. User-wide Cargo upgrades remain an explicit consumer
choice. Updating never installs Homebrew or invokes shell/bootstrap setup.
`just update-uv --dry-run` identifies the selected installation owner and operation
and previews project-pin reconciliation without upgrading or writing. The native
owner determines the available upgrade within its retained constraints;
`toolchain upgrade --dry-run` previews exact managed Cargo/prebuilt targets, and
`deps update-tools --dry-run` previews verified user-tool pin reconciliation.
Missing tools and externally managed uv versions below the project pin fail. After a package-manager failure,
completed installations remain; dependent recipes stop. Repair the reported cause
and retry. There is no transaction across managers.

## Actions allowlists and opt-in pin updates

The consumer's committed GitHub selected-actions payload is the sole allowlist.
Use the strict payload with `github_owned_allowed: false`, `verified_allowed:
false`, and `patterns_allowed` containing exact identities with either `@*` or
`@<40-hex-SHA>` ref constraints. For example:

```json
{
  "github_owned_allowed": false,
  "verified_allowed": false,
  "patterns_allowed": [
    "actions/checkout@*",
    "example/publish-auth@0123456789abcdef0123456789abcdef01234567"
  ]
}
```

Wildcards in identities, owner-wide exemptions, duplicate JSON fields, and other
policy shapes fail. Tags, branches, short SHAs, and other ref patterns are not
supported as policy constraints. Repository identity matching ignores case;
nested paths match exactly, including case. A repository entry does not also
approve its subpaths or reusable workflow paths. Full SHA hex is compared without
case distinctions. Exact-SHA entries reject any other commit, branch, or tag;
`@*` entries keep accepting any supported ref for their exact identity. Entries
are alternatives: an `@*` entry for the same identity also permits refs beyond
an exact-SHA entry. Retain only the reviewed commits for a restricted identity.

Merge the packaged `workflow-allowlist-check` recipe, pointing it at that existing
policy, then add it to the consumer's check/CI gate:

```just
workflow-allowlist-check:
    uv run --locked --group dev research-repo-tools actions allowlist --policy .github/settings/allowed-actions.json .github/workflows
```

```sh
just workflow-allowlist-check
```

The checker reads explicit files or YAML directories and inspects
`jobs.<id>.uses` calls, workflow steps, and `runs.steps[*].uses` in composite
action metadata (`runs.using: composite`). To include a consumer's composite
actions, append the existing `.github/actions` directory (or explicit metadata
files) to the inputs in both the allowlist and update recipes. Inputs must be
workflows or composite metadata; JavaScript/Docker action metadata and documents
mixing workflow `jobs` with action `runs` fail. Quoted/folded scalars and aliases
are supported; alias findings point to the anchor. Duplicate/merge mappings and
recursive aliases fail with file/line diagnostics. Local `./` actions,
same-repository `$/` references, and `docker://` containers are outside this external policy. Keep actionlint for
workflow schema and zizmor for full-SHA pinning/security; no repository settings
are changed. Consumers can delete their generic YAML allowlist checker after
pinning a published version with this capability and validating their own policy.

Action updates require separate, explicit opt-in targets in
`.github/action-updates.toml` (also available as the `action-updates.toml` template):

```toml
[actions]
"actions/checkout" = "latest"
"owner/repo/subpath" = "v2.1.0"

[consistency]
actions = ["actions/checkout", "owner/repo/subpath"]
```

The optional `[consistency]` list declares exact identities that must use the
same full commit SHA and version comment everywhere in the selected inputs.
`actions check` requires a nonempty list. Checked identities need not be update
targets. When a checked identity also has an explicit `[actions]` tag, its
comment must match that tag exactly, including the `v` prefix. `latest` remains
an update selector: the check does not resolve it, contact GitHub, invoke `gh`,
or verify that a tag actually names a SHA. Compatibility inventories are used
only by the updater.

### Actions pin consistency

Merge the following recipes from the pinned template. For workflow-only projects,
keep the default `.github/workflows` input. This example also selects a composite
action. Quote each path separately and enable positional arguments so both
preview flags reach the updater.

```just
set positional-arguments

actions_inputs := quote(".github/workflows") + " " + quote(".github/actions/setup-just/action.yml")

actions-check:
    uv run --no-sync --no-python-downloads --offline research-repo-tools actions check --policy .github/action-updates.toml {{ actions_inputs }}

update-actions *args:
    uv run --locked --only-group tooling --inexact research-repo-tools actions update --policy .github/action-updates.toml {{ actions_inputs }} "$@"
```

After setup, add `actions-check` to the consumer's `check` prerequisites. It uses
the installed environment offline. Keep lock validation in the normal gate.

The read-only check uses the same YAML parser and input expansion as the updater.
It returns nonzero for drift, malformed selected pins, or absent declared
identities. Drift reports both source locations and their SHA/comment pairs;
malformed pins report file and line; absent identities name the configured
scope. Repository names and SHA hex ignore case, while nested paths and version
comments match exactly. Inline comments may retain trailing explanations, which
do not participate in comparison. Read-only inspection supports aliases at their
anchor locations; pins require inline version comments, so folded/block scalars
are rejected. Keep the allowlist and zizmor gates for their separate policies.
This offline check is distinct from `update-actions --check`, which resolves
upstream versions and checks whether updates are available.

### Pin Actions from the same release

When two subpaths in one repository must come from the same release, add a
release group to `.github/action-updates.toml`. List each identity in
`consistency.actions` and pin each update target to the group's tag.
Replace the example tag and commit with the reviewed tag and its peeled commit.

```toml
[actions]
"owner/repo/init" = "v1.2.3"
"owner/repo/analyze" = "v1.2.3"

[consistency]
actions = ["owner/repo/init", "owner/repo/analyze"]

[[consistency.releases]]
actions = ["owner/repo/init", "owner/repo/analyze"]
tag = "v1.2.3"
commit = "0123456789abcdef0123456789abcdef01234567"
```

Run `just actions-check` to compare the workflow pins with that tag and commit
offline. On update, the updater resolves the upstream tag and checks its peeled
commit before writing.

### Previewing and applying Actions updates

`latest` selects GitHub's published stable release and permits major upgrades.
An explicit stable version tag restricts the target. GitHub CLI (`gh`) is required
for read-only release/tag lookup, including private repositories. Annotated tags
are peeled to full commit SHAs. Existing selected references must already use
full SHAs and ordinary version comments, such as `# v1.2.3`; the updater retains
subpaths, quote style, trailing comment text, other source bytes, and line endings
in both workflows and composites. Selected references must be ordinary single-line
scalars; folded references remain supported for allowlist checks only.
Unsupported scalar forms, selected pins in aliased scalars or collections, missing targets, or lookup
failures abort before publication. References outside the selected identities
appear as skipped in the report. Unrelated YAML aliases, such as repeated
receipt-upload inputs, retain their original bytes.

Pin updates do not modify the selected-actions JSON. When an identity has an
exact-SHA approval, review and update that approval deliberately alongside an
authorized pin change, then run the allowlist gate. A mismatch reports the
permitted commits without suggesting a wildcard exemption.

Merge the packaged `update-actions` recipe and review the report before applying:

```sh
just update-actions --dry-run
just update-actions --check
just update-actions
```

Preview/check reports include action identity, location, old/new full SHAs, and
old/new version comments. `--check` returns nonzero if updates are needed;
`--dry-run` returns zero for a valid preview. Unchanged targets are no-ops.
To include this stage in deliberate maintenance, opt in by changing the aggregate
to `update: update-tools update-dependencies update-actions`. Actions compatibility
then checks the final tool and Python dependency pins. Keep Dependabot's
scheduled PR review policy in the consumer; this command neither enables nor
disables it. Review overlapping proposals before merging.

### Preparing a coupled Dependabot proposal

Include both workflows and composite actions in `actions_inputs`. Take the tag
and full commit from the Dependabot diff. Use one `--candidate` per action or
reviewed release group to preview them together. This example takes the two
proposed SHAs from `SETUP_UV_SHA` and `CODEQL_SHA`.

```sh
just update-actions --dry-run \
  --candidate "astral-sh/setup-uv@v10.4.1=$SETUP_UV_SHA" \
  --candidate "github/codeql-action@v4.39.5=$CODEQL_SHA"
```

The selector can name an exact `[actions]` key, a group member, or the
repository of a single declared group. Selecting a member includes its whole
group. The updater resolves the exact stable `X.Y.Z` or `vX.Y.Z` tag, peels
annotated tags, and compares the commit with the optional proposed SHA. For
CodeQL, use the Action tag (such as `v4.39.5`). The repository also publishes
separately named `codeql-bundle-...` tags for the analysis bundle.

Review the unified diff for all selected pins, explicit targets, and the
reviewed tag and commit. A `latest` selector stays in the policy for future
updates. Copy the printed plan ID into `PLAN_ID`, then apply in the same checkout.

```sh
just update-actions --apply-plan "$PLAN_ID" \
  --candidate "astral-sh/setup-uv@v10.4.1=$SETUP_UV_SHA" \
  --candidate "github/codeql-action@v4.39.5=$CODEQL_SHA"
just actions-check
```

Apply rechecks the tag, scanned file inventory, and policy and workflow bytes.
A newer release leaves the candidate intact. If a tag moves or an input
changes, review a fresh preview. Replaying a plan on its exact completed state
changes zero files.

Keep Dependabot security alerts and security updates enabled. Maintainers can
commit the reviewed files to a routine version PR using their usual permissions.
Keep PR approval, publishing credentials, and write access with the consumer's
existing review and release process.

### Checking wrapper compatibility

Prefer the shared direct zizmor scanner, with one scanner pin. A retained
`zizmorcore/zizmor-action` fails maintenance unless its upstream support inventory
is explicitly checked, including when that wrapper is outside the update targets:

```toml
[compatibility."zizmorcore/zizmor-action"]
path = "support/versions"
tool = "zizmor"
```

The tool version comes from its existing exact Cargo/prebuilt, Python-group, or
mapped Just declaration. Conflicting authorities fail. The inventory at the
candidate or retained SHA must contain that version in the first column of a
plain version list (optional opaque columns, comments/blank lines and `latest`
are allowed; duplicate or unsupported entries fail). This avoids an embedded compatibility
table. Other wrappers may opt into the same contract. This detects absent version
support, not every possible runtime incompatibility; retain focused consumer CI.

## Development pins and release dependencies

For development or CI, select a reviewed commit on the tooling repository's main
branch. Set `X.Y.Z` to the version declared at that commit, preserve the required
extras, and lock and sync the manifest.

```toml
[dependency-groups]
tooling = ["research-repo-tools[python-tools]==X.Y.Z"]
dev = [{include-group = "tooling"}]

[tool.uv.sources]
research-repo-tools = {git = "https://github.com/acgetchell/research-repo-tools.git", rev = "FULL_40_CHARACTER_SHA"}

[tool.research-repo-tools.release]
published-dependencies = ["research-repo-tools"]
```

Keep isolated invocations on the same source. Export the matching bootstrap helper
alongside the Justfile. Use `--github acgetchell/research-repo-tools --commit FULL_40_CHARACTER_SHA`
for rehearsal. For a release, remove the Git override, pin the supplying PyPI
version in the consumer and controller, refresh the lock and verify the transition.

```sh
just templates python-bootstrap.py --output python-bootstrap.py
just tooling-run --version 0.3.1 --release-intent --arguments-json '["release","dependencies"]'
```

In Actions, install uv first and replace the placeholder with the reviewed full
commit for the indicated release.

```yaml
- uses: acgetchell/research-repo-tools/.github/actions/run-tooling@FULL_40_CHARACTER_SHA # v0.3.1
  with:
    version: '0.3.1'
    release-intent: 'true'
    arguments: '["release", "dependencies"]'
```

For development, supply `github` and `commit` in place of `version` and omit
`release-intent`. Use `extras` for optional dependencies. Run `just release-dependencies`
before release measurements and pass `--release-intent` to preparation and acquisition.
Revalidate any evidence affected by the pin transition. See the [wrapper's lookup
and credential rules](dependency-provenance-api.md#python-api-and-boundaries)
or [install a dedicated locked release runtime](INSTALLING.md#reproducible-isolated-release-runtimes).

## Verified dependency sources

Export the scaffold with `just templates dependency-sources.toml --output dependency-sources.toml`.
Declare each Python/uv or Cargo project and its release-owned directories at
the checkout root. For example, select an upstream crate at an exact GitHub
commit for development.

```toml
schema = 1

[projects.rust]
ecosystem = "cargo"
directory = "."
release-owned = ["."]

[sources.upstream]
project = "rust"
package = "upstream-crate"
github = "owner/repository"
commit = "0123456789abcdef0123456789abcdef01234567"
```

Preview with `just dependency-source upstream`, then apply the reviewed changes
with `just dependency-source upstream --apply`. Synchronize the native environment
and run the consumer checks. After upstream publication, replace `github`, `commit`
and any source `directory` with an exact `version`. Repeat the preview, apply
and checks before running `just release-dependencies`. In the run-tooling Action,
the corresponding arguments are `["deps", "source", "upstream", "--apply"]` and
`["release", "dependencies"]` (with release intent).

Release dependencies use PyPI or crates.io by default. Only dependency-free
checkouts can omit the policy. Workspace membership and source overrides require
an explicit declaration. The older `published-dependencies` setting adds checks.

For a wheel supplied by a named explicit uv index, add an exact package and version
to the owning Python project's `index-sources` in `dependency-sources.toml`:

```toml
[[projects.fixture.index-sources]]
package = "torch"
version = "2.15.0+cu134"
index = "pytorch-cu134"
url = "https://download.pytorch.org/whl/cu134"
artifact-hosts = ["download-r2.pytorch.org"]
```

In `pyproject.toml`, declare the same named `[[tool.uv.index]]` with `explicit = true`
and select it for `torch` under `[tool.uv.sources]`. For conditional sources,
add `marker` to each policy entry and its uv source mapping. Give each supported
variant its exact index, local version label if applicable, and permitted artifact
hosts. When several platforms use the same version from the same index, declare
it once with a combined marker. Every locked variant of a selected package must match an explicit pin.
Other packages continue to use PyPI. [Release verification and limits](dependency-provenance-api.md#registry-and-lock-verification)

The first `release-owned` directory identifies the package being released;
additional directories must be declared workspace members that are private
(`publish = false` for Cargo, `tool.uv.package = false` for Python). Ownership
must remain inside the declared project. External path dependencies cannot gain
release ownership through a dependency declaration. Separately published
workspace packages require upstream-first publication and registry dependencies
before the dependent release. The package being released has no circular
requirement to exist in its registry already.

To include a standalone Cargo fixture or benchmark in the same verification,
name its enclosing Cargo project as the owner:

```toml
[projects.rust]
ecosystem = "cargo"

[projects.roundtrip]
ecosystem = "cargo"
directory = "tests/fixtures/roundtrip"
cargo-owner = "rust"
```

The helper must have its own `[workspace]`, `Cargo.lock`, and
`publish = false`. Its direct relative path dependency must identify the
enclosing project's root package. The verifier checks both package identities
and verifies the helper's registry lock and native metadata separately. The
owner's release graph keeps its own lock and ownership boundary.

A preview verifies the selected upstream identity, copies the consumer to a
disposable directory, preserves dependency aliases, extras/features, dependency
kinds, target conditions and workspace inheritance, then asks uv or Cargo to
reconcile the native lock. Cargo previews require the candidate workspace's
`Cargo.lock`. Remove `resolver.lockfile-path` from project and Cargo home
configuration and their includes. Unset `CARGO_RESOLVER_LOCKFILE_PATH`.
A relative `CARGO_HOME` is resolved from the selected project directory and
keeps that location when Cargo runs in a temporary directory. Both locations
must have valid configuration. Required includes must exist and include chains
must be acyclic. A missing optional include that appears later invalidates the
preview.

The preview prints the complete manifest/lock diff. Resolution
may populate native caches; it does not synchronize the normal environment.
Apply rechecks provider evidence and original input bytes before a recoverable
multi-file publication. Failed resolution leaves the checkout unchanged; a
publication failure rolls back, and an incomplete rollback reports retained
backup paths. Inspect those backups before retrying. Concurrent edits require a
new preview. No source transition upgrades tooling or publishes a package.
The planner includes ignored and untracked inputs, up to 10,000 inventory
entries. Manifests, policy, locks and resolver configuration have a 32 MiB
per-file and 128 MiB aggregate memory limit. Other files, including retained
benchmark evidence, stream into the disposable checkout in 1 MiB chunks.
The planner records SHA-256 over the copied bytes and rechecks those files
before applying the transition. The disposable checkout needs disk space for
the full copy. Generated directories, including root and nested `.uv-cache` and
`.research-repo-tools` directories, are omitted unless they contain declared
workspace manifests. Required workspace inputs are never omitted just to meet
these limits.

For native lock checks, registry proof, limits and failure conditions, see the
[release dependency verification rules](dependency-provenance-api.md#registry-and-lock-verification).

Keep `dependency-sources.toml`, affected manifests and locks in the source and
harness inventories used by the existing evidence workflow. Applying a source
transition preserves prior rehearsal files and changes those input identities.
Rerun the affected downstream checks against the final registry configuration;
never rename or relabel commit-based evidence as a published-artifact result.

### Source-built Python dependencies

When a locked PyPI dependency needs a native source build, explicitly select it
in the canonical policy and pin its build requirements in a locked dependency
group. The checkout's root Python project owns the build group, external inputs
and receipts. Other declared Python projects use their own locks and installed
environments. Their packages must match a published wheel for their interpreter.
For a nested project on a different Python version, provision its matching
uv-managed base interpreter outside the checkout before running the offline check.

```toml
[source-builds]
packages = ["package-needing-a-build"]
group = "build"
```

Run `just release-dependency-builds` before `just release-dependencies`. The
builder checks the published sdist against the lock, installs hash-locked build
tools from PyPI wheels into a fresh environment, builds with automatic build dependency
resolution disabled, and installs the resulting wheel. It never certifies an
existing local installation without rebuilding it. The release gate compares
installed files with that authenticated wheel, including supported `purelib`,
`platlib`, environment-relative `data`, and unchanged native `scripts` relocation. Other wheel relocation
schemes or rewritten script shebangs remain unsupported.

Checkouts using the same build store share wheels and build logs by content hash.
Each checkout's signed receipt becomes visible after both files are complete.
A failed receipt write can leave reusable objects in the store.

The locked build-group export preserves the project's verified source mappings. Dependencies
outside that group can use authorized explicit indexes, such as separate CPU and GPU runtime indexes.

Backends that package downloaded executables must declare each platform's input
under `[[source-builds.external]]`: `package`, `platform`, exact GitHub release
asset `url`, `sha256`, archive `member`, and destination `wheel-member`. The builder
independently checks the archive hash and compares the packaged executable byte
for byte. This repository's [policy](../dependency-sources.toml) provides a complete
actionlint example. Keep these pins synchronized when updating that dependency.

GitHub release asset downloads use the same three-attempt limit and
`RRT_REGISTRY_TIMEOUT_SECONDS` budget as public registry downloads (60 seconds
by default, shared across attempts). After a transient failure, the builder
reports the next attempt and starts again from the pinned URL. It discards
partial downloads. An untrusted redirect or a SHA-256 mismatch stops the build
immediately.

Receipts and retained wheels live in `~/.research-repo-tools/source-builds`,
outside the checkout. `RESEARCH_REPO_TOOLS_BUILD_STORE` can select another absolute,
private directory outside it. Receipts authenticate the source, lock, policy,
manifest, build-tool inventory, builder, interpreter, native platform and output
wheel using a machine-local key. Changes require rebuilding. Each CI runner
creates its own evidence; do not copy signing keys between machines.

This trusts the local runtime, filesystem, native toolchain and verified upstream
build hooks. A fresh virtual environment is not a security sandbox; build hooks
can execute native tools or access the network. The receipt records observed
inputs and output, not a complete system dependency closure, reproducible build,
portable attestation, or publisher signature. Keep the store private using user
permissions on POSIX and the user profile's ACLs on Windows. If installation
fails partway, rerun preparation; release verification continues to reject any
unverified installed payload.
