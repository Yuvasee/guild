#!/usr/bin/env bash
# Deletes all but the newest <keep> files in <dir> whose names match <pattern>, newest by modification time, and
# prints each deleted path with its size in bytes. --dry-run only prints what would go.
#
#   scripts/prune-old-files.sh [--dry-run] <dir> <pattern> <keep>
set -euo pipefail
dry_run=
[ "${1:-}" != --dry-run ] || { dry_run=1; shift; }
[ $# -eq 3 ] || { sed -n '5p' "$0" | sed 's/^# *//' >&2; exit 2; }
dir=$1 pattern=$2 keep=$3
[ -d "$dir" ] || exit 0
cd "$dir"
shopt -s nullglob
# shellcheck disable=SC2206
files=($pattern)
[ ${#files[@]} -gt "$keep" ] || exit 0
ls -t -- "${files[@]}" | tail -n +$((keep + 1)) | while IFS= read -r name; do
  # Opening an evicted iCloud file would download it again, so the size comes from ls.
  size=$(ls -ln -- "$name" | awk '{print $5}')
  if [ -n "$dry_run" ]; then
    echo "would delete $dir/$name ($size bytes)"
  else
    rm -f -- "$name"
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) deleted $dir/$name ($size bytes)"
  fi
done
