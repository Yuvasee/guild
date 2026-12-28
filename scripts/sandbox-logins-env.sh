#!/bin/bash
# Usage: sandbox-logins-env.sh <owner/repo> <pr> <file>
# Writes the PR sandbox's test logins from its "Sandbox Ready" comment to <file> (mode 600) as DT_<ROLE>_USERNAME and
# DT_<ROLE>_PASSWORD lines, and prints only the key names. Load them with: set -a; . <file>; set +a
# With no logins it writes nothing and exits 1: a fresh sandbox's comment gets them about a minute after it appears.
set -euo pipefail
repo=$1 pr=$2 out=$3
umask 077
rm -f "$out"
comments=$(gh api "repos/$repo/issues/$pr/comments" --paginate \
  --jq '.[] | select(.user.login=="github-actions[bot]" and (.body|contains("**Namespace:**"))) | .body')
printf '%s\n' "$comments" | python3 -c '
import re, sys
lines = []
for role, user, password in re.findall(r"^- ([^:\n]+): `([^`\n]*)` / `([^`\n]*)`\s*$", sys.stdin.read(), re.M):
    key = role.strip().upper().replace(" ", "_")
    lines += [f"DT_{key}_USERNAME={user}", f"DT_{key}_PASSWORD={password}"]
if not lines:
    sys.exit("no logins in the Sandbox Ready comment of " + sys.argv[1] + ": the sandbox is not up yet, or it has none. "
             "On a fresh sandbox try again in a minute.")
with open(sys.argv[2], "w") as out:
    print(*lines, sep="\n", file=out)
' "$repo#$pr" "$out"
cut -d= -f1 "$out" | sort -u
