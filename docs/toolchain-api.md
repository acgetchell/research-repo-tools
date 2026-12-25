# Toolchain adoption and cleanup APIs

Part of the [supported interface contract](api.md). Use the [task guides](../README.md#capability-index)
for setup and ordinary workflows.

- [Selected managed tools](#selected-managed-tools)
- [Shared Python adoption API](#shared-python-adoption-api)
- [Managed installation cleanup API](#managed-installation-cleanup-api)
- [Isolated release runtime API](#isolated-release-runtime-api)

## Selected managed tools

`research_repo_tools.toolchain.Runtime(plan, *, tools=None)` accepts the catalog
from `toolchain_config.load(config.load(...))`. With no selection, existing full
contributor setup and verification are unchanged. A nonempty sequence of exact
catalog keys selects only those Cargo packages or release binaries. The reserved
name `cargo` selects the pinned Rust/Cargo toolchain itself. Names are not executable
aliases: select `cargo-edit` for `cargo upgrade`. Unknown, duplicate, malformed,
missing and ambiguous selections raise `ValueError` at construction, before
discovery or installation. Cargo selections require a declared Rust toolchain.

`sync()`, `inspect()`, `environment()`, `export_environment(destination)` and
`toolchain.run_command(runtime, command)` share the selection. Cargo tools use the
declared Rust channel with the minimal profile, no extra components or targets;
binary-only selections need no Rust. Selected operations neither probe nor install
unselected tools, uv, Python, Just or Git, and do not synchronize Python groups.
The executing Python package and any native compiler/library dependencies remain
caller prerequisites. Version pins, authenticated binary lookup, managed homes,
Cargo compilation caches and installation recovery use the existing installers.

Pass the executable and its arguments to `run_command` as a sequence of strings. Lists and tuples use the same pin checks.

`export_environment(Path(...))` reports selected tool status to stderr and verifies
every selection before appending via the checked GitHub environment writer.
Failure leaves the file unchanged unless
the underlying append itself fails. It exports the managed home and PATH, plus
Rust homes/channel when needed; only full setup exports the Python installation
home. PATH retains inherited entries. Selection is dependency setup, not a sandbox
for the explicitly executed command. Install/probe environments withhold GitHub
lookup credentials; explicit commands retain the caller's credential environment.
`environment()` alone composes paths and does not certify tool readiness; use
`inspect()`, checked export or `run_command()` before relying on selected tools.

See [consumer selection and migration](INSTALLING.md#selecting-tools-for-a-job)
for the equivalent repeatable CLI `--tool` option and MCMC adapter replacement.

## Shared Python adoption API

Exact Git sources for development retain the Python minimum and tool-profile
checks. Their declaration, lock and installed PEP 610 identities must agree.
Published-only enforcement applies to configured release boundaries; see the
[upstream tooling contract](dependency-provenance-api.md).

The packaged `python-bootstrap.py VERSION --dry-run|--apply|--apply-plan ID` is a standalone
standard-library-only entrypoint for an older consumer interpreter. It reads the
exact target release's PyPI `Requires-Python` and passes it to isolated managed uvx
startup. `--metadata-file PATH` accepts saved exact-release JSON for offline/local
artifact evaluation; uv configuration such as `UV_FIND_LINKS` locates the artifact.
The installed distribution independently owns support checks and adoption.
This legacy saved-metadata path does not establish live publication and is
unavailable with release intent or general command execution. The exported file
is now the shared [release/GitHub runtime wrapper](dependency-provenance-api.md#python-api-and-boundaries);
ordinary release startup additionally verifies a non-yanked artifact exists.

`research_repo_tools.python_baseline.baseline()` returns a frozen
`PythonBaseline(requirement, selected, package_version)`. The requirement and
package version come from installed distribution metadata; selected is the
package-owned development minor. Its `minimum_requirement` property extracts the
installed lower bound independently of that selector. `reconcile_requirement(requirement,
authority)` adds the floor while preserving all consumer restrictions and rejects
empty intersections. `check_minimum(root)` enforces application metadata without
an opt-in or mutation; normal Python/toolchain/setup gates call it.
`inherit-python` only selects development mirrors. `drift(root)` returns
minimum/mirror/pin discrepancies
without changing files or environments. `check(root)` raises `ValueError` on
these discrepancies. Lower consumer Ruff/ty targets are preserved; targets newer
than the selected interpreter fail.

`python_adoption.plan_python_adoption(settings)` prepares an immutable
`PythonAdoptionPlan` with `changed_paths`, source byte snapshots, candidate
manifest/selector/lock bytes, selected groups and notebook-kernel intent.
Declared [supplier workflows](UPDATING_DEPENDENCIES.md#reviewing-supplier-workflow-pins)
participate in the same snapshot and rollback. Their verification requires
the exact published release and online provider access.
With `inherit-rust = true`, the plan reconciles the Rust toolchain file and sets
`trim-paths = "all"` in the root Cargo manifest's `dev` and `release` profiles
when that manifest exists. The supplier and each declared root package or
workspace minimum must support Rust 1.101 or newer. Toolchain checks report
incompatible minimums before reporting missing or different profile values.
Raise older minimums manually or set `inherit-rust-msrv = true` to reconcile
`rust-version` in the root manifest and any
[named secondary Cargo projects](UPDATING_DEPENDENCIES.md#selecting-additional-cargo-minimums)
in the same preview, publication and rollback. A conflicting Clippy `msrv`
or a missing `dev` include for a declared `tooling` group blocks planning.
Planning resolves and installs a private candidate before returning.
Construction snapshots collection inputs and requires every replacement to have
an original byte or absence snapshot. Replacements and source inventories use
distinct portable paths. Case and Unicode aliases and file/directory overlaps
are rejected when the plan is constructed. A selected notebook group must also
be synchronized.
Copying a plan with `dataclasses.replace` enforces the same invariants.
Adoption can
run without either inheritance setting. It reconciles application metadata for
both installable and dependency-only projects, all exact shared-package pins and
extras, tooling-group restrictions, the interpreter selector and lock.
Without development mirroring it preserves compatible local selectors; obsolete
selectors advance to the shared selection. Conflicting application or group
ranges fail before publication. Planning may
populate uv caches and download interpreters but does not modify consumer files
or `.venv`. `apply_python_adoption(plan)` checks the source inventory before
and after installing managed tools. It rechecks captured file contents and
expected absences immediately before publishing the candidate declarations.
It then recreates `.venv` at its final path and installs the configured notebook
kernel. Caught failures restore the prior files and environment. Recovery
failures expose retained backup paths. Run from the
standalone target package, outside the consumer environment. Exclude concurrent
writers; abrupt termination is outside the rollback guarantee. External local
path dependencies require separate migration planning.

Tool-version inheritance uses the same adoption API when
`toolchain.inherit-python-tools = true`, independently of `inherit-python`.
The installed `python-tools` extra's Requires-Dist metadata owns exact Ruff, ty,
and pytest versions. `toolchain python-tools-check` checks declarations, the lock,
and PATH executables without modification. Adoption retains explicitly supplied
configuration through candidate validation and final environment verification.
Profile helpers in `python_tools` are
private; use this CLI contract. See [tool-profile adoption and removal](UPDATING_DEPENDENCIES.md#shared-python-tool-versions).

## Managed installation cleanup API

`research_repo_tools.toolchain_clean.plan_clean(settings, *, keep_roots=())`
returns a frozen `CleanPlan` with the current root, additional retention roots,
store, host, declaration byte snapshots and `removals`. Each `Removal` identifies
the installation kind, path, directory identity and optional manager command.
Planning inventories existing installations without installing or deleting them.
Private Python inventory requires the declared uv version.
Environment ownership uses normalized `pyvenv.cfg` keys and rejects duplicate
settings before selecting an interpreter for removal.
Relative `keep_roots` resolve against the settings' consumer root, independently
of the caller's current directory.

`apply_clean(plan, settings)` recomputes the plan and rejects changed declarations,
installation identities or candidates before removing anything. Pass current
settings, including a freshly loaded standalone configuration if applicable.
It deletes owned Cargo/binary/Python directories and invokes private rustup
uninstall commands for Rust. Failures stop subsequent removals and report partial
progress; there is no rollback. Keep installers and other writers idle throughout
planning and applying; revalidation is not a concurrency lock. See the
[retention contract](INSTALLING.md#cleaning-obsolete-installations).

## Isolated release runtime API

Use `python -I -m research_repo_tools --root ROOT release --isolated-runtime ...`
from an exact, externally installed distribution. The release command takes
the same arguments, including independently supplied commit and version
assertions, expected selections, output paths, and Actions run identifiers.
The option scopes managed tool selection to the release command and leaves
ordinary `toolchain run` behavior available for development.

The packaged `tag` and `tag-preview` recipes use the same runtime. An external controller can invoke
`python -I -m research_repo_tools --root ROOT changelog tag TAG --isolated-runtime`
with optional `--acceptance PATH`, `--commit SHA`, `--dry-run` and `--force`.
The controller uses the managed Cargo cache selected by the pinned Rust toolchain.
Python-only consumers need no Rust installation.

`research_repo_tools.release_runtime.isolated_release_runtime(settings, *, checkout=None, policy=None, artifacts=None)`
is a context manager for a single-threaded release entry point. It selects
declared managed tool directories, the external interpreter directory, and
absolute inherited search paths, in that order. It excludes observed-checkout
directories and aliases, checks selected launchers, and probes the pinned uv
from a temporary directory outside the checkout. The observed project virtual
environment is read only by the release proof and is never probed. Managed
installation directories, the external tool installations and the controller
environment must be trusted. Runtime preparation restores the process
environment when the command exits and performs no project synchronization.

Supply `policy` and `artifacts` together to verify a dedicated locked runtime
before tool probes or release operations. This stronger option requires `-I -B`
and an independently approved policy digest; see the
[runtime policy contract](runtime-policy-api.md). Omitting both retains the
external-runtime behavior described above.

Keep the exact `uvx` selection, `--no-config --isolated --managed-python`, the
declared Python selector and any configured resolution cutoff in the caller.
Keep repository policy and independent assertions in the owning repository.

- la-stack can run `release --isolated-runtime assets` and
  `release --isolated-runtime evidence verify` directly. The trusted
  release-candidate controller can scope its locally reviewed orchestration
  with the context manager and continue to own the approval decisions.
- Delaunay can pass its existing asset or evidence operation, policy path,
  checkout, commit, tag or version, and output to `release --isolated-runtime`.
- MCMC can use `release --isolated-runtime evidence create` or `verify`
  and continue to forward the run ID, attempt, expected selection and Actions
  output path as applicable.
