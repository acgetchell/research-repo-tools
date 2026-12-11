# Updating release metadata

These commands maintain consumer metadata. For publishing this tooling package
itself, follow [Releasing research-repo-tools](RELEASING.md).

Use the packaged recipes for routine release preparation; they need no separate
configuration file:

```sh
just update-version v1.2.3 --previous-release v1.2.2 --dry-run
just update-version v1.2.3 --previous-release v1.2.2 --date 2026-09-07
just changelog-release v1.2.3 2026-09-07
just release-version-check
```

For metadata inspection before generating final release notes, the underlying
`research-repo-tools release check` command omits the final-changelog requirement.

When publishing is configured, the native evidence policy selects the package that owns the release version. Metadata discovery uses
`tooling/release-evidence.toml` by default. An explicit `native-policy` path must exist. Without publishing configuration, or when the
default policy file is absent, discovery uses the root Cargo package, Cargo workspace, or Python project in that order.

For a selected Cargo workspace member, a literal version belongs to its own manifest. An inherited version belongs to
`[workspace.package]`. Updating it also updates the local lock entries for every member inheriting that version, including
implicit members introduced by path dependencies. Use relative paths for workspace members and their in-workspace dependencies so the
isolated release candidate resolves the same manifests. Cargo matches wildcard components in `workspace.members` case-sensitively.
Literal components use the filesystem's normal lookup. An entry in `workspace.exclude` names a manifest or a directory and its descendants.
An exclusion such as `"crates/*"` has no wildcard effect. An explicitly named member and its
descendant path dependencies take precedence over an exclusion. Both cases use the workspace's `Cargo.lock`. Registry dependencies and
independently versioned members retain their versions. When a member glob matches only ordinary files, the isolated metadata snapshot
can omit every match and report an unmatched glob. Use a member list or glob that selects crate directories for release preparation.

Python package versions declared beside the selected manifest follow the release version. For a nested Cargo release, a root Python
distribution also participates when it declares a build system or sets `[tool.uv] package=true`. With `[tool.uv] package=false`,
the Python environment stays independent of the Cargo release. Existing local Cargo and uv lock entries are synchronized when present.
Python lock entries are selected by normalized distribution name and editable or virtual source. The workspace's `uv.lock` identifies a
member by its path relative to the workspace root, such as `packages/app`. A standalone project uses `.`. Name matching ignores case and
treats runs of hyphens, underscores, and periods alike. Multiple matching local entries fail validation.

Existing CITATION version and date fields are synchronized. The citation's
top-level DOI is the source of truth for existing README DOI badges and
REFERENCES DOI entries. Dates default to today's UTC date; `--date` accepts an
explicit ISO date. Active Cargo dependency snippets and `cargo add` examples
track the owning package. Archived documentation under `docs/archives/` is excluded.
Other links and custom commands retain their original contents.

DOI references are optional. When `CITATION.cff` declares a top-level `doi`,
the default consistency check inspects a README
`[![DOI](badge-image-url)](https://doi.org/...)` badge and a REFERENCES entry
`- DOI: <https://doi.org/...>`. In that mode, each file may contain at most one
such reference; malformed or duplicate references fail validation. Without the
citation DOI, the default check does not inspect these Markdown DOI forms.
Projects requiring DOI metadata should declare required files and fixed DOI
rules in their release policy, as shown below. Other bibliography entries are
left alone and do not create a requirement to add a project DOI.

Without `--previous-release`, GitHub CLI discovers the previous published stable
release, excluding drafts and prereleases. An explicit prior release allows
offline preparation. If the GitHub CLI returns the full 1,000-release listing
limit, review the release history independently and pass `--previous-release`.
Release metadata updates require a stable SemVer. Changelog parsing and tags
also support prereleases and build metadata.

Preparation may precede the new changelog section. Existing current-version
headings have their dates synchronized; old release notes remain intact.
`--final-release` additionally requires the generated current heading.

Every candidate is validated in a temporary tree before replacement. `--dry-run`
performs the same validation and reports the same changed paths. Failed writes
trigger rollback; incomplete rollback reports retained recovery files. Multi-file
replacement is not crash-atomic.

These commands prepare local files. Changelog generation, tagging, dependency
updates, and publication are separate operations. Repository profiles and command hooks are not supported. Explicit selectors and
Python adapters extend preparation as described below.

## First-release preparation

First-release mode prepares metadata without inventing a predecessor. Run
`just release-first v0.1.0 YYYY-MM-DD` with the intended target and UTC date.
The command checks GitHub's published stable history and refuses first-release
preparation if any stable release exists. Authentication failures, lookup
failures, and a listing that reaches the provider limit stop preparation.

