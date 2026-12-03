#!/usr/bin/env bash
# push-all.sh — d2m every transferred workspace, then merge IDMS/ITMS.
#
# Ships in oc-mirror/tools/. Run on the disconnected side after the transfer:
#
#   tools/push-all.sh quay.internal.example.com/openshift/mirror-2026-12 \
#       --previous quay.internal.example.com/openshift/mirror-2026-11 --authfile /mirror/auth.json
#
# One registry path per monthly snapshot (nested under one org); all sets go to it. For each workspace next to tools/
# (any directory holding an ImageSetConfiguration; bootstrap is skipped — it
# is the registry), in the connected side's run order, it runs d2m-push.sh,
# which gates, pushes and verifies one set. A failed set does not stop the
# others. Sets already pushed to the same destination with the same
# SHA256SUMS are skipped, so a re-run only does what is left.
#
# Finally merges every pushed set's IDMS/ITMS into one of each
# (merge-cluster-resources.py) under <root>/cluster-resources/<snapshot>/,
# with the previous snapshot as fallback mirror when --previous is given.
#
# Exit: 0 every set pushed and merged · 1 a set failed · 2 usage.
set -uo pipefail

TOOLS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
BASE=$(dirname "$TOOLS")          # .../oc-mirror
ROOT=$(dirname "$BASE")           # cache/logs/merged output live here, outside the synced tree
LOGDIR=$ROOT/d2m-logs
OUT=

# Connected side's isc_run_order: fragile/small first, largest last.
ORDER=(additional-tools additional-apps platform certified redhat combined)

usage() {
  sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  cat <<'EOF'
Options:
  --only a,b,c       push only these sets (still in run order)
  --redo             push sets again even if already marked done
  --merge-only       skip pushing; merge what has been pushed
  --previous P       previous snapshot (registry path or its merged output dir):
                     its mirrors become the fallback in the merged IDMS/ITMS
  --out DIR          merged output dir (default <root>/cluster-resources/<snapshot>)
  Passed to d2m-push.sh: --authfile F  --insecure  --quay-storage P
                         --attempts N  --oc-mirror BIN  --force  --keep-cache
EOF
  exit 2
}

PASS=() ONLY= REDO=0 MERGE_ONLY=0 DEST= PREV=
while (( $# )); do
  case $1 in
    --authfile|--quay-storage|--attempts|--oc-mirror) PASS+=("$1" "$2"); shift 2 ;;
    --insecure|--force|--keep-cache) PASS+=("$1"); shift ;;
    --only) ONLY=$2; shift 2 ;;
    --redo) REDO=1; shift ;;
    --merge-only) MERGE_ONLY=1; shift ;;
    --out) OUT=$2; shift 2 ;;
    --previous) PREV=${2%/}; shift 2 ;;
    -h|--help) usage ;;
    -*) echo "unknown option $1" >&2; usage ;;
    *) [[ -z $DEST ]] || usage; DEST=${1%/}; shift ;;
  esac
done
[[ -n $DEST ]] || usage
mkdir -p "$LOGDIR"
say() { echo "push-all: $*"; }

# Snapshot name = last path component: quay/openshift/mirror-2026-12 → mirror-2026-12.
snap_name() { echo "${1##*/}"; }
OUT=${OUT:-$ROOT/cluster-resources/$(snap_name "$DEST")}
PREV_DIR=
if [[ -n $PREV ]]; then
  if [[ -d $PREV ]]; then PREV_DIR=$PREV
  else PREV_DIR=$ROOT/cluster-resources/$(snap_name "$PREV"); fi
  [[ -d $PREV_DIR ]] || { say "--previous: no merged output at $PREV_DIR"; exit 2; }
  [[ $(realpath -m "$PREV_DIR") != $(realpath -m "$OUT") ]] \
    || { say "--previous is this snapshot ($PREV_DIR)"; exit 2; }
fi

