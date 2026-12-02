set positional-arguments

git_cliff_version := "2.14.2"
pytest_parallel := "-n " + quote(env("RESEARCH_REPO_TOOLS_TEST_WORKERS", "4")) + " --dist worksteal --max-worker-restart 0"

# Network-backed advisory checks are separate from routine local validation.
audit:
    uv run --locked --group audit python scripts/audit_dependencies.py

# Measure prepared source/interpreter pairs and retain raw workflow timing evidence.
bench-python-workflows *args:
    uv run --locked python scripts/measure_python_workflows.py "$@"

# Replace stale build artifacts with the current wheel and source distribution.
build: lock-check
    uv build --no-sources --clear

# Generate, normalize, and rotate completed minor series into docs/archives/changelog.
changelog:
    uv run --locked research-repo-tools changelog generate

# Archive completed minor series without regenerating Git history.
changelog-archive:
    uv run --locked research-repo-tools changelog archive

# Validate the entire changelog and all archives without writing files.
changelog-check:
    uv run --locked research-repo-tools changelog check

# Generate, normalize, and rotate completed minor series without publishing files.
changelog-preview *args:
    uv run --locked research-repo-tools changelog generate --dry-run "$@"

# Preview a full history rebuild or publish it with --apply.
changelog-rebuild *args:
    uv run --locked research-repo-tools changelog rebuild "$@"

# Generate a prospective release using prepared citation metadata or an explicit date.
changelog-release tag date="":
    if [ -n "$2" ]; then uv run --locked research-repo-tools changelog generate --tag "$1" --date "$2"; else uv run --locked research-repo-tools changelog generate --tag "$1"; fi

# Install the pinned external generator through Cargo.
changelog-setup:
    cargo install git-cliff --version {{ git_cliff_version }} --locked

# Exercise generator contracts with the exact declared external version.
changelog-test: changelog-tools-check
    uv run --locked pytest tests/changelog/test_contract.py tests/changelog/test_cliff_template.py

# Require the declared generator rather than silently skipping integration tests.
[private]
changelog-tools-check:
    git-cliff --version
    test "$(git-cliff --version)" = "git-cliff {{ git_cliff_version }}"

# Check the lockfile, Justfiles, Python policies, and workflows.
check: lock-check justfile-check newline-check python-check workflow-check

# Validate existing artifacts without rebuilding them (also used by native CI).
check-dist:
    uv run --locked python scripts/check_install.py

# Exercise only real changelog generation from existing wheel/sdist installations.
check-dist-changelog: changelog-tools-check
    uv run --locked python scripts/check_install.py --changelog-only

# Install real tools and verify setup on disposable GitHub-hosted runners only.
check-setup:
    uv run --locked --no-sync --no-python-downloads python scripts/check_setup.py

# Check policy and artifacts, then overlap source and isolated installation tests.
ci: check build publish-check ci-tests

[parallel]
[private]
ci-tests: coverage check-dist

# Preview obsolete tool installs and retained coverage; pass --apply to remove them.
clean *args:
    uv run --locked --no-sync --no-python-downloads research-repo-tools clean "$@"

# Preview retained coverage shards/runs, preserving current reports; pass --apply.
clean-coverage *args:
    uv run --locked --no-sync --no-python-downloads research-repo-tools coverage clean "$@"

# Run tests once with branch/subprocess coverage and write a Cobertura report.
coverage *args:
    uv run --locked python scripts/run_coverage.py {{ pytest_parallel }} "$@"

# Show command help when invoked without a recipe.
[default]
[private]
default: help

# Preview a configured Python/Cargo source transition; pass --apply to publish it.
dependency-source name *args:
    uv run --locked research-repo-tools deps source "$@"

# List recipes and arguments in lexicographic order.
help:
    @just --justfile {{ quote(justfile()) }} --list

# Build and check isolated wheel and source-distribution installations.
install-check: build publish-check check-dist

