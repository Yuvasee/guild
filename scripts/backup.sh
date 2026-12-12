#!/usr/bin/env bash
# Daily encrypted backup of ~/.guild and the bridge DB, for a Mac where they are the only copy.
#
#   scripts/backup.sh               write ~/.guild/backups/<UTC date>.tar.age; the same into a second folder (e.g. one
#                                   iCloud Drive syncs) if one is set: GUILD_BACKUP_COPY_DIR, else the first line of
#                                   ~/.guild/backup-copy-dir.txt. That folder keeps the newest 7. Here the newest 3 stay,
#                                   and an older one stays too while its iCloud copy is not uploaded, up to 7 here
#   scripts/backup.sh dry-run       print which old backups the next backup would delete
#   scripts/backup.sh restore-test  decrypt the newest backup with the keychain identity, check it, delete the plaintext
#   scripts/backup.sh install       run the backup daily at 03:30 through a launchd agent; `uninstall` removes it
#
# Encrypted to the age recipients in ~/.guild/backup-recipient.txt; the identity lives in the keychain:
#   security add-generic-password -s guild-backup -a "$USER" -w "$(cat key.txt)"
# Restore by hand: age -d -i key.txt <file>.tar.age | tar -x   (gives .guild/ and bridge.db)
set -Eeuo pipefail
umask 077

guild=$HOME/.guild
backups=$guild/backups
recipients=$guild/backup-recipient.txt
state=${BRIDGE_STATE_DIR:-$HOME/.local/state/bridge}
db=$state/bridge.db
keep_here=3
max_kept_here=7
keep_copies=7
pick_old_backups=$(cd "$(dirname "$0")" && pwd)/pick-old-backups.awk
dry_run=
label=dev.guild.backup
plist=$HOME/Library/LaunchAgents/$label.plist

