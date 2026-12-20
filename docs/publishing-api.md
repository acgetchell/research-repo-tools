# Release metadata and registry publication APIs

Part of the [supported interface contract](api.md). Use the [task guides](../README.md#capability-index)
for setup and ordinary workflows.

- [Reviewed registry publication API](#reviewed-registry-publication-api)
- [Reviewing a published release before registry approval](#reviewing-a-published-release-before-registry-approval)
- [Cargo publication policy](#cargo-publication-policy)
- [Python release API](#python-release-api)

## Reviewed registry publication API

`research_repo_tools.release_publishing` exposes immutable `PublishingSettings`,
`RequiredCheck`, and `ReviewedRelease` values, `parse_publishing`, `validate_event`,
`require_checks`, `check_metadata`, `check_release_source`, `check_reviewed_release`,
`publish_reviewed_release`, and `verify_publication`. Configuration declares one
registry (`pypi` or `crates-io`), package, GitHub repository, a nonempty list of
check name/provider IDs, and optional required asset filenames. Unknown fields,
invalid identities, duplicates, and missing checks raise `ValueError`.

Optional `expected-title="tag"`, `generated-notes=true`, and
`require-immutable=true` map to `expected_title`, `generated_notes`, and
`require_immutable` on `PublishingSettings`. Defaults preserve existing policy.
The same assertions run at the draft gate, immediately before publication,
on the publication response, during published-event checking and final registry
verification. Notes comparison normalizes CRLF and removes at most one terminal
LF on each side; meaningful whitespace remains significant. Missing or malformed
asserted fields reject. Drafts must be mutable; only published releases require
immutability when configured. These are assertions, never permission to rewrite.

`check_release_source(config, tag, *, commit=None, reuse_evidence=None)` provides
the source/metadata/protected-default-branch/check gate without looking up a
release, returning the observed full commit. The authenticated draft planner
uses it before any draft exists.

`check_reviewed_release`, `publish_reviewed_release` and `verify_publication`
accept the original `ReleaseTarget` as optional `target` to
bind the configured repository/tag and remote commit to its captured release ID.
The event gate also requires its event ID to match this target. Final verification
checks assertions before and after registry verification and rejects changed
release IDs. See the [consumer release procedure](../src/research_repo_tools/templates/RELEASING.md) for CLI usage.
Omitting the target preserves existing callers and binds the ID observed at entry
for that verification operation.

For MCMC adoption, declare these publishing settings and remove the redundant
`_release-notes-check` and separate immutability query after installed integration
passes. Keep consumer registry credentials, approval and workflow policy.

`check_metadata(config, tag, *, previous_tag=None)` reuses final release metadata and
changelog checks. An explicit predecessor is validated and passed through to
release-policy checks; tagged CLI checks retain `--previous-release` semantics.
`validate_event(event, repository, commit, ref)` parses a stable published event;
`check_reviewed_release(config, tag, event=...)` binds it to the clean checkout and
remote tag, release lifecycle, protected-default-branch ancestry, complete latest
check evidence and configured assets. These operations are read-only.
`require_checks(pages, commit, checks)` consumes paginated/slurped REST check-runs
pages: one exact-SHA successful latest result is required for each name/app ID.
It rejects incomplete/changing pagination, duplicate IDs and ambiguous matches.
Provider IDs must be positive integers; booleans and floating-point IDs reject.
All unmet requirements are reported together as pending/running, missing,
unsuccessful or ambiguous, with observed status/conclusion, provider ID and
GitHub check URL when available. Pending checks advise waiting for the existing
run to succeed before manually retrying; the gate never accepts them or
automatically resumes publication. Invalid pagination or identity still rejects
before interpreting individual check outcomes.
Release events, GitHub evidence and registry responses use strict UTF-8 JSON
parsing that rejects duplicate fields, non-finite numbers and excessive nesting.

The [release evidence core](release-evidence-api.md) provides configurable signed
source validation, retained Cargo archive verification, approval handoffs and
shared provider/signature primitives. These guarantees remain distinct from
registry publication. The separate [verified CI reuse contract](REUSING_CI.md)
provides opt-in source-check equivalence for PR merge and squash release trees.
`PublishingSettings.reuse` is optional; `check_reviewed_release` and
`publish_reviewed_release` accept keyword-only `reuse_evidence=None`. Omitting it
retains exact-commit checks. `require_checks` always retains exact-SHA semantics.

`publish_reviewed_release(config, tag)` validates a stable draft and publishes
that GitHub Release as the invoking maintainer. Calling it constitutes approval;
the CLI additionally requires `--approve`. It never changes Git state or uploads
registry packages. Consumers retain native Cargo packaging/upload commands.
The command checks dependencies on entry and refreshes them before the
publication request. The intermediate draft, tag, and CI recheck shares this
operation's entry proof.
It captures the reviewed commit, revalidates the exact release ID and tag commit
before mutation, and validates the publication response through the shared
[release-target contract](workflow-api.md#release-assets). An invalid/unavailable
publication response raises `release_assets.ReleasePublicationUnknownError`;
inspect the captured ID before retrying because publication may have succeeded.

For a fully staged release, pass the original `target` and the independently
reviewed `expected_assets`, a frozenset of `(name, asset_id, size, sha256)` tuples.
The publisher requires an exact inventory match and the uploaded state at each
draft check and in the publication response. Hold exclusive control of draft
edits and uploads through confirmation. The [staging and publication guide](VERIFYING_RELEASE_EVIDENCE.md#release-evidence-and-attachment-handoffs)
shows how the CLI obtains that inventory from a verified transfer.

Before promoting a staged draft, `release workflow publish` confirms that the
repository has immutable releases enabled. The maintainer's credential needs
repository Administration read access for this check. An unavailable setting
leaves the draft open for retry. [GitHub's immutable releases API](https://docs.github.com/en/rest/repos/repos#check-if-immutable-releases-are-enabled-for-a-repository)

`verify_publication(config, tag, *, attempts=1, interval=10, target=None,
require_crate_asset=False)`
rechecks upstream dependencies and requires a published stable GitHub Release,
configured assets, and the exact registry version.

For the packaged Cargo workflow, attach the exact `.crate` retained by validation
to the draft as `PACKAGE-VERSION.crate`. Enable immutable releases and require
that attachment in the publishing policy. `release gate --require-crate-asset`
requires the completed attachment and its GitHub-recorded SHA-256 before upload.
`release verify --require-crate-asset` checks that same digest against the
crates.io checksum for the configured package and exact version. A mismatch
fails verification. Both flags require an immutable GitHub Release and a
`crates-io` publication policy.

The Cargo workflow runs the dependency gate again after deployment approval and
before requesting its token. After upload it uses `release verify --publication-only`
with the checksum flag to verify the configured GitHub assertions and exact
registry version without another dependency pass. Use plain `release verify`
when the current upstream dependency proof is also needed.

`verify_publication_visibility(root, repository, tag, *, registry, package,
required_assets=(), attempts=1, interval=10, target=None)` is a v0.3.0 API.
It checks an immutable stable release, nonempty uploaded assets, and the exact registry version with
its checksum for crates.io. It returns `RegistryVersion` and uses the same
explicit inputs as `release visibility`. `root` supplies a working directory
for authenticated `gh` requests and resolves CLI `--target` paths. Visibility
checks run without checkout, generated notes, or dependency provenance.

`research_repo_tools.registry` exposes `RegistryVersion`, `RegistryLookupError`, `TransientRegistryError`,
`lookup_version(registry, package, version)` and `wait_for_version(...)`.
Construct a result with `RegistryVersion(package=name, version=version, status=status)`.
The status is `AbsentVersion(registry)`, `PublishedCrate(checksum)`, or the literal `"published-pypi"`.
The `registry`, `present` and `checksum` properties describe that observation.
A lookup yielding `present=False` means a proven exact-endpoint 404. Every unavailable,
malformed, yanked, mismatched or partial-upload response raises an error.
Waits poll only absence, with 1 through 31 observations and an interval of 0
through 10 seconds. For an exact Cargo artifact check, compare the returned
registry checksum with the independently retained `.crate` digest. For PyPI,
`verify_published_distributions(package, version, files, *, index_url="https://pypi.org")`
takes the approved `{filename: sha256}` mapping. It requires the matching
non-yanked wheel and sdist inventory, downloads both, and compares their bytes
with those hashes. It returns the verified mapping. Supply the expected hashes
from independently trusted validation evidence.

Public registry metadata and artifact GETs make up to three attempts per
request. `RRT_REGISTRY_TIMEOUT_SECONDS` sets the total per-request budget in
whole seconds, including pacing and retries. It defaults to `60` and accepts
`1` through `900`. Connection/response-header and stalled-body waits each keep
a 30-second limit. The deadline also bounds socket reads within HTTP headers
and chunk framing, as well as time waiting for system DNS.
The isolated release runtime inherits the setting, including for individually selected
tooling wheels. Published wheels in the complete dependency environment use the
native verification profile and its separate 30-minute download deadline. For
example, run `RRT_REGISTRY_TIMEOUT_SECONDS=180 just release-verify "$TAG"` to
retry a delayed verification of the same candidate.
Truncated public responses share the same retry budget. Metadata restarts on a
new response. Wheel verification can resume a validated range before checking
the complete digest. `TransientRegistryError` identifies exhausted transient retries, and
`RegistryVersion.checksum` exposes the crates.io archive
checksum for a present version. Release dependency verification recommends
retrying the read-only check with the same pins and retaining the original CI
source and attempt assertions. PyPI requires both wheel and sdist upload evidence.
Crates.io requires a valid archive checksum.

The root and consumer Justfiles expose `release-benchmarks TAG [--recover-run RUN_ID]`, `release-check TAG`,
`release-evidence`, `release-first TAG DATE`, `release-inspect TAG`, `release-notes TAG`, `release-publish TAG`,
`release-registry TAG --expect absent|present`, `release-reuse COMMIT ARGS...`,
`release-review TAG`, `release-stage`, `release-status`, `release-upload TAG [FAILED_RUN]`,
`release-verify TAG [ARGS...]`, `release-version-check`, `tag TAG [--acceptance PATH] [--commit SHA] [--force]`,
`tag-preview TAG [--acceptance PATH] [--commit SHA] [--force]`, and `update-version TAG [ARGS...]`.
The optional acceptance names the [reviewed benchmark candidate](GENERATING_CHANGELOGS.md) for that commit.
Registry verification defaults to seven attempts at ten-second intervals. The release
guide describes the command order and the protected approval step.

The packaged registry workflows require the configured checks on the release commit. With an optional
CI reuse policy, set `RRT_RELEASE_REUSE_EVIDENCE` to the original approval file before draft review.
Review retains the decision in `reviewed-ci.json`. The common `release-publish` recipe checks the
exact release commit before publishing and revalidates that decision. Custom deployment workflows
that accept equivalent source CI can use the lower-level `release publish` command and carry the
same decision through approval. [Reusing CI evidence](REUSING_CI.md)

### Configuring a consumer release

Point the signed native policy `tooling/release-evidence.toml` at the CI jobs that produced the original
Cargo archive or Python distributions. Configure `tooling/draft-receipt.toml` for the original tag-push
draft preparation workflow and its receipt artifact. Enable immutable GitHub releases. Set the package,
repository, required checks and attachments in the publishing configuration. The default event policy looks for the
verifier at `.github/workflows/verify-release.yml`. Install the packaged `verify-release-crates.yml` or `verify-release-python.yml` there.
Install the registry dispatcher at `.github/workflows/publish-crates.yml` for Cargo or `.github/workflows/publish.yml` for Python.
If you rename the verifier, set `event-policy` in `tooling/release-workflow.toml` to a policy that names that verifier.
For a registry publisher already registered under a different filename, set `registry-workflow` in the same file to its exact path, such as
`.github/workflows/release-pypi.yml`. The dispatcher checks GitHub's workflow identity against the path and `name` in the release checkout.
Keep the template's `run-name` and the protected environment registered with the publisher.
[Cargo template](../src/research_repo_tools/templates/publish-crates.yml) · [Python template](../src/research_repo_tools/templates/publish-python.yml)

If the package manifest is below the checkout root, set `path-in-vcs` in the native evidence policy.
For a Cargo crate at `crate/Cargo.toml`, set `path-in-vcs = "crate"` and enable `release_cargo` in the consumer Justfile.
The Cargo workflow fetches each Cargo project declared in `dependency-sources.toml` and the selected crate's graph.
Its dry run, archive reproduction and upload use the selected manifest and package name, including when the workspace has other default members.
Release metadata uses the selected package alongside the repository's root changelog, citation and Git history.

The staged registry workflow requires a signing job and the `cargo-archive` or `python-distributions` guarantee for the configured package.
Both registries bind the protected publisher to verification from the current dispatch attempt. When recovering a stopped publisher,
rerunning all jobs of the original dispatch preserves its inputs and repeats verification before the next protected approval.
For PyPI, obtain evidence that binds the wheel and sdist to `https://pypi.org` before tagging.
The Python template passes the verified distribution artifact ID, PyPI project, upload deadline, GitHub release ID and
original event run ID and attempt to the approved publisher. The workflow requests 31 days of distribution retention to cover GitHub's
30-day approval window and the subsequent download. Repository and organization retention limits can shorten availability.
After approval and download, the publisher uses read-only Actions and Contents access to confirm that the release event is still on its
successful first attempt and that the original release ID still identifies a published, immutable, stable release for the dispatch tag.
GitHub allows maintainers to change prerelease status after publication. [GitHub immutable releases](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases#what-immutable-releases-protect)

The publisher then queries the exact project and version on PyPI. Only a direct HTTP 404 permits the upload.
The GitHub and PyPI reads each allow up to three attempts for transient failures. If a version is visible or the
lookup remains inconclusive, inspect the original deployment and reconcile the registry inventory.
[PyPI release lookup](https://docs.pypi.org/api/json/#get-a-release) · [Registry recovery](RECOVERING_RELEASES.md#recover-registry-approval-and-upload)

The final verification step compares the runner's clock with the signed deadline, derived from the original
validation run's maximum age and the evidence artifact's expiration. If that check passes, the next step invokes the pinned PyPI publishing
action with the retained distributions. That action initiates the registry upload.
Standalone verification also supports signed source checks and separately approved Python destinations.
[Verifying release evidence](VERIFYING_RELEASE_EVIDENCE.md)

RRT's own release workflow verifies the separate distribution and signed main evidence artifacts and the tag-promotion attestation.
After approval, it downloads the verified distributions by ID. Before invoking the pinned publisher,
it rechecks the original event, the live release and PyPI version absence.

Cargo consumers with a signed benchmark acquisition can configure it in `tooling/release-workflow.toml`.
The event receipt binds the retained crate digest, and registry verification reproduces that crate alongside the signed benchmark evidence.

```toml
schema = 1
benchmark-asset = "{package}-{version}-benchmarks.tar.gz"
benchmark-workflow = "release-benchmarks.yml"
```

The optional keys `native-policy`, `draft-receipt-policy` and `event-policy` select repository-relative
policy files. Both `just release-evidence` and the tag guard use `native-policy`, which defaults to
`tooling/release-evidence.toml`. An explicit policy path passed to `release evidence accept` must identify that configured file.
The benchmark workflow receives the reviewed tag, staging transfer and digest. For package `example` at `v1.2.3`,
the sample stages `example-1.2.3-benchmarks.tar.gz`. Use `{tag}` to include the leading `v` in the filename.
Render the shipped `release-benchmarks.yml` workflow from the installed package.
Its checkout-free `release workflow receive-benchmark` command retrieves the complete
reviewed inventory by immutable asset ID. Its read-only `release workflow check-benchmark`
command checks the staged crate against the signed CI artifact or the staged Python distributions against the native CI selection.
It verifies the original benchmark acquisition against the frozen acceptance at the tagged checkout.
The checkout-free `confirm-draft` job then runs `release workflow confirm-benchmark` to match the live inventory to the same transfer.
Fresh Cargo packaging and byte comparison run separately before and after registry approval.
The workflow [retains its original dispatch inputs before checkout and runtime setup](REUSING_BENCHMARKS.md#recover-a-lost-benchmark-dispatch-response).

For configured benchmark releases, use `just release-review TAG` and `just release-publish TAG`.
Review requires both `verify` and `confirm-draft` to succeed on the same attempt and authenticates the retained inputs against the exact transfer.
A later attempt must have a recovery authorization for each preceding terminal fetch failure.
It saves the run, job and receipt artifact identities in `reviewed-benchmark.json` in the handoff directory.
Staging, dispatch, review and publication read the benchmark policy from the released commit. Publication rechecks the live evidence against the saved selection
immediately before publishing the draft. Finish a release already in flight with its original locked controller and workflow.
After a proven transient fetch failure, [resume the same run](REUSING_BENCHMARKS.md#resume-a-terminal-benchmark-fetch-failure).
Other failed or uncertain histories require maintainer reconciliation.

Run `just release-status` to see the commit-specific handoff directory. It holds the native selection, staging journal,
completed transfer and reviewed SHA-256. Keep it for retries. To find the default acquisition directory, replace the final
commit component in the printed path with `acquisition`, preserving the displayed owner and repository spelling.
For example, a handoff under `../release-handoffs/example/library/v1.2.3/COMMIT` reads its original acquisition from
`../release-handoffs/example/library/v1.2.3/acquisition`. To override this location, set `RRT_RELEASE_ACQUISITION`
to the absolute directory holding the original `run.json`, `evidence.json`, `policy.json`, `publication.json`,
`acquisition.sha256` and `publication.sha256`.

Registry and benchmark dispatches send the transfer and its verification data as workflow inputs.
Before publishing the draft, `just release-publish TAG` measures the serialized registry inputs with
space for the full-width GitHub run and artifact IDs that publication will create. Each dispatch
also checks its actual inputs against GitHub's 65,535-character limit before recording or sending
the request. [GitHub workflow dispatch inputs](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#providing-inputs)

## Reviewing a published release before registry approval

An independently dispatched registry job can call
`release assets verify-published --target TARGET --transfer TRANSFER --transfer-sha256 HEX`.
Supply the original captured target, the complete staging transfer and the digest
from the independent review. The operation reads the remote tag, release ID and
paginated asset inventory. It requires a stable immutable release and every
reviewed name, provider ID, byte size and SHA-256 in the uploaded state.
The Python API `research_repo_tools.release_staging.verify_published_inventory(root,
target, transfer, *, transfer_sha256)` returns the verified `GitHubRelease`.
MCMC can replace its local published-transfer comparison with this operation
after pinning and testing the supplying release.

For a publisher that also records a GitHub `release.published` event,
`release evidence published-event EVENT_POLICY --target TARGET --run-id RUN
--attempt 1 --artifact-id ID --artifact-digest sha256:HEX` authenticates the
original run, its required hosted jobs and steps, and the exact downloaded receipt.
If setup failed before verification or only receipt retention failed after a successful Cargo benchmark release check,
`release workflow recover-event TAG --run-id RUN --target-dir DIR`
uses the retained immutable release and original failed attempt. The dispatch verifier and protected publisher both authenticate its proof.
[Recovery inputs and hold points](../src/research_repo_tools/templates/RECOVERING_RELEASES.md#recover-registry-approval-and-upload).
Configure the producer using the same job/step declarations as native evidence.
This policy matches the packaged Cargo workflow and the benchmark asset configured above.

```toml
schema = 1
repository = "example/library"
workflow = ".github/workflows/verify-release.yml"
workflow-name = "Verify published GitHub release"
display-title = "Verify published release {tag} (release {release_id})"
artifact-prefix = "published-release"
receipt-member = "published-release.json"
benchmark-asset = "{package}-{version}-benchmarks.tar.gz"
acceptance-asset = "acceptance.json"
policy-asset = "policy.json"

[[jobs]]
name = "published-release"
steps = [
    "Verify published release",
    "Retain published release receipt",
]
runner-labels = ["ubuntu-24.04"]
```

The verifier checks the active workflow record's static name, path and ID. It
matches the selected run to that ID and checks its event-specific `display_title`.
The workflow at the release commit must select `release.types = [published]`.
It may also handle dispatch. The artifact name is `PREFIX-RUN-ATTEMPT`. Its ZIP
contains the configured receipt member with `repository`, `tag`, `commit`,
integer `release_id`, and string `run` and `attempt`. The verifier checks
the ZIP digest, parses the receipt and rechecks the live identities.

CDT can replace its local registry candidate verifier with the composed operation
after pinning and testing the supplying release. Run it before approval and again
before obtaining the upload credential, using the independently selected inputs.

```sh
research-repo-tools release evidence published-candidate tooling/published-event.toml \
  --checkout "$CHECKOUT" --target "$TARGET" --transfer "$TRANSFER" --proof "$PROOF" \
  --native-policy tooling/release-evidence.toml --reproduced-archive "$CRATE" --tools "$TOOLS"
```

Both proof formats identify the original event with integer `run` and `attempt`
and carry the reviewed handoff's bare SHA-256 strings for `transfer`,
`acceptance`, `acquisition` and `publication`.

- An artifact-backed proof includes integer `artifact` and the GitHub ZIP
  `digest` with its `sha256:` prefix. The event receipt adds
  `acceptance_sha256` and `crate_sha256`.
- A recovered proof sets `attempt` to `1`. Its `recovery` field is the bare
  SHA-256 of the authenticated original provider records. Omit `artifact` and
  `digest` from this form.

The native policy declares the configured package, a
`cargo-archive` guarantee and a signing job. The tools JSON contains the
observed `cargo` and `rustc` strings from reproduction. The verifier composes the
published inventory check with the signed native selection, original benchmark
acquisition, publication receipt, reproduced crate and source checks. The Python API authenticates a private snapshot of the
reproduced crate. Before reporting success, the CLI also checks that the archive at `--reproduced-archive` still has the verified SHA-256.
The consumer retains ownership of approval, OIDC, upload and registry verification.

## Cargo publication policy

The shared tooling supports **native Cargo publication**. It does not provide a
custom exact-archive registry uploader. The evidence core
supports retained-archive verification and reproduction without claiming that
native publication uploads those retained bytes.

The supported [Cargo publish interface](https://doc.rust-lang.org/cargo/commands/cargo-publish.html)
creates an archive from the checkout before uploading. Its `--no-verify` option
skips build verification; it does not accept an existing archive or suppress
packaging. A checked reproduction can establish equal bytes before approval or
token acquisition, but Cargo still packages again during actual publication.

The [registry web API](https://doc.rust-lang.org/cargo/reference/registry-web-api.html#publish)
accepts separate publication metadata and archive bytes, so an exact-byte
uploader is technically feasible. Maintaining it would add responsibility for
metadata/archive agreement, Cargo's publication restrictions, renamed and
target-specific dependencies, features and registry mappings, request framing,
short-lived credentials, limits, errors, uncertain upload outcomes and registry
checksum verification. Archive metadata inspection alone does not preserve all
of Cargo's publication checks.

The [packaged Cargo workflow](../src/research_repo_tools/templates/publish-crates.yml)
uses the validated `.crate` attached to the immutable GitHub Release as its
checksum reference. Attach the archive to the draft before publishing on GitHub.
The uncredentialed job builds the package with pinned Cargo and compares the dry-run output against
the immutable release attachment. After deployment approval the publisher packages the exact release
commit again with `--no-verify`, checks the digest and checks registry absence before requesting its
short-lived token. The upload uses `--no-verify` to keep the build in the earlier job. Cargo packages
again during upload, so the final check compares crates.io’s checksum with the original attachment.

Each Cargo job fetches all configured locked graphs into the managed Cargo cache before
offline metadata verification. The read-only event and dispatch jobs prepare
any configured Python source builds and authenticate the resulting checkout
environment with machine-local receipts. The approved job starts from a fresh
checkout and installs its verifier outside the project from the locked tooling
group, using published wheels and their exported hashes. All tooling
dependencies therefore need a compatible wheel for the publish runner.
Declare the exact verifier pin in `release.published-dependencies` so that
the final dispatch check compares its executing bytes with the published wheel.

To repeat the comparison from the existing clean release checkout after a stopped job, use an empty
target directory outside the checkout and the same pinned Cargo and packaging inputs as the workflow.

```sh
CANDIDATE=$(mktemp -d)
uv run --locked --no-sync research-repo-tools release cargo-target > "$CANDIDATE/target.json"
MANIFEST=$(jq -er .manifest "$CANDIDATE/target.json")
PACKAGE=$(jq -er .package "$CANDIDATE/target.json")
uv run --locked --no-sync research-repo-tools release cargo-fetch
uv run --locked --no-sync research-repo-tools toolchain run --tool cargo -- cargo publish --dry-run --locked \
  --target-dir "$CANDIDATE" --registry crates-io --manifest-path "$MANIFEST" --package "$PACKAGE"
uv run --locked --no-sync research-repo-tools release compare-crate "$TAG" --target-dir "$CANDIDATE"
just release-registry "$TAG" --expect present
```

If the registry lookup finds the version, run `just release-verify "$TAG"` to confirm the checksum.
If the lookup confirms absence, inspect the original dispatch. Resume a pending approval with `just release-upload "$TAG"`.
If the publisher started and stopped, rerun all jobs of that same dispatch and approve the new attempt after verification.
If every attempt failed verification and skipped publication,
correct the cause and use `just release-upload "$TAG" "$FAILED_RUN_ID"`. The retry requires the
original serialized request and either its saved run receipt or the matching input receipt from
the hosted verification job. If both receipts are unavailable, reconcile the original run and
request before retrying. [Recovery procedures](RECOVERING_RELEASES.md)

The bounded alternative review included the upstream command and registry
interfaces, [cargo-release's publication configuration](https://github.com/crate-ci/cargo-release/blob/main/docs/reference.md),
and [release-plz's release operation](https://release-plz.dev/docs/usage/release).
Both orchestration tools document using Cargo publication. This review did not
establish a supported existing-archive path with equivalent metadata and
publication guarantees; it does not claim an exhaustive survey of all uploaders.

| Option | Benefit | Maintenance and guarantee boundary |
| --- | --- | --- |
| Native Cargo with signed source validation | Retains Cargo checks and established publishing workflow | Signed source validation does not attest archive bytes |
| Native Cargo with retained-archive checks and reproduction | Verifies original CI archive identity and equal local reproduction before credentials | Final native upload still repackages |
| Separate exact-archive uploader | Could keep consumer packaging outside the credential-bearing step and upload the retained bytes | Requires a separately reviewed, supported metadata/upload contract and checksum recovery |

Packaging, download and verification costs are **unmeasured**. There is no
performance claim or assumed savings. The potential provenance benefit does not
justify taking ownership of an additional publishing client. Consumer
native/scientific/feature checks, approval, registry absence,
tag/version/commit checks and post-upload visibility remain required.

A future proposal may reopen the uploader decision with a maintained supported
implementation or a bounded implementation design. It must preserve Cargo's
checks, bind exact archive and publication-metadata digests through validation
and approval, upload with short-lived credentials without executing consumer
code, and confirm the registry checksum. On an upload timeout, inspect registry
state and checksum before deciding recovery; never retry blindly. A speed claim
would additionally require representative packaging/download/verification
measurements. Consumers must retain the supported native publication path until
any replacement is implemented, published, and integration-tested.

## Python release API

`research_repo_tools.releases` is a supported public interface. All roots are
`Path` objects. Policies default to the consumer configuration when omitted.
These functions do not print or parse CLI output.

| Import | Contract |
| --- | --- |
| `apply_release(plan) -> ReleaseResult` | Publish a validated, unchanged plan using the file-publication API |
| `check_release(root, *, policy=None, previous_tag=None, adapter=None) -> ReleaseCheckResult` | Check shared metadata and consumer rules without writing source files |
| `discover_release(root, *, policy=None, adapter=None) -> ReleaseDiscovery` | Read package identity, selected files, and standard version references; validate explicit selector cardinality without GitHub access |
| `plan_release(root, tag, *, previous_tag=None, release_date=None, policy=None, adapter=None, first_release=False, offline=False) -> ReleasePlan` | Prepare all shared, declarative, and adapter edits in an isolated tree and validate them before returning |
| `published_releases(root, *, repository=None) -> tuple[PublishedRelease, ...]` | Query `gh release list`, excluding drafts/prereleases, sorted by descending numeric stable version |

By default `plan_release` accepts `X.Y.Z` or `vX.Y.Z` and normalizes to `vX.Y.Z`, including
an explicit previous tag. `tag_policy="canonical-stable"` requires canonical
`vX.Y.Z` on input. Omit `previous_tag` to discover the greatest published
stable release below the target. Discovery rejects a target below any published
stable release and fails if no predecessor exists. Supplying `previous_tag`
bypasses remote discovery; it must precede the target. Dates default to UTC today.
A `previous-tag` rule also triggers discovery during `check_release` unless the
caller supplies the previous tag. `published_releases` examines up to 1,000
GitHub releases, matching the existing CLI discovery limit.

The module exports these frozen dataclasses:

- `ReleasePolicy(date_policy="today", final_changelog=False, required_files=(),
  exclude=(), rules=(), tag_policy="normalized-stable", published_dependencies=())`
  and `ReleaseRule(path, pattern, replacement, count=1, exclude=None)`
  follow the [declarative contract](UPDATING_RELEASE_METADATA.md#declarative-consumer-policies).
- `ReleaseAdapter(input_files=(), prepare=None, validate=None)` uses trusted Python
  callbacks, each receiving `(candidate: Path, context: ReleaseContext)`.
  `prepare` returns `Mapping[str, bytes]`; `validate` returns `Sequence[str]`.
  Select all callback inputs explicitly; callbacks cannot assume a full repository
  copy or a `.git` directory. They must not mutate the source or candidate.
- `ReleaseContext(tag, previous_tag, release_date)` also exposes `version` without
  the `v` prefix. During checks, `previous_tag` can be `None` when no rule or
  explicit argument requires it.
- `ReleaseDiscovery(root, package, files, references, policy)` exposes an absolute
  root, `PackageInfo(name, version)`, sorted relative file paths, and standard
  `VersionReference(path, line, version, kind, text)` records. Reference paths are
  absolute and lines are one-based; `kind` is string-valued. Workspace-only
  package names can be `None`. Custom selectors are available through `policy.rules`.
- `ReleaseCheckResult(discovery, problems)` exposes diagnostic strings and `ok`.
- `ReleaseEdit(path, before, after)` stores a relative path and exact bytes.
  `ReleasePlan(discovery, context, files, adapter_inputs)` contains every selected
  file, including unchanged validation inputs. Its `edits` property filters changed
  files. Pass plans returned by `plan_release` unchanged to `apply_release`.
- `ReleaseResult(context, changed_paths)` reports relative paths in publication order.
- `PublishedRelease(tag, published_at)` contains a normalized tag and a timezone-aware
  `datetime` from GitHub.

For v0.2.7 Python callers, replace `ReleaseRule(..., value=text)` with
`ReleaseRule(..., replacement=FixedValue(text))`, and `source="tag"` with
`replacement=ReleaseSource.TAG`. `FixedValue`, `ReleaseSource`, and `ReleaseRule`
are available from `research_repo_tools.releases`. Other source cases are
`VERSION`, `PREVIOUS_TAG`, and `RELEASE_DATE`. The rule carries exactly one
literal assertion or derived source; absent/contradictory payloads are no longer
constructor options. TOML retains its `value`/`source` spelling and parses that
choice once at the boundary. Consumers handle the resulting union exhaustively.

Malformed configuration, selectors, metadata, dates, or paths raise `ValueError`.
I/O and UTF-8 decoding errors propagate. Synchronization mismatches appear in
`ReleaseCheckResult.problems`; candidate mismatches raise
`ReleaseValidationError(ValueError)` with a `problems` tuple. A stale plan raises
`StaleReleasePlanError(ValueError)`. Adapter exceptions propagate before publication;
adapter diagnostics become validation failures. Remote discovery follows the
process API's executable, command, and timeout errors. Publication uses the
[`OSError`/`ExceptionGroup`/`RecoveryError` contracts](files-api.md#python-file-publication-api). Diagnostic strings are
for humans, not machine parsing.

Planning writes only temporary files. Application rejects changed selected inputs,
then publishes the exact planned bytes. This is not a concurrent-writer lock or a
crash-atomic multi-file commit; callers must serialize writers. A plan is a
short-lived in-process value, not a persisted authorization token. See the
[worked consumer migration](release-policy-migration.md).

### First releases

First-release intent is explicit. `plan_release(root, "v0.1.0", first_release=True,
release_date="2026-09-25")` requires a successfully fetched empty stable GitHub
release history. Drafts and prereleases do not count; network, authentication,
and malformed-response failures propagate. For a reviewed offline declaration,
also pass `offline=True`. No predecessor or sentinel tag is invented, and
`context.previous_tag` is `None`. Policies with `previous-tag` selectors are
incompatible and fail before publication.

An Unreleased-only changelog is valid during this preparation. Generate the
target release notes afterwards; `final_changelog=True` and final-release checks
still require the actual target heading. Previewing remains non-mutating and
`apply_release(plan)` retains the normal stale-input and rollback guarantees.

For the online recipe, offline preview and final changelog check, see
[first-release preparation](UPDATING_RELEASE_METADATA.md#first-release-preparation).

## Preparing a structured release

The release API replaces wrapper-owned discovery, staging, CLI-output parsing
and rollback:

```python
from pathlib import Path

from research_repo_tools.releases import apply_release, plan_release

plan = plan_release(
    Path.cwd(),
    "v1.2.4",
    previous_tag="v1.2.3",
    release_date="2026-09-20",
)
for edit in plan.edits:
    print(edit.path)  # Inspect edit.before and edit.after for the exact byte diff.
# Omit apply_release for a fully validated preview.
result = apply_release(plan)
```

Declare required files, fixed metadata, and selected active references in
[release configuration](UPDATING_RELEASE_METADATA.md). Add a small Python adapter when validation
needs consumer-owned evidence rules. See the
[worked MCMC-style migration](release-policy-migration.md)
and [typed API contract](api.md). Historical evidence stays excluded from updates.

## Reviewed GitHub-only transfers

Omit `registry` in the publishing configuration. Declare the repository, package, required checks, required assets and native
evidence policy. For Python, select the wheel and source distribution in that policy. For Cargo, select the retained crate archive.
The staged workflow verifies each guarantee selected by the policy before review and publication.

`release_publishing.publish_reviewed_transfer(config, target, transfer, *, transfer_sha256, review_sha256)` consumes the original
review digest that binds the title and full notes to the exact transfer. Its post-publication read verifies the immutable release
and complete asset inventory. After an uncertain response, retry using that same review under exclusive writer control.
