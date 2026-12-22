#!/bin/bash
# Usage: sandbox-logins-env.sh <owner/repo> <pr> <file>
# Writes the PR sandbox's test logins from its "Sandbox Ready" comment to <file> (mode 600) as DT_<ROLE>_USERNAME and
# DT_<ROLE>_PASSWORD lines, and prints only the key names. Load them with: set -a; . <file>; set +a
set -euo pipefail
repo=$1 pr=$2 out=$3
umask 077
gh api "repos/$repo/issues/$pr/comments" --paginate \
  --jq '.[] | select(.user.login=="github-actions[bot]" and (.body|contains("**Namespace:**"))) | .body' |
  python3 -c '
import re, sys
for role, user, password in re.findall(r"^- ([^:\n]+): `([^`\n]*)` / `([^`\n]*)`\s*$", sys.stdin.read(), re.M):
    key = role.strip().upper().replace(" ", "_")
    print(f"DT_{key}_USERNAME={user}")
    print(f"DT_{key}_PASSWORD={password}")
' > "$out"
cut -d= -f1 "$out" | sort -u