# Check the maintainer and packaged consumer recipes with the pinned Just formatter.
justfile-check:
    uv run --locked just --justfile {{ quote(justfile()) }} --fmt --check
    uv run --locked just --justfile src/research_repo_tools/templates/justfile --fmt --check

# Verify the manifest and lock agree without changing dependencies.
lock-check:
    uv lock --check

# Reject implicit platform-dependent newlines in Python text-file writes.
newline-check:
    uv run --locked python scripts/check_newlines.py

# Save independent source assertions; fetching needs explicit authorization flags.
performance-prepare configuration *args:
    uv run --locked research-repo-tools performance prepare "$@"

# Publish retained results using saved or four explicit assertions; never measure.
performance-readme configuration *args:
    uv run --locked research-repo-tools performance readme "$@"

# Measure the prepared pair and retain/promote its report; README is independent.
performance-release configuration *args:
    uv run --locked research-repo-tools performance release "$@"

# Check the current wheel and sdist for PyPI without building or uploading.
publish-check:
    uv run --locked python scripts/check_publish.py

# Check lint, formatting, and types for the complete tracked/nonignored Python inventory.
python-check:
    uv run --locked --no-sync --no-python-downloads research-repo-tools python check

# Prepare drafts, retrieve original receipts, verify targets, or upload attachments.
release-assets +args:
    uv run --locked research-repo-tools release assets "$@"

# Dispatch verification of the configured benchmark attachment.
release-benchmarks tag *args:
    uv run --locked python scripts/release_handoff.py workflow benchmarks "$@"

# Read-only publication preflight; does not create or push a tag.
release-check tag:
    uv run --locked research-repo-tools release check "$1"

# Verify selected published upstream dependencies before release work.
release-dependencies:
    uv run --locked research-repo-tools release dependencies

# Rebuild configured source dependencies and authenticate local wheel outputs.
release-dependency-builds:
    uv run --locked research-repo-tools release dependency-builds

# Wait for draft preparation, capture or revalidate the target, and print its path.
release-draft tag:
    @uv run --locked python scripts/release_handoff.py draft "$1"

# Save signed evidence locally and on an existing tracker, or run shared evidence commands.
release-evidence *args:
    case "${1-}" in \
        ''|[0-9]*) uv run --locked python scripts/release_handoff.py evidence "$@" ;; \
        *) uv run --locked research-repo-tools release evidence "$@" ;; \
    esac

# Prepare a first release after verifying empty stable published history.
release-first tag date:
    uv run --locked research-repo-tools release update "$1" --first-release --date "$2"

# Compare the captured GitHub draft and changelog with the staged transfer.
release-inspect tag:
    uv run --locked python scripts/release_handoff.py workflow inspect "$1"

# Print release notes from the root changelog or an archive.
release-notes tag:
    uv run --locked research-repo-tools changelog notes "$1"

# Publish the reviewed GitHub draft using its frozen full inventory.
release-publish tag *args:
    uv run --locked python scripts/release_handoff.py workflow publish "$@" --approve

# Recover an unpublished candidate one step at a time: record, notes, tag, push.
release-recover action tag:
    @uv run --locked python scripts/release_recovery.py "$1" "$2"

# Check the configured package's exact registry version without uploading.
release-registry tag +args:
    uv run --locked research-repo-tools release registry "$@"

# Save verified PR source-check evidence for an explicit squash release commit.
release-reuse commit +args:
    uv run --locked research-repo-tools release reuse "$@"

# Compare the full draft inventory with the accepted files and freeze its digest.
release-review tag:
    uv run --locked python scripts/release_handoff.py workflow review "$1"

# Resolve, record, install or verify an independently selected release runtime.
release-runtime +args:
    uv run --locked research-repo-tools release runtime "$@"

# Stage or resume the authenticated release on its original draft.
release-stage *args:
    uv run --locked python scripts/release_handoff.py workflow stage "$@" --approve

# Inspect the retained records for this release commit.
release-status *args:
    uv run --locked python scripts/release_handoff.py workflow status "$@"

# Request the protected registry deployment or resume its existing run.
release-upload tag *args:
    uv run --locked python scripts/release_handoff.py workflow upload "$@" --approve