work=$(mktemp -d "${TMPDIR:-/tmp}/guild-backup.XXXXXX")
partial=
cleanup() {
  rm -rf "$work"
  [ -z "$partial" ] || rm -f "$partial"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cmd=${1:-backup}
step=start
fail() {
  echo "${0##*/} $cmd: fail at $step (exit $1)" >&2
  exit 1
}
trap 'fail $?' ERR
die() {
  echo "${0##*/} $cmd: fail: $*" >&2
  exit 1
}

backup_names() {
  grep -E '^[0-9]{4}-[0-9]{2}-[0-9]{2}\.tar\.age$' || true
}

list_backups() {
  [ -d "$1" ] || return 0
  (cd "$1" && printf '%s\n' *.tar.age) | backup_names
}

read_copy_dir() {
  local file=$guild/backup-copy-dir.txt dir=${GUILD_BACKUP_COPY_DIR:-}
  [ -n "$dir" ] || [ ! -f "$file" ] || dir=$(grep -Ev '^[[:space:]]*(#|$)' "$file" | head -n 1 || true)
  echo "${dir/#\~/$HOME}"
}

run_backup() {
  step="check inputs"
  [ -s "$recipients" ] || die "put an age public key in $recipients"
  [ -f "$db" ] || die "no bridge DB at $db"
  mkdir -p "$backups"

  step="copy the bridge DB"
  sqlite3 "$db" ".backup \"$work/bridge.db\""

  step="tar and encrypt"
  local name out
  name=$(date -u +%Y-%m-%d).tar.age
  out=$backups/$name
  partial=$out.part
  # Caches the tools fill again by themselves.
  tar -C "$HOME" --exclude .guild/backups --exclude '.guild/codex-home/*/cache' --exclude '.guild/work/*/.cache' \
    --exclude __pycache__ -cf - .guild -C "$work" bridge.db | age -R "$recipients" -o "$partial"
  mv -f "$partial" "$out"
  partial=

  echo "backup: wrote $out ($(du -h "$out" | cut -f1 | tr -d ' '))"

  local copy_dir
  copy_dir=$(read_copy_dir)
  if [ -z "$copy_dir" ]; then
    echo "backup: no copy folder configured (GUILD_BACKUP_COPY_DIR or $guild/backup-copy-dir.txt); local copy only"
    prune_backups_and_copies ""
    return
  fi
  step="copy to $copy_dir"
  mkdir -p "$copy_dir"
  partial=$copy_dir/$name.part
  cp "$out" "$partial"
  mv -f "$partial" "$copy_dir/$name"
  partial=
  echo "backup: copied to $copy_dir/$name"
  prune_backups_and_copies "$copy_dir"
}

# Only an iCloud copy folder can lack an off-Mac copy: iCloud may not have uploaded it. $1 is the copy folder or "".
prune_backups_and_copies() {
  local uploaded=all icloud='' resolved icloud_root
  # Resolved, so a symlink or a .. in the path still reads as iCloud.
  if [ -n "$1" ] && resolved=$(cd -P "$1" 2>/dev/null && pwd -P) \
    && icloud_root=$(cd -P "$HOME/Library/Mobile Documents" 2>/dev/null && pwd -P); then
    case $resolved/ in "$icloud_root"/*) icloud=1 ;; esac
  fi
  if [ -n "$icloud" ]; then
    step="ask iCloud what it has uploaded"
    uploaded=$(list_uploaded "$1")
  fi
  step="prune $backups"
  prune_folder "$backups" "$keep_here" "$max_kept_here" "$uploaded"
  [ -n "$1" ] || return 0
  step="prune $1"
  if [ -z "$icloud" ]; then
    prune_folder "$1" "$keep_copies" "$keep_copies" all
    return
  fi
  # A copy also kept here is not lost with the one in the copy folder.
  prune_folder "$1" "$keep_copies" "$keep_copies" "$uploaded
$(list_backups "$backups" | grep -vxF -f <(awk '{print $2}' "$work/picked") || true)"
  [ -n "$dry_run" ] || evict_uploaded "$1" "$uploaded"
}

# The names of the backups in iCloud folder $1 that iCloud reports uploaded; one it cannot tell about counts as not.
list_uploaded() {
  local paths=() name
  while read -r name; do paths+=("$1/$name"); done < <(list_backups "$1")
  [ ${#paths[@]} -gt 0 ] && command -v osascript >/dev/null || return 0
  if ! osascript -l JavaScript - "${paths[@]}" >"$work/uploaded" <<'EOF'
ObjC.import('Foundation');
function run(argv) {
  return argv.filter(function (path) {
    var value = Ref();
    return $.NSURL.fileURLWithPath(path).getResourceValueForKeyError(value, $.NSURLUbiquitousItemIsUploadedKey, null)
      && value[0] && ObjC.unwrap(value[0]) === true;
  }).join('\n');
}
EOF
  then
    echo "backup: could not ask iCloud what it has uploaded, so none counts as uploaded" >&2
    return 0
  fi
  sed 's|.*/||' "$work/uploaded"
}

# In folder $1 the newest $2 stay; an older one goes when it has an off-Mac copy, else stays until $3 are kept. $4 is
# the names with an off-Mac copy, one per line, or "all". The dry run adds today's file first, as the backup would.
prune_folder() {
  local action name size note lost=''
  {
    [ -z "$dry_run" ] || [ -e "$1/$(date -u +%Y-%m-%d).tar.age" ] || echo "$(date -u +%Y-%m-%d).tar.age only-here"
    list_backups "$1" | sort -r | while read -r name; do
      if [ "$4" = all ] || printf '%s\n' "$4" | grep -qxF -- "$name"; then echo "$name off-mac"; else echo "$name only-here"; fi
    done
  } | awk -v keep="$2" -v cap="$3" -f "$pick_old_backups" >"$work/picked"
  while read -r action name; do
    # ls, as opening an evicted iCloud file would download it again.
    size=$(ls -ln -- "$1/$name" | awk '{print $5}')
    note=
    [ "$action" = delete ] || note=", no off-Mac copy"
    if [ -n "$dry_run" ]; then
      echo "would delete $1/$name ($size bytes)$note"
    else
      rm -f -- "$1/$name"
      echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) deleted $1/$name ($size bytes)$note"
      [ -z "$note" ] || lost="$lost $name"
    fi
  done <"$work/picked"
  [ -z "$lost" ] || echo "backup: deleted from $1 with no off-Mac copy:$lost"
}

