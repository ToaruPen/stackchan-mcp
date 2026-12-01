#!/usr/bin/env bash
# Decide which Build jobs need to run from the files a PR or push changed.
#
# Prints `firmware=true|false` and `gateway=true|false` for $GITHUB_OUTPUT.
# Diagnostics go to stderr so they show in the job log only.
#
# Inputs (environment):
#   EVENT_NAME  github.event_name
#   BASE_SHA    pull_request: PR base commit
#   HEAD_SHA    pull_request: PR head commit / push: pushed commit
#   BEFORE_SHA  push: commit the branch pointed at before the push
#
# Anything this script cannot classify confidently (manual runs, new
# branches, force pushes, edits to the workflow itself) builds everything.
set -euo pipefail

run_all() {
  echo "Building everything: $1" >&2
  echo "firmware=true"
  echo "gateway=true"
  exit 0
}

case "${EVENT_NAME:-}" in
  pull_request)
    range="${BASE_SHA:?}...${HEAD_SHA:?}"
    ;;
  push)
    if [ -z "${BEFORE_SHA:-}" ] || [ "${BEFORE_SHA}" = "0000000000000000000000000000000000000000" ]; then
      run_all "push has no previous commit"
    fi
    if ! git cat-file -e "${BEFORE_SHA}^{commit}" 2>/dev/null; then
      run_all "previous commit ${BEFORE_SHA} is not in history (force push?)"
    fi
    range="${BEFORE_SHA}..${HEAD_SHA:?}"
    ;;
  *)
    run_all "${EVENT_NAME:-unknown} event"
    ;;
esac

# --no-renames lists a moved file as a deletion plus an addition, so moving
# a file out of firmware/ or gateway/ still runs the side that lost it.
changed=$(git diff --name-only --no-renames "$range")
echo "Changed files in $range:" >&2
printf '%s\n' "$changed" >&2

firmware=false
gateway=false
while IFS= read -r f; do
  case "$f" in
    .github/workflows/build.yml | .github/scripts/detect-build-areas.sh)
      firmware=true
      gateway=true
      ;;
    firmware/* | .gitmodules)
      firmware=true
      ;;
    gateway/*)
      gateway=true
      ;;
  esac
done <<EOF
$changed
EOF

echo "firmware=$firmware" >&2
echo "gateway=$gateway" >&2
echo "firmware=$firmware"
echo "gateway=$gateway"
