#!/usr/bin/env bash
# d2m-push.sh — guarded diskToMirror for one oc-mirror workspace.
#
# Ships in oc-mirror/tools/ next to the archives. Run on the disconnected side,
# one ISC at a time:
#
#   tools/d2m-push.sh /mirror/oc-mirror/redhat quay.lab.example.com/mirror \
#       --authfile /mirror/auth.json [--quay-storage /srv/quay/storage]
#
# Before uploading anything it proves, in seconds:
#   - the workspace is complete (STATUS, SHA256SUMS, working-dir/)
#   - Quay accepts a nested push with these credentials (probe image)
#   - there is disk for the d2m cache (and Quay storage, if given)
# Then d2m with retries for transient failures only, and finally verifies
# every image in IMAGES.txt exists in the registry.
#
# Exit: 0 everything landed · 1 failed / images missing · 2 usage / gate.
set -uo pipefail

TOOLS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

usage() {
  sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  cat <<'EOF'
Options:
  --authfile F       registry credentials (default ~/.config/containers/auth.json)
  --cache-dir D      d2m cache (default <ws>/../../.d2m-cache/<set>; the default
                     one is deleted after a clean push, a custom one is kept)
  --keep-cache       keep the default cache after a clean push
  --quay-storage P   also check free space on Quay's storage path
  --oc-mirror BIN    use this oc-mirror instead of the shipped one
  --insecure         registry has no trusted TLS (adds tls-verify=false)
  --attempts N       d2m attempts for transient failures (default 3)
  --skip-probe       skip the probe push
  --force            continue past STATUS / IMAGES.txt gates
EOF
  exit 2
}

AUTH=${HOME}/.config/containers/auth.json
CACHE= QUAY_STORAGE= OCM= INSECURE=0 ATTEMPTS=3 SKIP_PROBE=0 FORCE=0 KEEP_CACHE=0
POS=()
while (( $# )); do
  case $1 in
    --authfile) AUTH=$2; shift 2 ;;
    --cache-dir) CACHE=$2; shift 2 ;;
    --quay-storage) QUAY_STORAGE=$2; shift 2 ;;
    --oc-mirror) OCM=$2; shift 2 ;;
    --insecure) INSECURE=1; shift ;;
    --attempts) ATTEMPTS=$2; shift 2 ;;
    --skip-probe) SKIP_PROBE=1; shift ;;
    --force) FORCE=1; shift ;;
    --keep-cache) KEEP_CACHE=1; shift ;;
    -h|--help) usage ;;
    -*) echo "unknown option $1" >&2; usage ;;
    *) POS+=("$1"); shift ;;
  esac
done
(( ${#POS[@]} == 2 )) || usage
WS=$(cd "${POS[0]}" 2>/dev/null && pwd) || { echo "no such workspace: ${POS[0]}" >&2; exit 2; }
DEST=${POS[1]%/}
ISC=$(basename "$WS")
# Cache, logs and the extracted binary live one level ABOVE the synced
# oc-mirror/ tree, so a later `rsync --delete --delete-excluded` into it
# cannot wipe them (e.g. /mirror/oc-mirror/redhat → /mirror/.d2m-cache/redhat).
ROOT=$(dirname "$(dirname "$WS")")
# The default cache only serves resuming an interrupted push. It is deleted
# after a clean push: otherwise it is ~1.05x the archives, reused and grown by
# every monthly snapshot.
[[ -z $CACHE ]] && OWN_CACHE=1 || OWN_CACHE=0
CACHE=${CACHE:-$ROOT/.d2m-cache/$ISC}
LOGDIR=$ROOT/d2m-logs
mkdir -p "$LOGDIR" "$CACHE"
LOG="$LOGDIR/d2m-$ISC-$(date +%Y%m%d-%H%M%S).log"
exec > >(tee -a "$LOG") 2>&1
unset REGISTRY_AUTH_FILE   # collides with oc-mirror's embedded registry config

say()  { echo "d2m[$ISC]: $*"; }
die()  { say "STOP — $1"; exit "${2:-1}"; }
gate() { if (( FORCE )); then say "WARN (forced past) — $*"; else die "$* (use --force to override)" 2; fi; }

say "workspace $WS → docker://$DEST   log $LOG"

# ---- 1. Workspace gates -------------------------------------------------------
STATUS=$(cat "$WS/STATUS" 2>/dev/null || echo MISSING)
case $STATUS in
  OK) say "STATUS OK (rehearsed on the connected side)" ;;
  OK-UNREHEARSED) say "WARN — STATUS OK-UNREHEARSED: archive was not rehearsed; verify step still runs" ;;
  *) gate "STATUS is $STATUS — this workspace did not finish cleanly" ;;