# Verify the exact published package against the reviewed assets.
release-verify tag *args:
    uv run --locked python scripts/release_handoff.py workflow verify "$@"

# Require synchronized package metadata and complete dated release notes.
release-version-check:
    uv run --locked research-repo-tools release check --final-release

# Review branch and local changes with CodeRabbit against a verified origin/main by default.
review base="origin/main":
    uv run --locked research-repo-tools review branch --base="$1"

# Decline a saved CodeRabbit quote without invoking the service.
review-deny pending:
    uv run --locked research-repo-tools review deny "$1"

# Resume one approved quote; requires explicit identity and unenforced-price consent.
review-resume *args:
    uv run --locked research-repo-tools review resume "$@"

# Review only staged, unstaged, and non-ignored untracked changes with CodeRabbit.
review-uncommitted:
    uv run --locked research-repo-tools review uncommitted

# Audit locked dependencies and scan full history/current files for secrets.
security: audit security-secrets

# Compare a proposed Gitleaks configuration with the baseline.
security-check-exceptions candidate *args:
    uv run --locked research-repo-tools security check-exceptions "$@"

# Summarize existing redacted Gitleaks reports.
security-findings *args:
    uv run --locked research-repo-tools security findings "$@"

# Scan full history and current tracked/nonignored files with managed Gitleaks.
security-secrets *args:
    uv run --locked research-repo-tools security secrets "$@"

# Verify the pinned Semgrep extra in the shared locked Python environment.
semgrep-setup:
    uv run --locked research-repo-tools semgrep setup

# Install user Just and synchronize the declared development environment.
setup:
    uv run --locked research-repo-tools setup

# Synchronize the locked development environment.
sync:
    uv sync --locked

# Create a local annotated release tag after checking final metadata.
tag tag *args:
    uv run --locked research-repo-tools changelog tag "$@"

# Preview the release annotation without changing Git state.
tag-preview tag *args:
    uv run --locked research-repo-tools changelog tag "$@" --dry-run

# Export a packaged configuration or workflow template.
templates +args:
    uv run --locked research-repo-tools templates "$@"

# Run the Python test suite.
test *args:
    uv run --locked pytest {{ pytest_parallel }} "$@"

# Verify an exact release or GitHub commit, then run isolated shared tooling.
tooling-run +args:
    uv run --no-config --no-project --isolated --managed-python --python 3.15 --script src/research_repo_tools/tooling_runtime.py "$@"

# Upgrade tools and Python dependencies, synchronize dev, then audit final locks.
update: update-tools update-dependencies

# Update Python dependencies without upgrading uv, then audit the final lock.
update-dependencies: update-python-dependencies audit

# Update main dependency-group pins, then upgrade and sync all declared Python projects.
update-python-dependencies:
    uv run --locked research-repo-tools deps update-python --all-projects

# Upgrade uv without repeating shell/bootstrap configuration.
update-tools: update-uv

# Upgrade uv through its installation owner and reconcile the project pin.
update-uv *args:
    uv run --no-config --no-sync --no-python-downloads research-repo-tools deps update-uv "$@"

# Update release metadata; optional flags select an explicit predecessor or date.
update-version tag *args:
    uv run --locked research-repo-tools release update "$@"

# Run actionlint and zizmor with authenticated online audits when available.
workflow-check:
    uv run --locked actionlint
    uv run --locked actionlint src/research_repo_tools/templates/publish-crates.yml src/research_repo_tools/templates/publish-python.yml src/research_repo_tools/templates/verify-release-crates.yml src/research_repo_tools/templates/verify-release-python.yml src/research_repo_tools/templates/zizmor.yml
    uv run --locked research-repo-tools zizmor check .github src/research_repo_tools/templates/publish-crates.yml src/research_repo_tools/templates/publish-python.yml src/research_repo_tools/templates/verify-release-crates.yml src/research_repo_tools/templates/verify-release-python.yml src/research_repo_tools/templates/zizmor.yml
