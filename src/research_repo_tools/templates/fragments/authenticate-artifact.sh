set -euo pipefail
[[ "$HANDOFF_ID" =~ ^[1-9][0-9]*$ && "$HANDOFF_DIGEST" =~ ^[0-9a-f]{64}$ ]] || { echo 'Invalid producer artifact ID or digest' >&2; exit 1; }
[[ "$HANDOFF_ATTEMPT" == "$GITHUB_RUN_ATTEMPT" ]] || {
  echo 'Producer attempt changed' >&2
  if [[ "$HANDOFF_PREFIX" == cargo-producer ]]; then
    echo 'Select Re-run all jobs so the Cargo package producer also runs in this attempt.' >&2
  fi
  exit 1
}
workflow=${GITHUB_WORKFLOW_REF#"$GITHUB_REPOSITORY/"}
workflow=${workflow%"@$GITHUB_REF"}
gh api "repos/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID" |
  jq -e --arg path "$workflow" '
    if (.id|tostring) != env.GITHUB_RUN_ID or (.run_attempt|tostring) != env.HANDOFF_ATTEMPT then error("Producer run or attempt changed")
    elif (.path != $path and .path != ($path + "@" + env.GITHUB_REF_NAME) and .path != ($path + "@" + env.GITHUB_REF)) or
      .event != env.GITHUB_EVENT_NAME or .head_sha != env.GITHUB_SHA or .head_branch != env.GITHUB_REF_NAME then error("Producer workflow, event or ref changed")
    elif .repository.full_name != env.GITHUB_REPOSITORY or .head_repository.full_name != env.GITHUB_REPOSITORY or
      (.repository.id|tostring) != env.GITHUB_REPOSITORY_ID or .head_repository.id != .repository.id then error("Producer repository changed")
    else true end' >/dev/null
gh api "repos/$GITHUB_REPOSITORY/actions/artifacts/$HANDOFF_ID" |
  jq -e 'if (.id|tostring) != env.HANDOFF_ID or .name != (env.HANDOFF_PREFIX + "-" + env.GITHUB_RUN_ID + "-" + env.HANDOFF_ATTEMPT)
      then error("Producer artifact ID or name changed")
    elif .expired != false or (.size_in_bytes|type) != "number" or .size_in_bytes <= 0 then error("Producer artifact is expired or empty")
    elif .digest != ("sha256:" + env.HANDOFF_DIGEST) then error("Producer artifact digest changed")
    elif (.workflow_run | (.id|tostring) != env.GITHUB_RUN_ID or .head_sha != env.GITHUB_SHA or .head_branch != env.GITHUB_REF_NAME or
      (.repository_id|tostring) != env.GITHUB_REPOSITORY_ID or .head_repository_id != .repository_id) then error("Producer artifact belongs to a different run")
    else true end' >/dev/null
