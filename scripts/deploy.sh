#!/usr/bin/env bash
# Deploys this checkout's HEAD so that every hook and `bridge` call runs either the old release or the new one whole:
# each release is a venv of its own under ~/.local/share/bridge/releases, and ~/.local/bin/{bridge,bridge-hook,guild}
# reach it through one symlink, ~/.local/share/bridge/current, swapped by rename. A running process keeps its release:
# its interpreter and site-packages are named by the release's own path, never by `current`.
#
#   scripts/deploy.sh                 deploy HEAD (a clean tree only), stopping at the first failed step
#   scripts/deploy.sh --replace-live  the same, also when HEAD does not contain the live release's commit
#   scripts/deploy.sh rollback        point `current` back at the release before it, re-install its hooks, restart serve
#
# With GUILD_HOME set to a home that `guild new` made, all of it (releases, links, state, hooks, service) is that
# Guild's own, inside the home.
set -Eeuo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
state=${BRIDGE_STATE_DIR:-$HOME/.local/state/bridge}
root=$HOME/.local/share/bridge
releases=$root/releases
current=$root/current
previous=$root/previous
bin=$HOME/.local/bin
deploy_command=$repo/scripts/deploy.sh
if [ -n "${GUILD_HOME:-}" ]; then
  GUILD_HOME=${GUILD_HOME%/}
  name=${GUILD_HOME##*/}
  if [ "${GUILD_HOME#/}" = "$GUILD_HOME" ] || [ "${name#.guild-}" = "$name" ] || [ ! -f "$GUILD_HOME/config.toml" ]; then
    echo "deploy: GUILD_HOME must be the full path of a .guild-<name> folder made by guild new, not '$GUILD_HOME'" >&2
    exit 1
  fi
  state=${BRIDGE_STATE_DIR:-$GUILD_HOME/state}
  root=$GUILD_HOME
  releases=$root/releases
  current=$root/current
  previous=$root/previous
  bin=$GUILD_HOME/bin
  deploy_command="GUILD_HOME=$(printf %q "$GUILD_HOME") $deploy_command"
  export GUILD_HOME CLAUDE_CONFIG_DIR=$GUILD_HOME/claude
fi
# Made before a home's first swap, gone once that deploy is through: its retry is a first deploy too.
unfinished=$root/first-deploy-unfinished
first_in_home=
[ -z "${GUILD_HOME:-}" ] || { [ -L "$current" ] && [ ! -e "$unfinished" ]; } || first_in_home=1
keep=5
keep_db_copies=20
pinpoint_ref=a96619cde6e64fc01a681831265d32c2012863ec
# Tests set a check that opens no agterm tab and starts no Claude.
check=${BRIDGE_DEPLOY_CHECK:-deploy-check}
# Tests set a type check that needs no network: pyright fetches its own Node package on first use under a new HOME.
typecheck=${BRIDGE_DEPLOY_TYPECHECK:-uv run --frozen pyright}
export PATH="$bin:$PATH"
mkdir -p "$root"
# One deploy or rollback at a time; the kernel drops the lock when the script exits, however it ends.
[ -n "${BRIDGE_DEPLOY_LOCKED:-}" ] || BRIDGE_DEPLOY_LOCKED=1 exec lockf -t 0 "$root/deploy.lock" "$0" ${1+"$@"}

step=start
swapped=
fail() {
  echo "deploy: stopped at '$step' (exit $1)${2:+: $2}" >&2
  [ -z "$swapped" ] || [ -n "$first_in_home" ] || echo "deploy: the new release is live; to go back: $deploy_command rollback" >&2
  exit 1
}
# bash 3.2 runs it inside $(...) too, so a lookup that may find nothing is allowed to fail in there.
trap 'fail $?' ERR

point() {
  ln -sfn "$2" "$1.new.$$"
  # BSD mv -h renames over the link itself, atomically, instead of moving into the directory it points at; a GNU
  # mv earlier on PATH (Homebrew coreutils) has no -h.
  /bin/mv -fh "$1.new.$$" "$1"
}

link_entry_points() {
  local name
  for name in bridge bridge-hook guild; do
    [ "$(readlink "$bin/$name" 2>/dev/null || true)" = "$current/bin/$name" ] || point "$bin/$name" "$current/bin/$name"
  done
}

restart_and_hook() {
  step="bridge install-hooks"
  bridge install-hooks
  step="bridge restart-service"
  if [ -z "${GUILD_HOME:-}" ]; then
    bridge restart-service
  elif ! bridge restart-service 2>/dev/null; then
    # Nothing to restart: a home's first deploy, or one after it that failed before the service was there.
    step="bridge install-service"
    bridge install-service
  fi
}

if [ "${1:-}" = rollback ]; then
  step="rollback: find the previous release"
  [ -L "$previous" ] && [ -L "$current" ] || fail 1 "no $previous or $current to swap"
  from=$(readlink "$current")
  to=$(readlink "$previous")
  [ -x "$to/bin/bridge" ] || fail 1 "$to has no bin/bridge"
  step="rollback: swap $current to $to (was $from)"
  point "$current" "$to"
  point "$previous" "$from"
  link_entry_points
  restart_and_hook
  echo "deploy: rolled back to $to (was $from); ${GUILD_HOME:+GUILD_HOME=$GUILD_HOME }scripts/deploy.sh rollback again returns to it"
  exit 0
fi
replace_live=
[ "${1:-}" != --replace-live ] || { replace_live=1; shift; }
[ $# -eq 0 ] || fail 2 "usage: scripts/deploy.sh [--replace-live | rollback]"

step="check the checkout"
dirty=$(git -C "$repo" status --porcelain)
[ -z "$dirty" ] || fail 1 "uncommitted changes in $repo; a release is a commit"
sha=$(git -C "$repo" rev-parse --short=12 HEAD)
release=$releases/$(date -u +%Y%m%dT%H%M%SZ)-$sha
venv=$release/bridge
logs=$state/deploys
mkdir -p "$logs" "$state/backups" "$releases"

# A release is named <stamp>-<sha12>; uv's own venv, live before the first deploy or after rolling back to it, has no
# commit to keep.
step="keep the live commit"
live=$(readlink "$current" 2>/dev/null || true)
if [ -z "$replace_live" ] && [ "${live#"$releases"/}" != "$live" ]; then
  live=$(basename "$(dirname "$live")")
  live=${live#*-}
  git -C "$repo" merge-base --is-ancestor "$live" HEAD 2>/dev/null \
    || fail 1 "the live release is $live, which $sha does not contain (unpushed, or from another clone): rebase onto it or push it first; ${GUILD_HOME:+GUILD_HOME=$GUILD_HOME }scripts/deploy.sh --replace-live drops it, ${GUILD_HOME:+GUILD_HOME=$GUILD_HOME }scripts/deploy.sh rollback goes back one release"
fi

# What the push would refuse must not go live first: the clone's pre-push hook, if any, over origin/main..HEAD.
step="pre-push hook"
base=$(git -C "$repo" rev-parse -q --verify origin/main || echo 0000000000000000000000000000000000000000)
url=$(git -C "$repo" remote get-url --push origin 2>/dev/null || true)
# Run by path, not `git hook run`, whose --to-stdin needs git 2.40; --git-path follows core.hooksPath.
(
  cd "$repo"
  hook=$(git rev-parse --git-path hooks/pre-push)
  [ ! -x "$hook" ] || "$hook" origin "$url" <<<"HEAD $(git rev-parse HEAD) refs/heads/main $base"
) >"$logs/$sha-pre-push.txt" 2>&1 || fail $? "the push would be refused: see $logs/$sha-pre-push.txt"

step="pyright"
(cd "$repo" && $typecheck) >"$logs/$sha-pyright.txt" 2>&1 || fail $? "type errors: see $logs/$sha-pyright.txt"
step="tests"
# The full suite against this commit, on the worker host if one is set; tests set one that runs nothing. With the host
# down, BRIDGE_DEPLOY_TESTS='env GUILD_TESTS_ON_MAC=1 uv run --frozen pytest -q -n auto' runs it on this Mac instead.
passed_before() {
  local log=$HOME/.local/state/bridge/deploys/$sha-tests.txt
  [ -n "${GUILD_HOME:-}" ] && [ -f "$log" ] && [ "$(tail -n 1 "$log")" = "host-suite: pyright clean" ] || return 1
  # The last pytest summary: a serial rerun's, when flaky tests had one.
  case $(grep -E ' in [0-9.]+s' "$log" | tail -n 1 || true) in *failed* | *error*) return 1 ;; *passed*) return 0 ;; esac
  return 1
}
if passed_before; then
  tests_already_passed=1
  echo "deploy: tests not run again: this commit passed them, see $HOME/.local/state/bridge/deploys/$sha-tests.txt"
fi
if [ -n "${tests_already_passed:-}" ]; then
  :
elif [ -n "${BRIDGE_DEPLOY_TESTS:-}" ]; then
  (cd "$repo" && $BRIDGE_DEPLOY_TESTS)
else
  "$repo/scripts/host-suite.sh" "$sha"
fi >"$logs/$sha-tests.txt" 2>&1 \
  || { rc=$?; tail -n 1 "$logs/$sha-tests.txt" >&2; fail $rc "tests failed: see $logs/$sha-tests.txt"; }
if grep -q '^host-suite: FLAKY' "$logs/$sha-tests.txt"; then
  echo "deploy: flaky tests (failed in parallel, passed alone), fix them:" >&2
  grep -h '^FAILED' "$logs/$sha-tests.txt" | sort -u >&2 || true
fi
was=
if [ -z "$first_in_home" ]; then
  step="find the installed bridge"
  command -v bridge >/dev/null || fail 1 "no bridge on PATH; install it once with uv tool install (README)"

  step="find the release to roll back to"
  if [ -L "$current" ]; then
    was=$(readlink "$current")
  else
    # The first deploy moves off uv's own tool venv; it stays where it is, as the release to roll back to.
    running=$(readlink -f "$bin/bridge")
    was=$(dirname "$(dirname "$running")")
  fi
  [ -f "$was/pyvenv.cfg" ] && [ -x "$was/bin/bridge" ] || fail 1 "$was is not a bridge venv"

  step="deploy-check before"
  bridge "$check" >"$logs/$sha-check-before.txt" 2>&1 || fail $? "see $logs/$sha-check-before.txt"

  step="back up bridge.db"
  # Pruned to one fewer before the new copy is made, so the new copy is never among those deleted.
  "$repo/scripts/prune-old-files.sh" "$state/backups" 'bridge-pre-*.db' $((keep_db_copies - 1)) >>"$logs/pruned-db-copies.txt"
  sqlite3 -cmd ".timeout 15000" "$state/bridge.db" ".backup '$state/backups/bridge-pre-$sha.db'"
fi

step="install $sha into $release"
# The bin links uv makes go into the release, so uv never touches ~/.local/bin.
# --reinstall rebuilds: without it uv reuses its cached wheel of the same version, which is the last build, not HEAD.
UV_TOOL_DIR=$release UV_TOOL_BIN_DIR=$release/links uv tool install --reinstall --compile-bytecode "$repo" \
  >"$logs/$sha-install.txt" 2>&1 || { rm -rf "$release"; fail 1 "see $logs/$sha-install.txt"; }
"$venv/bin/bridge" --help >/dev/null || { rm -rf "$release"; fail 1 "the new release does not start"; }
installed=$("$venv/bin/python" -c 'import bridge, os; print(os.path.dirname(bridge.__file__))')
diff -rq -x __pycache__ -x pinpoint.iife.js "$repo/src/bridge" "$installed" >"$logs/$sha-diff.txt" 2>&1 \
  || { rm -rf "$release"; fail 1 "the release is not this checkout's code: see $logs/$sha-diff.txt"; }

# The page widget is the public pinpoint library's browser build, pinned here and fetched once per pin; without it the
# pages simply have no pinpoint, and the deploy goes on.
step="fetch pinpoint"
bundle=$root/pinpoint/$pinpoint_ref.js
fetch_pinpoint() {
  local tmp
  tmp=$(mktemp -d)
  (cd "$tmp" && npm pack --silent "github:Yuvasee/pinpoint#$pinpoint_ref" && tar xzf pinpoint-*.tgz package/dist/pinpoint.iife.js) \
    && [ -s "$tmp/package/dist/pinpoint.iife.js" ] && mkdir -p "$root/pinpoint" \
    && mv "$tmp/package/dist/pinpoint.iife.js" "$bundle.part" && mv "$bundle.part" "$bundle"
  local rc=$?
  rm -rf "$tmp"
  return $rc
}
if [ -s "$bundle" ] || fetch_pinpoint >"$logs/$sha-pinpoint.txt" 2>&1; then
  cp "$bundle" "$installed/web/pinpoint.iife.js"
else
  echo "deploy: warning: no pinpoint on the pages, its bundle could not be fetched: see $logs/$sha-pinpoint.txt" >&2
fi

step="swap $current to $venv (was ${was:-nothing})"
if [ -n "$first_in_home" ]; then touch "$unfinished"; else point "$previous" "$was"; fi
point "$current" "$venv"
swapped=1
link_entry_points
if [ -n "$first_in_home" ]; then
  echo "deploy: $sha is live in $GUILD_HOME, its first release"
else
  echo "deploy: $sha is live (was $was); to go back: $deploy_command rollback"
fi

if [ -n "${GUILD_HOME:-}" ]; then
  step="refresh the bridge skill"
  "$venv/bin/python" -I -c 'import sys; from pathlib import Path; from bridge.new_guild import copy_skill
copy_skill(Path(sys.argv[1]), Path(sys.argv[2]))' "$repo/agent/skills/bridge" "$GUILD_HOME"
fi
restart_and_hook

step="deploy-check after"
if [ -n "$first_in_home" ]; then
  rm -f "$unfinished"
  # The check starts a Claude, which has no login in a new home yet.
  echo "deploy: deploy-check not run: log in to this Guild's Claude first; the next deploy runs it"
else
  bridge "$check" >"$logs/$sha-check-after.txt" 2>&1 || fail $? "see $logs/$sha-check-after.txt"
fi

# A host worker reads the skill and overlay from its host's copy, which otherwise changes only when one starts there.
step="sync rules to remotes"
bridge sync-rules >"$logs/$sha-sync-rules.txt" 2>&1 \
  || echo "deploy: warning: a remote's skill or overlay is not in step with this Mac: see $logs/$sha-sync-rules.txt" >&2

step="prune old releases"
keep_now=$(dirname "$(readlink "$current")")
keep_prev=
[ ! -L "$previous" ] || keep_prev=$(dirname "$(readlink "$previous")")
# A remote host tab or a night's dream can outlive several deploys and still read its release's files.
in_use=$(ps -axww -o command=)
find "$releases" -mindepth 1 -maxdepth 1 -type d | sort -r | tail -n +$((keep + 1)) | while read -r old; do
  case $in_use in *"$old/"*) continue ;; esac
  [ "$old" = "$keep_now" ] || [ "$old" = "$keep_prev" ] || rm -rf "$old"
done

[ -z "$first_in_home" ] || { echo "deploy: done; logs in $logs"; exit 0; }
echo "deploy: done; checks in $logs/$sha-check-{before,after}.txt, database copy in $state/backups/bridge-pre-$sha.db"