# iCloud Drive keeps a copy on this disk too until it is evicted. Only an uploaded one is evicted, so none is lost.
evict_uploaded() {
  local name waiting=
  while read -r name; do
    [ "$name" != "$(date -u +%Y-%m-%d).tar.age" ] || continue
    if printf '%s\n' "$2" | grep -qxF -- "$name"; then
      brctl evict "$1/$name" >/dev/null 2>&1 || echo "backup: iCloud could not evict $name"
    else
      waiting="$waiting $name"
    fi
  done < <(list_backups "$1")
  [ -z "$waiting" ] || echo "backup: not uploaded to iCloud yet, so also kept on this disk:$waiting"
}

run_dry_run() {
  dry_run=1
  prune_backups_and_copies "$(read_copy_dir)"
}

run_restore_test() {
  step="find the newest backup"
  local latest
  latest=$(list_backups "$backups" | sort | tail -n 1)
  [ -n "$latest" ] || die "no backup in $backups"

  step="read the identity"
  local identity=$work/identity
  # Tests have no keychain entry; nothing else should set this.
  if [ -n "${GUILD_BACKUP_TEST_IDENTITY:-}" ]; then
    printf '%s\n' "$GUILD_BACKUP_TEST_IDENTITY" >"$identity"
  else
    security find-generic-password -s guild-backup -a "$USER" -w >"$identity"
  fi

  step="decrypt $latest"
  age -d -i "$identity" -o "$work/backup.tar" "$backups/$latest"
  rm -f "$identity"

  step="list $latest"
  tar -tvf "$work/backup.tar"
  tar -tf "$work/backup.tar" | grep -x '.guild/backup-recipient.txt' >/dev/null || die "$latest has no .guild/backup-recipient.txt"

  step="check the DB copy"
  tar -xf "$work/backup.tar" -C "$work" bridge.db
  local integrity
  integrity=$(sqlite3 "$work/bridge.db" 'PRAGMA integrity_check')
  [ "$integrity" = ok ] || die "integrity_check of bridge.db says: $integrity"
  echo "restore-test: ok ($latest)"
}

run_install() {
  step="write $plist"
  local script path dir
  script=$(cd "$(dirname "$0")" && pwd)/${0##*/}
  path=/usr/bin:/bin:/usr/sbin:/sbin
  # launchd starts agents with the bare system PATH, which lacks Homebrew's age.
  command -v age >/dev/null || die "age is not on PATH"
  dir=$(dirname "$(command -v age)")
  case ":$path:" in *":$dir:"*) ;; *) path=$dir:$path ;; esac
  mkdir -p "$(dirname "$plist")" "$backups"
  cat >"$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$script</string></array>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>3</integer><key>Minute</key><integer>30</integer></dict>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$path</string>
    <key>BRIDGE_STATE_DIR</key><string>$state</string>${GUILD_BACKUP_COPY_DIR:+
    <key>GUILD_BACKUP_COPY_DIR</key><string>$GUILD_BACKUP_COPY_DIR</string>}
  </dict>
  <key>StandardOutPath</key><string>$backups/backup.log</string>
  <key>StandardErrorPath</key><string>$backups/backup.log</string>
</dict>
</plist>
EOF
  chmod 644 "$plist"
  step="load $label"
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$plist"
  echo "install: $label runs $script daily at 03:30; log in $backups/backup.log"
}

run_uninstall() {
  step="unload $label"
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  rm -f "$plist"
  echo "uninstall: removed $label"
}

case "$cmd" in
  backup) run_backup ;;
  dry-run) run_dry_run ;;
  restore-test) run_restore_test ;;
  install) run_install ;;
  uninstall) run_uninstall ;;
  *)
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//' >&2
    exit 2
    ;;
esac
