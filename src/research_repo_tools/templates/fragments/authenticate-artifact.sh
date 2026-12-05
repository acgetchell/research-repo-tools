set -euo pipefail
[[ "$HANDOFF_ID" =~ ^[1-9][0-9]*$ && "$HANDOFF_DIGEST" =~ ^[0-9a-f]{64}$ ]] || exit 1
[[ "$HANDOFF_ATTEMPT" == "$GITHUB_RUN_ATTEMPT" ]] || exit 1
workflow=${GITHUB_WORKFLOW_REF#"$GITHUB_REPOSITORY/"}
workflow=${workflow%"@$GITHUB_REF"}
gh api "repos/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID" |
  jq -e --arg path "$workflow" '
    (.id|tostring) == env.GITHUB_RUN_ID and (.run_attempt|tostring) == env.HANDOFF_ATTEMPT and
    (.path == $path or .path == ($path + "@" + env.GITHUB_REF_NAME) or .path == ($path + "@" + env.GITHUB_REF)) and
    .event == env.GITHUB_EVENT_NAME and .head_sha == env.GITHUB_SHA and .head_branch == env.GITHUB_REF_NAME and
    .repository.full_name == env.GITHUB_REPOSITORY and .head_repository.full_name == env.GITHUB_REPOSITORY and
    (.repository.id|tostring) == env.GITHUB_REPOSITORY_ID and .head_repository.id == .repository.id' >/dev/null
gh api "repos/$GITHUB_REPOSITORY/actions/artifacts/$HANDOFF_ID" |
  jq -e '(.id|tostring) == env.HANDOFF_ID and .expired == false and .size_in_bytes > 0 and
    .name == (env.HANDOFF_PREFIX + "-" + env.GITHUB_RUN_ID + "-" + env.HANDOFF_ATTEMPT) and
    .digest == ("sha256:" + env.HANDOFF_DIGEST) and
    (.workflow_run | (.id|tostring) == env.GITHUB_RUN_ID and .head_sha == env.GITHUB_SHA and .head_branch == env.GITHUB_REF_NAME and
    (.repository_id|tostring) == env.GITHUB_REPOSITORY_ID and .head_repository_id == .repository_id)' >/dev/null