esac

# The archives carry working-dir/ content (catalogs, release, signatures) and
# d2m unpacks it from them, so the ISC YAML + mirror_*.tar are what d2m
# needs. A scrubbed or partial working-dir/ is therefore not fatal.
[[ -d $WS/working-dir ]] || say "note: no working-dir/ — d2m rebuilds it from the archives"
[[ -f $WS/SHA256SUMS ]] || gate "no SHA256SUMS — cannot prove the transfer"
if [[ -f $WS/SHA256SUMS ]]; then
  say "verifying SHA256SUMS…"
  ( cd "$WS" && sha256sum --quiet -c SHA256SUMS ) || die "checksum mismatch — re-transfer the files above (rsync resumes)"
  say "checksums OK"
fi

CFG=
for f in "$WS"/*.yaml "$WS"/*.yml; do
  [[ -f $f ]] && grep -q 'kind: *ImageSetConfiguration' "$f" && { CFG=$f; break; }
done
[[ -n $CFG ]] || die "no ImageSetConfiguration YAML in $WS — d2m needs the same ISC as m2d" 2

IMAGES="$WS/IMAGES.txt"
[[ -s $IMAGES ]] || gate "no IMAGES.txt — the post-push verify cannot run"

# ---- 2. Tools -------------------------------------------------------------------
if [[ -z $OCM ]]; then
  ver=$(cat "$WS/OC-MIRROR-VERSION" 2>/dev/null)
  tgz=
  [[ -n $ver && -f $TOOLS/$ver/oc-mirror.rhel9.tar.gz ]] && tgz=$TOOLS/$ver/oc-mirror.rhel9.tar.gz
  [[ -z $tgz ]] && tgz=$(ls "$TOOLS"/*/oc-mirror.rhel9.tar.gz 2>/dev/null | sort -V | tail -1)
  if [[ -n $tgz ]]; then
    bindir="$ROOT/.d2m-bin/$(basename "$(dirname "$tgz")")"
    if [[ ! -x $bindir/oc-mirror ]]; then
      mkdir -p "$bindir" && tar -xzf "$tgz" -C "$bindir" oc-mirror && chmod 0755 "$bindir/oc-mirror"
    fi
    OCM=$bindir/oc-mirror
    say "oc-mirror: shipped binary from $tgz (same as the connected side)"
  else
    OCM=$(command -v oc-mirror) || die "no oc-mirror: none shipped in $TOOLS and none on PATH" 2
    say "WARN — using oc-mirror from PATH ($OCM); m2d/d2m version mismatch is a known failure source"
  fi
fi
command -v skopeo >/dev/null || die "skopeo not installed" 2
HAVE_PY=1; command -v python3 >/dev/null || { HAVE_PY=0; say "WARN — no python3: error classification and verify are skipped"; }

TLS_SKOPEO=() TLS_OCM=() TLS_VERIFY=true
if (( INSECURE )); then
  TLS_SKOPEO=(--dest-tls-verify=false); TLS_VERIFY=false
  help=$("$OCM" --v2 --help 2>&1)
  if grep -q -- '--dest-tls-verify' <<<"$help"; then TLS_OCM=(--dest-tls-verify=false)
  elif grep -q -- '--dest-skip-tls' <<<"$help"; then TLS_OCM=(--dest-skip-tls)
  fi
fi

# Same signature handling as the m2d run, or d2m looks for cosign tags the
# archive never got ("manifest unknown").
SIG=()
if [[ $(cat "$WS/SIGNATURES" 2>/dev/null) == removed ]]; then
  SIG=(--remove-signatures=true "--registries.d=$TOOLS/registries.d-nosig")
  say "signatures were removed at m2d — d2m uses the same no-sigstore profile"
fi