The underlying `release update --first-release` command supports `--dry-run` for
preview. Add `--offline` only when empty history has been independently reviewed;
it accepts that explicit intent and performs no discovery. `--previous-release`
cannot accompany `--first-release`. For ordinary releases, `--offline` requires
an explicit predecessor, which already avoids discovery.
Policies using `source = "previous-tag"` are invalid without a predecessor.

An Unreleased-only changelog is accepted during this preparation step. Generate
the dated first release afterward, then run final-release validation: published
releases still require complete generated notes. Existing release preparation
with a real predecessor remains unchanged.

## Declarative consumer policies

Existing defaults remain unchanged when no rules are declared.
Put the following under `[tool.research-repo-tools.release]` in `pyproject.toml`,
or use `[release]` in a standalone configuration:

```toml
[tool.research-repo-tools.release]
tag-policy = "canonical-stable"
required-files = ["CITATION.cff", "README.md", "REFERENCES.md"]
exclude = ["docs/evidence/**"]

[[tool.research-repo-tools.release.rules]]
path = "CITATION.cff"
pattern = '''^doi:[ \t]*['"]?(?P<value>[^'"\s]+)['"]?[ \t]*(?:#.*)?\r?$'''
value = "10.5281/zenodo.20033111"
```

Use TOML multiline literal strings when a pattern contains single quotes; the
[worked migration](release-policy-migration.md) shows complete selectors.
`tag-policy` defaults to `normalized-stable`, accepting `X.Y.Z` or `vX.Y.Z`.
`canonical-stable` requires the target argument to use canonical `vX.Y.Z` syntax.
`required-files` lists existing regular files. Paths are normalized relative POSIX
names; absolute paths, `..`, `.git`, symlinks, and Windows directory junctions fail.
Names must also be portable to Windows: reserved device names, alternate-stream
syntax, control characters, and components ending in a dot or space fail on every
platform. `exclude` uses root-relative POSIX glob patterns, including `**`, to remove historical Markdown
from automatic dependency-snippet updates. Built-in archive/test exclusions still
apply. Exclusions do not disable structured metadata or DOI checks. An explicit
rule cannot select an excluded path, and adapters cannot edit excluded files.

Each rule selects one file and exactly `count` matches (default `1`). `pattern`
is a Python regular expression evaluated with MULTILINE, with a named nonempty
`(?P<value>...)` capture. Only that capture is replaced; surrounding bytes and
line endings survive. Patterns must accommodate CRLF explicitly when using `$`.
`exclude`, when set on a rule, is a regex applied to the whole match before
counting, for example to leave measured artifact URLs unchanged. Missing,
ambiguous, empty, and overlapping mutable captures fail both checking and planning.
Declare the expected count instead of silently accepting newly added references.

A rule declares exactly one of:

| Field | Meaning |
| --- | --- |
| `source = "previous-tag"` | Previous stable tag; checked against the explicit or discovered previous release |
| `source = "release-date"` | Prepared ISO date; checks use the citation date, current changelog date, or today's UTC date in that order |
| `source = "tag"` | Target stable tag, such as `v1.2.4` |
| `source = "version"` | Target stable version, such as `1.2.4` |
| `value = "..."` | Fixed assertion; never repaired as part of an update |

Version and stable-tag captures must contain the previous or target release
before preparation. A tag selector may also explicitly match a symbolic revision
or commit hash; that selected value is promoted to the target tag. A previous-tag
capture must already be a canonical stable tag older than the target; date
captures must already be ISO dates. Other malformed input is rejected rather than
normalized incidentally. All fixed assertions run before adapters or publication.

Checks remain offline unless a `previous-tag` rule needs discovery and no explicit
`--previous-release vX.Y.Z` is supplied. Preparation uses the same previous-release
discovery as before. The `date-policy` setting continues to govern changelog
publication; it does not replace `--date` for release preparation.

## Structured plans and adapters

The [release API](publishing-api.md#python-release-api) exposes discovery, checking, planning,
and application without CLI-output parsing. A plan contains exact before/after
bytes for the entire selected file set. Preview creates and validates the plan;
apply publishes its changed bytes in one shared transaction. There is no second
edit calculation between preview and apply. A changed source file, missing input,
or changed discovery inventory rejects an old plan before publication.

`ReleaseAdapter` declares any extra existing `input_files`. Its optional `prepare`
callback reads the isolated candidate after shared and declarative edits and
returns relative paths mapped to replacement bytes. Its optional `validate`
callback reads the complete candidate and returns diagnostic strings. Any
message rejects it. Both callbacks must leave their input tree unchanged; shared
validation runs after contributed edits. All edit targets must already belong
to the selected input tree. File creation/deletion and arbitrary shell hooks are
outside this adapter contract.

`check_release` runs the same discovery, rules, and adapter validation on an
isolated snapshot, without calling `prepare`. Preparation permits the previous
changelog heading until generation; final-release validation requires the target
heading. Scientific evidence selection and interpretation remain consumer code.
