#!/usr/bin/env bash
# Runs the whole test suite on the worker host against exactly one commit, and exits with its result:
#
#   scripts/host-suite.sh [<commit>]   default HEAD; uncommitted changes are not sent
#
# The host is the bridge config's worker_host (its [[remotes]] ssh name), or GUILD_SUITE_HOST; with neither, the suite
# runs on this machine. The commit goes by git push into one bare clone on the host, ~/.cache/guild-host-suite/repo.git;
# each run gets a throwaway worktree, venv and test temp dir under /var/tmp, outside /tmp (where pages refuse a source)
# and below no .mcp.json or .claude. Failures rerun serially once: what passes alone is named FLAKY, so it gets fixed.
set -Eeuo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
sha=$(git -C "$repo" rev-parse --verify "${1:-HEAD}^{commit}")
host=${GUILD_SUITE_HOST:-$(cd "$repo" && uv run --frozen --quiet python -c '
from bridge.config import load_config
c = load_config()
print(next((r.ssh for r in c.remotes if r.name == c.worker_host), c.worker_host))')}

# The parentheses make bash read the whole script before running it, so nothing a test starts can read the rest from
# stdin; and they keep set -e from a login shell, where a failing test in ~/.bash_logout turned exit 0 into 1.
suite=$(cat <<'EOF'
(
set -euo pipefail
sha=$1 git=$2
run=$(mktemp -d /var/tmp/guild-host-suite-XXXXXX)
trap 'rm -rf "$run"; git -C "$git" worktree prune' EXIT
git -C "$git" worktree add -q --detach "$run/src" "$sha"
git -C "$git" update-ref -d "refs/heads/suite-$sha"
cd "$run/src"
uv sync --frozen --quiet
export BRIDGE_STATE_DIR=$run/state BRIDGE_CONFIG=$run/config.toml
rc=0
uv run --frozen pytest -q -n auto --basetemp="$run/tmp" -o cache_dir="$run/cache" || rc=$?
# Only failed tests (pytest exit 1) are rerun: a run refused or broken before its tests ran has no failures to rerun.
if [ $rc -eq 1 ]; then
  echo "host-suite: rerunning the failures serially"
  if uv run --frozen pytest -q --lf --lfnf none --basetemp="$run/tmp" -o cache_dir="$run/cache"; then
    echo "host-suite: FLAKY: the failures above passed alone"
    rc=0
  fi
elif [ $rc -ne 0 ]; then
  echo "host-suite: the suite did not run its tests (pytest exit $rc); see above"
fi
# deploy.sh stops at pyright too, so a suite that passes here with type errors would still not deploy.
if ! uv run --frozen pyright > "$run/pyright.txt" 2>&1; then
  grep -E 'error|errors' "$run/pyright.txt" | tail -20
  echo "host-suite: pyright found type errors"
  [ $rc -ne 0 ] || rc=2
else
  echo "host-suite: pyright clean"
fi
exit $rc
) </dev/null
EOF
)

if [ -z "$host" ]; then
  echo "host-suite: $sha here: no worker host is set (worker_host in the bridge config, or GUILD_SUITE_HOST)"
  # A deploy's lock mark would tell the deploys that tests start that they hold the lock already.
  git=$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir)
  exec env -u BRIDGE_DEPLOY_LOCKED GUILD_TESTS_ON_MAC=1 bash -s -- "$sha" "$git" <<<"$suite"
fi

unreachable() { echo "host-suite: cannot reach the worker host $host ($1); the suite did not run" >&2; exit 3; }
ssh -o BatchMode=yes -o ConnectTimeout=30 "$host" 'git init -q --bare ~/.cache/guild-host-suite/repo.git' </dev/null || unreachable "ssh failed"
git -C "$repo" push -q --no-verify "$host:.cache/guild-host-suite/repo.git" "+$sha:refs/heads/suite-$sha" || unreachable "git push failed"

echo "host-suite: $sha on $host"
ssh "$host" bash -l -s -- "$sha" '~/.cache/guild-host-suite/repo.git' <<<"$suite"