# ---- 3. Probe Quay before uploading anything -------------------------------------
if (( ! SKIP_PROBE )); then
  probe_ref="$DEST/oc-mirror-probe/nested/pause:probe"
  if [[ -f $TOOLS/probe.tar ]]; then
    say "probe: pushing a ~300 KB image to $probe_ref"
    if out=$(skopeo copy --authfile "$AUTH" "${TLS_SKOPEO[@]}" --retry-times 2 \
               "oci-archive:$TOOLS/probe.tar" "docker://$probe_ref" 2>&1); then
      say "probe OK — auth, org and nested repository names accepted"
      skopeo delete --authfile "$AUTH" "${TLS_SKOPEO[@]/dest-/}" "docker://$probe_ref" >/dev/null 2>&1 \
        || say "note: probe tag not deleted (no delete permission?) — repo oc-mirror-probe/nested/pause can be removed by hand"
    else
      echo "$out" | tail -5
      hint="see error above"
      case $out in
        *405*|*"METHOD NOT ALLOWED"*) hint="405: target path has no organisation — push to <host>/<org>, create the org first" ;;
        *unauthorized*|*denied*|*UNAUTHORIZED*|*DENIED*) hint="unauthorized: check the authfile entry for ${DEST%%/*}; a robot needs its team role set to Admin (Creator fails on repos that already exist)" ;;
        *"name invalid"*|*NAME_INVALID*|*"invalid repository"*) hint="nested name rejected: set FEATURE_EXTENDED_REPOSITORY_NAMES: true in Quay config.yaml" ;;
        *certificate*|*x509*) hint="TLS: trust the registry CA on this host, or pass --insecure" ;;
      esac
      die "probe push failed — $hint"
    fi
  else
    say "WARN — $TOOLS/probe.tar missing; probe skipped"
  fi
fi

# ---- 4. Disk ---------------------------------------------------------------------
tar_bytes=$(du -cb "$WS"/mirror_*.tar 2>/dev/null | tail -1 | cut -f1)
[[ -n $tar_bytes && $tar_bytes -gt 0 ]] || die "no mirror_*.tar archives in $WS" 2
check_free() {
  local path=$1 need=$2 what=$3 free
  free=$(df -B1 --output=avail "$path" | tail -1 | tr -d ' ')
  if (( free < need )); then
    die "$what: need $((need / 1024**3)) GiB free at $path, have $((free / 1024**3)) GiB"
  fi
  say "$what: $((free / 1024**3)) GiB free, need ~$((need / 1024**3)) GiB"
}
# d2m unpacks the archives into the cache before pushing.
check_free "$CACHE" $(( tar_bytes * 105 / 100 )) "d2m cache"
[[ -n $QUAY_STORAGE ]] && check_free "$QUAY_STORAGE" "$tar_bytes" "Quay storage"

# ---- 5. d2m with classified retries ---------------------------------------------
attempt=1
while :; do
  alog="$LOGDIR/d2m-$ISC-attempt$attempt.log"
  say "d2m attempt $attempt/$ATTEMPTS — cache $CACHE (a re-run skips blobs already in the registry)"
  "$OCM" -c "$CFG" --v2 --authfile "$AUTH" --from "file://$WS" --cache-dir "$CACHE" \
    "${TLS_OCM[@]}" "${SIG[@]}" "docker://$DEST" 2>&1 | tee "$alog"
  rc=${PIPESTATUS[0]}
  if (( rc == 0 )) && ! grep -q '\[ERROR\]' "$alog"; then
    say "d2m finished cleanly"
    break
  fi
  efile="$LOGDIR/mirroring_errors_d2m_$ISC.txt"
  cat "$WS"/working-dir/logs/mirroring_errors_*.txt > "$efile" 2>/dev/null || : > "$efile"
  if (( HAVE_PY )) && ! python3 "$TOOLS/mirror-check.py" errors "$efile" "$alog" \
       --treat-transient unauthorized --out "$LOGDIR/d2m-$ISC-failed-images.txt"; then
    die "deterministic failures — a retry will not fix these. List: $LOGDIR/d2m-$ISC-failed-images.txt"
  fi
  (( attempt >= ATTEMPTS )) && die "d2m failed after $attempt attempts — $alog"
  attempt=$((attempt + 1))
  say "transient failures — retrying in 30s"
  sleep 30
done

# ---- 6. Verify every image landed --------------------------------------------------
if [[ -s $IMAGES ]] && (( HAVE_PY )); then
  say "verifying $(grep -vc '^#' "$IMAGES") images under $DEST…"
  if python3 "$TOOLS/mirror-check.py" verify "$IMAGES" --registry "$DEST" \
       --authfile "$AUTH" --tls-verify="$TLS_VERIFY" --out "$LOGDIR/d2m-$ISC-missing.txt"; then
    say "DONE — every image present in $DEST"
  else
    die "images missing in $DEST — list: $LOGDIR/d2m-$ISC-missing.txt (re-run this script; pushed blobs are skipped)"
  fi
else
  say "DONE — d2m clean (verify skipped: no IMAGES.txt or python3)"
fi
drop_cache() {
  if (( OWN_CACHE && ! KEEP_CACHE )) && [[ $CACHE == "$ROOT/.d2m-cache/$ISC" ]]; then
    rm -rf -- "$CACHE" && say "d2m cache removed ($CACHE) — push is complete; --keep-cache keeps it"
  fi
}
drop_cache
say "cluster resources (IDMS/ITMS/CatalogSource): $WS/working-dir/cluster-resources/"
