#!/bin/bash
# hbk_round.sh: turn a cloud (Dropbox) .hbk into a native Hyper Backup Vault backup,
# one round at a time. Run on the NAS that stores the backup, from your home folder,
# with hbk_convert.py next to it.
#
#   bash hbk_round.sh prep     once: move the download aside and hash-check it
#   bash hbk_round.sh build    build with every saved round, swap it in, restart Vault
#   ... run the integrity check from the source NAS ...
#   bash hbk_round.sh save     read the check's verdict; on failure keep its results as the next round
#
# Repeat build / check / save until save says PASSED.
# NAME is required; the others have defaults:
#   NAME=MyNAS SHARE="/volume1/Hyper Backup" bash hbk_round.sh build
set -euo pipefail

NAME="${NAME:-}"   # the backup folder name without .hbk, e.g. MyNAS for MyNAS.hbk
SHARE="${SHARE:-/volume1/Hyper Backup}"
REF="${REF:-$SHARE/${NAME}_Test.hbk}"
TOOL="${TOOL:-$HOME/hbk_convert.py}"
LOG="${LOG:-/var/packages/HyperBackupVault/var/log/hyperbackupvault.log}"
SRC="$SHARE/_cloud_original/$NAME.hbk"
LIVE="$SHARE/$NAME.hbk"
BUILD="$SHARE/_build/$NAME.hbk"
DET="$HOME/detect_${NAME}_"

rounds() { local i=1; while [ -d "${DET}$i" ]; do echo "${DET}$i"; i=$((i + 1)); done; }
next_round() { local i=1; while [ -d "${DET}$i" ]; do i=$((i + 1)); done; echo "$i"; }
die() { echo "ERROR: $*" >&2; exit 1; }

all_logs() {
    # the Vault log and its rotated copies, oldest lines sorted first
    local f
    for f in "$LOG" "$LOG".* "$(dirname "$LOG")"/*.log*; do
        [ -e "$f" ] || continue
        case "$f" in
            *.gz) sudo zcat "$f" ;;
            *.xz) sudo xzcat "$f" ;;
            *) sudo cat "$f" ;;
        esac
    done 2>/dev/null | sort -u
}

check_lines() {
    # every log line of the latest integrity check of this target
    local begin pid ts
    begin=$(all_logs | grep -F "Integrity check begin" | grep -F "[$NAME.hbk]" | tail -n 1 || true)
    [ -n "$begin" ] || return 0
    pid=$(echo "$begin" | sed -E 's/.*img_backupd\[([0-9]+)\].*/\1/')
    ts=${begin%% *}
    all_logs | grep -F "img_backupd[$pid]" | awk -v t="$ts" '$1 >= t' | tail -n 40 || true
}

cmd_prep() {
    [ -f "$TOOL" ] || die "hbk_convert.py not found at $TOOL"
    if [ -d "$SRC" ]; then
        echo "Download already moved to $SRC"
    else
        [ -d "$LIVE" ] || die "not found: $LIVE"
        mkdir -p "$SHARE/_cloud_original"
        mv "$LIVE" "$SRC"
        echo "Moved the download to $SRC"
    fi
    [ -d "$REF" ] || die "native reference not found: $REF (a small backup made by Vault on this NAS)"
    python3 "$TOOL" selftest --ref "$REF"
    python3 "$TOOL" verify --src "$SRC"
}

