# Picks the dated backups to delete in one folder, from lines "<name> off-mac|only-here", newest first. The newest
# `keep` stay. Past them, one with an off-Mac copy is deleted; one with none stays until `cap` are kept, and past that
# it is deleted too, as lost.
#   awk -v keep=3 -v cap=7 -f scripts/pick-old-backups.awk   prints "delete <name>" or "lost <name>"
NR <= keep { kept++; next }
$2 == "off-mac" { print "delete " $1; next }
kept < cap { kept++; next }
{ print "lost " $1 }