is_isc_ws() {
  local f
  for f in "$1"/*.yaml "$1"/*.yml; do
    [[ -f $f ]] && grep -q 'kind: *ImageSetConfiguration' "$f" && return 0
  done
  return 1
}

# ---- Sets, in run order ---------------------------------------------------------
found=()
for d in "$BASE"/*/; do
  s=$(basename "$d")
  [[ $s == bootstrap || $s == tools || $s == logs ]] && continue
  is_isc_ws "$d" && found+=("$s")
done
SETS=()
for s in "${ORDER[@]}"; do [[ " ${found[*]} " == *" $s "* ]] && SETS+=("$s"); done
for s in "${found[@]}"; do [[ " ${ORDER[*]} " == *" $s "* ]] || SETS+=("$s"); done
if [[ -n $ONLY ]]; then
  want=" ${ONLY//,/ } " sel=()
  for s in "${SETS[@]}"; do [[ $want == *" $s "* ]] && sel+=("$s"); done
  for s in ${ONLY//,/ }; do [[ " ${SETS[*]} " == *" $s "* ]] || { say "no workspace for '$s' under $BASE"; exit 2; }; done
  SETS=("${sel[@]}")
fi
(( ${#SETS[@]} )) || { say "no workspaces with an ImageSetConfiguration under $BASE"; exit 2; }
say "destination docker://$DEST"
say "sets: ${SETS[*]}"

# Done marker: destination + SHA256SUMS digest. A re-transferred (changed)
# archive or another destination means the set is pushed again.
stamp() { printf '%s %s\n' "$DEST" "$(sha256sum < "$BASE/$1/SHA256SUMS" 2>/dev/null | cut -d' ' -f1)"; }
marker() { echo "$LOGDIR/$1.pushed"; }

# ---- Push -----------------------------------------------------------------------
declare -A RESULT=()
if (( ! MERGE_ONLY )); then
  probed=0
  for s in "${SETS[@]}"; do
    if (( ! REDO )) && [[ -f $(marker "$s") && $(cat "$(marker "$s")") == "$(stamp "$s")" ]]; then
      RESULT[$s]="skipped (already pushed)"; say "=== $s: already pushed to $DEST — skipping (--redo to push again)"
      continue
    fi
    say "=== $s $(date -Is)"
    probe=(); (( probed )) && probe=(--skip-probe)
    "$TOOLS/d2m-push.sh" "$BASE/$s" "$DEST" "${PASS[@]}" "${probe[@]}"
    prc=$?
    if (( prc == 0 )); then
      stamp "$s" > "$(marker "$s")"; RESULT[$s]=OK; probed=1
    else
      rm -f "$(marker "$s")"
      RESULT[$s]="FAILED (rc=$prc, log: $LOGDIR/d2m-$s-*.log)"
    fi
  done
fi

# ---- Merge ------------------------------------------------------------------------
# Every set marked pushed to this destination (this run or an earlier one).
merge=()
for s in "${SETS[@]}"; do
  [[ -f $(marker "$s") && $(cat "$(marker "$s")") == "$(stamp "$s")" ]] && merge+=("$BASE/$s")
done
merge_rc=0
if (( ${#merge[@]} )); then
  say "=== merging cluster resources of ${#merge[@]} set(s) → $OUT"
  prev=(); [[ -n $PREV_DIR ]] && prev=(--previous "$PREV_DIR")
  python3 "$TOOLS/merge-cluster-resources.py" --out "$OUT" --dest "$DEST" "${prev[@]}" \
    "${merge[@]}" || merge_rc=$?
else
  say "nothing pushed to $DEST yet — no merge"
fi

# ---- Summary ----------------------------------------------------------------------
echo
say "summary ($DEST)"
rc=0
for s in "${SETS[@]}"; do
  r=${RESULT[$s]:-"not run (--merge-only)"}
  printf '  %-20s %s\n' "$s" "$r"
  [[ $r == FAILED* ]] && rc=1
done
(( merge_rc )) && { say "merge FAILED (rc=$merge_rc)"; rc=1; }
missing=$(( ${#SETS[@]} - ${#merge[@]} ))
if (( missing )); then
  say "WARN — $missing set(s) not pushed: merged IDMS/ITMS do not cover them yet. Re-run to retry."
  rc=1
fi
(( ${#merge[@]} && ! merge_rc )) && say "apply: oc apply -f $OUT/"
exit $rc