cmd_build() {
    [ -d "$SRC" ] || die "run prep first ($SRC is missing)"
    [ -d "$REF" ] || die "native reference not found: $REF"
    if [ -e "$BUILD" ]; then die "$BUILD already exists (an unfinished build?); move it into $SHARE/_old first"; fi
    mkdir -p "$SHARE/_build" "$SHARE/_old"
    local args=() d n blog
    while IFS= read -r d; do args+=(--fix-counts "$d"); done < <(rounds)
    n=$(next_round)
    blog="$HOME/build_${NAME}_r$n.log"
    echo "Build round $n with $(( ${#args[@]} / 2 )) saved check result(s); log: $blog"
    python3 "$TOOL" build --src "$SRC" --ref "$REF" --dst "$BUILD" \
        --empty-cand --file-cands --rebuild-cites --drop-broken ${args[@]+"${args[@]}"} 2>&1 | tee "$blog"
    grep -q 'BUILD RESULT: PASS' "$blog" || die "build did not pass; nothing was swapped in"

    sudo synopkg stop HyperBackupVault >/dev/null
    if [ -d "$LIVE" ]; then
        mv "$LIVE" "$SHARE/_old/${NAME}_$(date +%Y%m%d_%H%M%S).hbk"
    fi
    mv "$BUILD" "$LIVE"
    sudo synopkg start HyperBackupVault >/dev/null
    echo
    echo "Swapped in: $LIVE (Vault restarted)."
    echo "Now run the integrity check from the source NAS, then: bash $0 save"
}

cmd_save() {
    [ -d "$LIVE" ] || die "not found: $LIVE"
    local lines n
    lines=$(check_lines)
    if [ -z "$lines" ]; then
        echo "No log lines for an integrity check of $NAME.hbk in $(dirname "$LOG"); using its Guard/detect folder."
    else
        echo "$lines" | grep -viE 'protobuf' | tail -n 15
    fi
    echo
    if [ -n "$lines" ] && grep -q 'Integrity check finish' <<< "$(tail -n 3 <<< "$lines")" && \
       ! grep -qiE 'failed|invalid|detect-bad|fallback to validate' <<< "$lines"; then
        echo "PASSED. Next: restore tests from the oldest, a middle and the newest version, then the first backup."
        return 0
    fi
    [ -d "$LIVE/Guard/detect" ] || die "check failed but left no Guard/detect folder; send the lines above"
    n=$(next_round)
    cp -R "$LIVE/Guard/detect" "${DET}$n"
    echo "FAILED. Results saved as ${DET}$n:"
    python3 - "${DET}$n" <<'EOF'
import os, sqlite3, sys
rows = 0
for dp, _, fns in os.walk(sys.argv[1]):
    for f in sorted(fns):
        if f.endswith('.db'):
            c = sqlite3.connect(os.path.join(dp, f))
            try:
                n = c.execute('select count(*) from ref_count').fetchone()[0]
            except sqlite3.DatabaseError:
                n = 0
            c.close()
            print('  %-24s %d rows' % (os.path.relpath(os.path.join(dp, f), sys.argv[1]), n))
            if f in ('ci_ref.db', 'vf_ref.db'):
                rows += n
el = os.path.join(sys.argv[1], 'error.log')
errors = []
if os.path.exists(el):
    n = sum(1 for _ in open(el, errors='replace'))
    print('  error.log: %d lines' % n)
    errors = [x for x in open(el, errors='replace').read().splitlines()
              if x.strip() and not x.startswith('Error Detect ')]
    for line in open(el, errors='replace').read().splitlines()[:8]:
        print('    ' + line[:160])
print('  reference-count corrections for the next build: %d' % rows)
if rows == 0 and errors and all(x.startswith('Pointing to bad bucket index or bucket') for x in errors):
    print('  Only chunk-index entries that point at a missing bucket: do not build again.')
    print('  Next: hbk_repair.py --skip-drop --free-missing, see "Repairing a converted backup that fails rotation" in hbk_convert.md')
elif rows == 0:
    print('  Nothing for another build to apply: send these lines and the log lines above.')
else:
    print('  Next: bash hbk_round.sh build')
EOF
}

case "${1:-}" in
    prep|build|save)
        [ -n "$NAME" ] || die "set NAME to the backup folder name without .hbk, for example: NAME=MyNAS bash $0 $1"
        "cmd_$1" ;;
    *) sed -n '2,13p' "$0"; exit 1 ;;
esac
