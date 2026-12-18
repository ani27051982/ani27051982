#!/usr/bin/env bash
# Publish the badge files in a folder (default .coverage-badges) to the
# "badges" branch, so README badges always show the latest CI figure.
# Runs only for pushes to the default branch. The job needs
#   permissions: contents: write
# and an actions/checkout step (it reuses the checkout's credentials).
# With BADGE_GROUP=java set, it also refreshes java.json/java.svg on the
# branch with the lowest figure among the java--*.json badges there.
# Author: Animesh Kumar Dubey
set -euo pipefail

SRC="${1:-.coverage-badges}"
BRANCH="${BADGE_BRANCH:-badges}"
DEFAULT_REF="refs/heads/${DEFAULT_BRANCH:-main}"

if [ "${GITHUB_EVENT_NAME:-}" != "push" ] || [ "${GITHUB_REF:-}" != "$DEFAULT_REF" ]; then
  echo "Not a push to the default branch; badges not published."
  exit 0
fi
if [ ! -d "$SRC" ] || [ -z "$(ls -A "$SRC")" ]; then
  echo "No badge files in $SRC."
  exit 0
fi
SRC="$(cd "$SRC" && pwd)"
ROOT="$(git rev-parse --show-toplevel)"
WORK="$(mktemp -d)"

cd "$ROOT"
# Commit as the Actions bot without touching any git config.
export GIT_AUTHOR_NAME="github-actions[bot]" GIT_COMMITTER_NAME="github-actions[bot]"
export GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com"
export GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"

for attempt in 1 2 3 4 5 6; do
  rm -rf "$WORK/b"
  git worktree prune
  git branch -D "tmp-$BRANCH" >/dev/null 2>&1 || true
  # ls-remote exits 2 only when the branch truly doesn't exist; any other
  # failure (GitHub down, network) is retried rather than taken as "absent".
  set +e
  git ls-remote --exit-code --heads origin "refs/heads/$BRANCH" >/dev/null 2>&1
  remote_state=$?
  set -e
  if [ "$remote_state" -eq 0 ]; then
    if ! git fetch --quiet --depth 1 origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH"; then
      echo "Could not fetch $BRANCH (attempt $attempt); retrying."
      sleep $((attempt * 5 + RANDOM % 5)); continue
    fi
    git worktree add --quiet --detach "$WORK/b" "origin/$BRANCH"
  elif [ "$remote_state" -eq 2 ]; then
    git worktree add --quiet --detach "$WORK/b" HEAD
    (cd "$WORK/b" && git checkout --quiet --orphan "tmp-$BRANCH" && git rm -rq --cached . && git clean -fdxq)
    printf '# Coverage badges\n\nWritten by CI on every push to the default branch. Do not edit by hand.\n' > "$WORK/b/README.md"
  else
    echo "Could not reach origin (attempt $attempt); retrying."
    sleep $((attempt * 5 + RANDOM % 5)); continue
  fi
  cp "$SRC"/* "$WORK/b/"
  if [ -n "${BADGE_GROUP:-}" ]; then
    python3 "$ROOT/.github/scripts/coverage_badge.py" --group "$BADGE_GROUP" --name "$BADGE_GROUP" \
      --label "${BADGE_GROUP_LABEL:-coverage (lowest)}" --fail-under 0 --out "$WORK/b" >/dev/null
  fi
  (
    cd "$WORK/b"
    git add -A
    if git diff --cached --quiet; then
      echo "Badges unchanged."
      exit 0
    fi
    # set -e is off inside a subshell on the left of &&, so check each step:
    # a push rejected by a parallel job must fall through to the retry.
    git commit --quiet --no-gpg-sign -m "Update coverage badges for ${GITHUB_SHA:0:7} [skip ci]" || exit 1
    git push --quiet origin "HEAD:refs/heads/$BRANCH" || exit 1
    echo "Badges published to $BRANCH."
  ) && { git worktree remove --force "$WORK/b"; exit 0; }
  git worktree remove --force "$WORK/b" || true
  echo "Push to $BRANCH was rejected (attempt $attempt); retrying."
  sleep $((attempt * 3 + RANDOM % 5))
done
echo "Could not publish badges after 6 attempts." >&2
exit 1
