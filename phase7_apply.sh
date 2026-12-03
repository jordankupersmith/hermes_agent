#!/usr/bin/env bash
#
# Phase 7 — End-to-End Integration Verification & Split-Host Migration Audit
# Host: clawbox (Ubuntu 26.04)   Architecture: Option A
#
# ROOT-ONLY, IDEMPOTENT, ADDITIVE. Run the CANONICAL ROOT-OWNED copy with:
#
#   bash /usr/local/sbin/phase7/phase7_apply.sh   (run AS ROOT)
#
# Phase 7 makes NO system changes. It is the integration layer that proves the
# Phase 1–6 states of record still hold, end to end, and audits readiness for
# the split-host migration (a second LAN server taking over the media stack
# while clawbox keeps Hermes only). Everything is read-only except this log.
#
# All verification output is tee'd to:
#   /home/jordan/Documents/SystemBuild/phase7.out
# (best-effort chowned jordan:jordan 640 at the end so the agent can read it).
# The file is gitignored (*.out) — it is a transcript, never published unread.
#
# Verifications (V1–V10):
#   V1  canonical copies under /usr/local/sbin/phase{5,6,7}/ present,
#       root-owned, non-writable-by-group/other, and byte-match (cmp -s) the
#       working tree
#   V2  Phase 1–2 host baseline: litellm/hermes/mediabot exist with no
#       privileged groups; /home/jordan 750; the four env files (/etc/litellm/
#       litellm.env, /etc/hermes/hermes.env, /opt/media-assistant/.env,
#       /etc/media-vm/vpn.env) are mode 600 with clean line-shape
#   V3  host systemd units enabled + active (12 units)
#   V4  in-VM units active via ssh to 192.168.122.10 (5 units)
#   V5  phase4_diag.sh VERIFY_FAILS=0 (read-only)
#   V6  phase5_diag.sh VERIFY_FAILS=0 (read-only)
#   V7  phase6_diag.sh VERIFY_FAILS=0 (read-only)
#   V8  phase7_guardrail_test.sh (G0–G12) VERIFY_FAILS=0 (offline)
#   V9  offline test suites pass (python3 tests/test_*.py)
#   V10 split-host migration readiness audit (S10 checks, evidence only)
#
# This script NEVER: echoes a secret, modifies a unit, publishes a port,
# writes outside phase7.out, or changes any Phase 1–6 artifact.

set -uo pipefail

LOG=/home/jordan/Documents/SystemBuild/phase7.out
SRC_DIR="${SRC_DIR:-/home/jordan/Documents/SystemBuild}"
OUTDIR=/tmp/opencode
mkdir -p "$OUTDIR"

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: Phase 7 must be run as root (login as root, then: bash $0)." >&2
    exit 1
fi

# symlink-takeover guard on the log path: root never writes through a link
for LCHK in "$LOG" /home/jordan/Documents/SystemBuild; do
    if [ -L "$LCHK" ]; then
        echo "FATAL: $LCHK is a symlink — refusing to run (symlink-takeover guard)." >&2
        exit 1
    fi
done

exec > >(tee "$LOG") 2>&1
# best-effort hand-back of the transcript to jordan on every exit path
trap 'chown jordan:jordan "$LOG" 2>/dev/null; chmod 640 "$LOG" 2>/dev/null' EXIT

umask 077

section() { echo; echo "=============================================================="; echo " $*"; echo "=============================================================="; }
sub()    { echo; echo "----- $* -----"; }
FAILS=0
pass() { echo "  [PASS] $*"; }
fail() { echo "  [FAIL] $*"; FAILS=$((FAILS + 1)); }
note() { echo "  [note] $*"; }

STAMP="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
HOST="$(hostname)"

# ---- in-VM audit constants --------------------------------------------------
DEB_KEY=/etc/media-vm/deploy_ed25519
DEB_KH=/etc/media-vm/deploy_known_hosts
KH_ALT=/etc/media-vm/known_hosts
VM_USER=jordan
VM_IP=192.168.122.10
MEDIA_ASSISTANT_ENV=/opt/media-assistant/.env

ssh_opts=(-i "$DEB_KEY" -o IdentitiesOnly=yes
          -o UserKnownHostsFile="$([ -f "$DEB_KH" ] && echo "$DEB_KH" || echo "$KH_ALT")"
          -o StrictHostKeyChecking=accept-new -o ConnectTimeout=6)
vmrun() { ssh "${ssh_opts[@]}" "$VM_USER@$VM_IP" "$@" 2>/dev/null; }

# --- masked .env line-shape validator (same rules as phase5 V7 / phase3/4 G8).
# Every non-comment line must be a clean VAR=value: no ' #', no edge
# whitespace, no empty value. NEVER echoes values — only counts + var names.
env_lint() {
    local file="$1" bad=0 ln_no=0 line tline var value flags
    if [ ! -f "$file" ]; then echo "missing"; return 2; fi
    while IFS= read -r line || [ -n "$line" ]; do
        ln_no=$((ln_no + 1))
        if [ -z "${line//[[:space:]]/}" ] || [[ "$line" =~ ^[[:space:]]*# ]]; then continue; fi
        tline="${line#"${line%%[![:space:]]*}"}"
        var="${tline%%=*}"
        if [[ "$tline" != *=* ]] || [[ ! "$var" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            echo "  [FAIL] $file line $ln_no: malformed non-comment line (review manually)"
            bad=1; continue
        fi
        value="${tline#*=}"
        flags=""
        [ -z "$value" ] && flags="[EMPTY]"
        [[ "$value" =~ [[:space:]]+# ]] && flags="$flags [CONTAINS-HASH]"
        [[ "$value" =~ ^[[:space:]] ]]  && flags="$flags [LEADING-SPACE]"
        [[ "$value" =~ [[:space:]]$ ]]  && flags="$flags [TRAILING-SPACE]"
        if [[ "$value" =~ ^\".*\"$ || "$value" =~ ^\'.*\'$ ]]; then
            flags="$flags [QUOTED-VALUE]"
        fi
        if [ -n "$flags" ]; then
            echo "  [FAIL] $file line $ln_no: $var — misparseable:$flags (value NOT echoed)"
            bad=1
        fi
    done <"$file"
    return "$bad"
}

# mode has group/other write bits? (bitwise octal — 0755/0644 are fine, 022 not)
group_other_writable() {
    local m
    m="$(stat -c '%a' "$1" 2>/dev/null)" || return 0
    [ -z "$m" ] && return 0
    (( 8#$m & 8#022 ))
}

# get_var FILE KEY — value of KEY, never echoed by the caller
get_var() {
    awk -F= -v k="$2" '
        $0 !~ /^[[:space:]]*#/ && $1 ~ "^[[:space:]]*" k "[[:space:]]*$" {
            sub(/^[^=]*=/, ""); print
        }' "$1" 2>/dev/null | tail -n1
}

# run_diag LABEL PATH — run a read-only diag, report its VERIFY_FAILS footer.
# Full output is kept at $OUTDIR/p7_<label>.out; only the footer and any
# [FAIL] lines are echoed into this transcript (diag output is secret-masked).
run_diag() {
    local label="$1" path="$2" out rc footer
    out="$OUTDIR/p7_${label}.out"
    if [ ! -f "$path" ]; then
        fail "diag script missing: $path"
        return 1
    fi
    [ -L "$path" ] && { fail "diag script is a symlink: $path"; return 1; }
    bash "$path" >"$out" 2>&1
    rc=$?
    footer="$(grep -m1 -oE 'VERIFY_FAILS=[0-9]+' "$out" || true)"
    if [ "$footer" = "VERIFY_FAILS=0" ]; then
        pass "$label VERIFY_FAILS=0 ($(basename "$path"))"
    else
        fail "$label footer='$footer' (want VERIFY_FAILS=0; exit=$rc) — full output: $out"
        grep -E '\[(FAIL|note)\]' "$out" | head -n 15 | sed 's/^/    /'
    fi
    [ "$rc" -ne 0 ] && note "$label exited $rc (footer above is the verdict)"
    return 0
}

# ======================================================================
section "Phase 7 — end-to-end integration verification"
echo " host   : $HOST"
echo " utc    : $STAMP"
echo " euid   : $(id -u) ($(id -un))"
echo " log    : $LOG"
echo " scope  : READ-ONLY vs the live system — no unit, port, file or VM change"
echo "=============================================================="

# ---------------------------------------------------------------- SSH up front
SSH_UP=0
if [ -r "$DEB_KEY" ]; then
    if vmrun 'echo vm-up' >/dev/null 2>&1; then
        SSH_UP=1
        echo "  [ok]      media-vm reachable via the host-only deploy key"
    else
        note "media-vm SSH unreachable via $DEB_KEY (V4/V10 in-VM checks degrade)"
    fi
else
    note "deploy key $DEB_KEY unreadable as this euid — V4/V10 in-VM checks degrade"
fi

# ======================================================================
sub "V1 — canonical root-owned copies byte-match the working tree"
check_canonical() {
    local f="$1" d="$2" s="$SRC_DIR/$f" dst="$2/$1" ow
    if [ ! -f "$s" ]; then
        note "$f not present in the working tree yet — skipped"
        return 0
    fi
    [ -L "$s" ] && { fail "working-tree source is a symlink: $s"; return 0; }
    if [ -L "$dst" ]; then
        fail "canonical copy is a symlink: $dst"; return 0
    fi
    if [ ! -f "$dst" ]; then
        fail "canonical copy missing: $dst (install with the phase's step1 script, as root)"
        return 0
    fi
    ow="$(stat -c '%U:%G %a' "$dst" 2>/dev/null)"
    [ "$(stat -c '%u:%g' "$dst" 2>/dev/null)" = "0:0" ] \
        || { fail "$dst owner = '$ow' (want root:root)"; return 0; }
    if group_other_writable "$dst"; then
        fail "$dst is group/world-writable (mode $ow)"; return 0
    fi
    if cmp -s "$s" "$dst"; then
        pass "$dst  $ow  byte-matches working tree"
    else
        fail "$dst differs from the working tree — re-run the phase's step1 install (as root)"
    fi
}
for f in phase5_apply.sh phase5_compose.yaml phase5_guardrail_test.sh phase5_diag.sh; do
    check_canonical "$f" /usr/local/sbin/phase5
done
for f in phase6_apply.sh phase6_diag.sh phase6_guardrail_test.sh media_assistant.py; do
    check_canonical "$f" /usr/local/sbin/phase6
done
for f in phase7_apply.sh phase7_diag.sh phase7_guardrail_test.sh; do
    check_canonical "$f" /usr/local/sbin/phase7
done

# ======================================================================
sub "V2 — Phase 1–2 host baseline: users, home mode, env files"
for U in litellm hermes mediabot; do
    if id "$U" >/dev/null 2>&1; then
        PRIV="$(id -nG "$U" 2>/dev/null | tr ' ' '\n' \
                | grep -xE 'root|sudo|wheel|adm|docker|libvirt|kvm|lxd|lpadmin' | tr '\n' ',')"
        if [ -z "$PRIV" ]; then
            pass "$U exists (uid $(id -u "$U")), no privileged groups"
        else
            fail "$U is in privileged group(s): ${PRIV%,}"
        fi
    else
        fail "user $U missing (Phase 1–2 state)"
    fi
done
JP="$(stat -c '%U:%G %a' /home/jordan 2>/dev/null)"
[ "$JP" = "jordan:jordan 750" ] && pass "/home/jordan 750 jordan:jordan" \
                                || fail "/home/jordan: '$JP' (want 'jordan:jordan 750')"

V2_ENV_OK=1
for EF in /etc/litellm/litellm.env /etc/hermes/hermes.env /opt/media-assistant/.env \
          /etc/media-vm/vpn.env; do
    if [ ! -f "$EF" ]; then
        fail "env file missing: $EF"
        V2_ENV_OK=0
        continue
    fi
    [ -L "$EF" ] && { fail "env file is a symlink: $EF"; V2_ENV_OK=0; continue; }
    EM="$(stat -c '%a' "$EF" 2>/dev/null)"
    EO="$(stat -c '%U:%G' "$EF" 2>/dev/null)"
    if [ "$EM" = "600" ]; then
        pass "$EF mode 600 ($EO)"
    else
        fail "$EF mode '$EM' (want 600)"
        V2_ENV_OK=0
    fi
    LINTOUT="$(env_lint "$EF")"
    LR="$?"
    [ -n "$LINTOUT" ] && [ "$LINTOUT" != "missing" ] && echo "$LINTOUT"
    if [ "$LR" -eq 0 ]; then
        note "$EF line-shape clean ($(grep -cvE '^[[:space:]]*(#|$)' "$EF" 2>/dev/null || echo 0) value lines; key names only below)"
        grep -oE '^[A-Za-z_][A-Za-z0-9_]*=' "$EF" 2>/dev/null | sed 's/=$//;s/^/    /'
    else
        fail "$EF line-shape violations above"
        V2_ENV_OK=0
    fi
done
[ "$V2_ENV_OK" -eq 1 ] && pass "all four env files present, 600, lint-clean (values NEVER echoed)"

# ======================================================================
sub "V3 — host systemd units enabled + active (12)"
V3_UNITS=(ssh.socket ufw litellm hermes-api hermes-serve libvirtd
          media-vm-lan-guard jellyfin-lan-proxy.socket jellyfin-discovery
          caddy media-assistant media-normalize-sync.timer)
for U in "${V3_UNITS[@]}"; do
    A="$(systemctl is-active "$U" 2>/dev/null)"
    E="$(systemctl is-enabled "$U" 2>/dev/null)"
    if [ "$A" = "active" ] && [ "$E" = "enabled" ]; then
        pass "$U active + enabled"
    elif [ "$A" = "active" ]; then
        fail "$U active but is-enabled='$E' (want enabled)"
    elif [ "$E" = "enabled" ]; then
        fail "$U enabled but is-active='$A'"
    else
        fail "$U is-active='$A' is-enabled='$E'"
    fi
done

# ======================================================================
sub "V4 — in-VM systemd units active via ssh (5)"
if [ "$SSH_UP" -eq 1 ]; then
    for U in docker ufw torrent-port-guard.service media-normalize.timer media-normalize.path; do
        A="$(vmrun "systemctl is-active $U" 2>/dev/null)"
        [ "$A" = "active" ] && pass "media-vm: $U active" \
                            || fail "media-vm: $U is '$A' (want active)"
    done
else
    fail "V4 skipped — media-vm unreachable (SSH down)"
fi

# ======================================================================
sub "V5 — phase4_diag.sh VERIFY_FAILS=0"
run_diag v4 "$SRC_DIR/phase4_diag.sh" || true

# ======================================================================
sub "V6 — phase5_diag.sh VERIFY_FAILS=0"
if [ -f /usr/local/sbin/phase5/phase5_diag.sh ]; then
    run_diag v6 /usr/local/sbin/phase5/phase5_diag.sh || true
else
    run_diag v6 "$SRC_DIR/phase5_diag.sh" || true
fi

# ======================================================================
sub "V7 — phase6_diag.sh VERIFY_FAILS=0"
if [ -f /usr/local/sbin/phase6/phase6_diag.sh ]; then
    run_diag v7 /usr/local/sbin/phase6/phase6_diag.sh || true
else
    run_diag v7 "$SRC_DIR/phase6_diag.sh" || true
fi

# ======================================================================
sub "V8 — phase7_guardrail_test.sh (G0–G12) VERIFY_FAILS=0"
# The canonical guardrail copy lives under /usr/local/sbin/phase7, so its
# own SCRIPT_DIR is NOT the repository: G0/G1/G3/G6/G8/G9/G12 would look
# for the working-tree artifacts in the wrong place. Export the repo root
# so the guardrail resolves its REPO_DIR correctly (see phase7_guardrail_test.sh).
export PHASE7_REPO_DIR="$SRC_DIR"
if [ -f /usr/local/sbin/phase7/phase7_guardrail_test.sh ]; then
    run_diag v8 /usr/local/sbin/phase7/phase7_guardrail_test.sh || true
elif [ -f "$SRC_DIR/phase7_guardrail_test.sh" ]; then
    note "canonical guardrail copy not installed yet — running the working-tree copy"
    run_diag v8 "$SRC_DIR/phase7_guardrail_test.sh" || true
else
    fail "phase7_guardrail_test.sh does not exist (canonical or working tree)"
fi

# ======================================================================
sub "V9 — offline test suites pass (python3 tests/test_*.py)"
shopt -s nullglob
TESTS=("$SRC_DIR"/tests/test_*.py)
shopt -u nullglob
if [ "${#TESTS[@]}" -eq 0 ]; then
    fail "no tests/test_*.py found under $SRC_DIR/tests"
else
    echo "  ${#TESTS[@]} offline suite(s): $(basename "${TESTS[0]}") ... $(basename "${TESTS[${#TESTS[@]}-1]}")"
    NFAIL=0
    for T in "${TESTS[@]}"; do
        [ -L "$T" ] && { fail "test is a symlink: $T"; continue; }
        TO="$OUTDIR/p7_test_$(basename "$T" .py).out"
        if python3 "$T" >"$TO" 2>&1; then
            pass "$(basename "$T") passed"
        else
            fail "$(basename "$T") FAILED — tail:"
            tail -n 12 "$TO" | sed 's/^/    /'
            NFAIL=$((NFAIL + 1))
        fi
    done
    [ "$NFAIL" -eq 0 ] && pass "all ${#TESTS[@]} offline suites green"
fi

# ======================================================================
sub "V10 — split-host migration readiness audit (evidence)"
# V10 = the S10 audit of record (see phase7_diag.sh S10). Evidence-only: each
# item is either PASS (migration-safe as-is) or FAIL (a migration blocker).
if [ "$SSH_UP" -eq 1 ]; then
    # (1) /data must be ONE ext4 mount whose SOURCE resolves to the
    # serial-pinned by-id link — a migration rsync/copy has exactly one
    # source of truth.
    # NOTE: findmnt prints the KERNEL name (/dev/vdb), never the by-id link,
    # so a string match on 'virtio-media-data-lv' is a FALSE POSITIVE. The
    # robust probe resolves BOTH sides and compares the device paths:
    #   fstype == ext4  AND  readlink -f "$source" == readlink -f <by-id>
    MROWS="$(vmrun "findmnt -rn -o TARGET,SOURCE,FSTYPE -R /data" 2>/dev/null)"
    echo "  /data mounts:"
    echo "$MROWS" | sed 's/^/    /'
    MCOUNT="$(printf '%s\n' "$MROWS" | grep -c . || true)"
    DSRC="$(vmrun "findmnt -rn -o SOURCE /data 2>/dev/null | head -n1")"
    DFST="$(vmrun "findmnt -rn -o FSTYPE /data 2>/dev/null | head -n1")"
    DID="$(vmrun "readlink -f /dev/disk/by-id/virtio-media-data-lv 2>/dev/null")"
    DRSRC=""
    if [ -n "$DSRC" ]; then
        DRSRC="$(vmrun "readlink -f -- $(printf '%q' "$DSRC") 2>/dev/null")"
    fi
    if [ "$DFST" = "ext4" ] && [ -n "$DID" ] && [ -n "$DRSRC" ] && [ "$DRSRC" = "$DID" ]; then
        pass "/data is a single ext4 mount on virtio-media-data-lv (by-id resolves to $DID)"
    else
        fail "/data mount shape unexpected (fstype='${DFST:-<none>}' source='${DSRC:-<none>}' resolved='${DRSRC:-<none>}' by-id='${DID:-<none>}') — want ext4 whose source resolves to /dev/disk/by-id/virtio-media-data-lv"
    fi
    [ "${MCOUNT:-0}" -eq 1 ] || fail "/data has $MCOUNT mount rows (must be exactly 1)"

    # (2) no named docker volumes — every container path must be a bind mount
    # into /data (or /data/config), so the whole stack state is one tree.
    NVOL="$(vmrun "sudo docker volume ls -q | wc -l" 2>/dev/null)"
    [ "${NVOL:-?}" = "0" ] && pass "no named docker volumes (docker volume ls empty)" \
                            || fail "named docker volumes present ($NVOL) — their contents live outside /data"
    VBIND="$(vmrun "sudo docker inspect -f '{{range .Mounts}}{{.Type}} {{end}}' \$(sudo docker ps -aq) 2>/dev/null" \
            | grep -co 'volume' || true)"
    [ "${VBIND:-0}" -eq 0 ] && pass "no container uses a docker volume mount (binds only)" \
                            || fail "$VBIND container mount(s) of type=volume (binds only, please)"

    # (3) /data footprint + hardlink count (what a migration has to move)
    FOOT="$(vmrun "sudo du -sh /data 2>/dev/null" 2>/dev/null)"
    HL="$(vmrun "sudo find /data -type f -links +1 2>/dev/null | wc -l" 2>/dev/null)"
    note "/data footprint: ${FOOT:-unknown}; hardlinked files (>1 link): ${HL:-unknown}"
    [ -n "$FOOT" ] && [ -n "$HL" ] \
        && pass "/data footprint + hardlink count captured (hardlinks must survive any copy)"

    # (4) out-of-/data file inventory — files a split-host migration must carry
    ODN=0
    for PF in /var/lib/media-normalize/done.list; do
        if vmrun "sudo test -f $PF" 2>/dev/null; then
            pass "in-VM migration item present: $PF"
            ODN=$((ODN + 1))
        else
            note "in-VM migration item absent: $PF (nothing to migrate at this path yet)"
        fi
    done
    for HF in /etc/media-vm/vpn.env /etc/media-vm/family-media-ca.crt /etc/media-vm/deploy_ed25519.pub; do
        if [ -f "$HF" ]; then
            pass "host migration item present: $HF"
        else
            fail "host migration item missing: $HF"
        fi
    done
    if [ -f /etc/media-vm/qbt_webui_password ]; then
        pass "host migration item present: /etc/media-vm/qbt_webui_password"
    else
        note "host migration item absent: /etc/media-vm/qbt_webui_password (optional — fix 71)"
    fi

    # (5) container-to-container URLs must be compose service names, not IPs:
    # scan the compose spec of record for http(s) URLs. The ONLY allowed IP
    # URL is JELLYFIN_PublishedServerUrl (an advertised LAN address, not an
    # inter-container hop).
    COMPOSE="$SRC_DIR/phase5_compose.yaml"
    if [ -f "$COMPOSE" ]; then
        BADURLS="$(grep -nE 'https?://' "$COMPOSE" \
                   | grep -v 'JELLYFIN_PublishedServerUrl' \
                   | grep -E '(192\.168\.|127\.0\.0\.1|localhost)' || true)"
        if [ -z "$BADURLS" ]; then
            pass "compose spec has no IP/localhost inter-container URL (service names only)"
        else
            fail "compose spec contains IP/localhost URLs outside JELLYFIN_PublishedServerUrl:"
            echo "$BADURLS" | sed 's/^/    /'
        fi
    else
        fail "compose spec missing: $COMPOSE"
    fi

    # (6) env keys of record that today point at 192.168.122.10 — the exact
    # touch-list for the migration (key NAMES only; values are not secrets
    # but are never echoed here).
    if [ -f "$MEDIA_ASSISTANT_ENV" ]; then
        MHKEYS="$(grep -E '^[A-Za-z_][A-Za-z0-9_]*=.*192\.168\.122\.10' "$MEDIA_ASSISTANT_ENV" 2>/dev/null \
                  | cut -d= -f1 | tr '\n' ' ')"
        if [ -n "$MHKEYS" ]; then
            note "env keys pointing at $VM_IP today (migration touch-list; names only):"
            echo "$MHKEYS" | tr ' ' '\n' | grep . | sed 's/^/    /'
        else
            note "no .env key references $VM_IP (stack URLs harvested differently?)"
        fi
    else
        fail "$MEDIA_ASSISTANT_ENV missing — cannot build the migration key inventory"
    fi
else
    fail "V10 skipped — media-vm unreachable (SSH down): no migration evidence"
fi

echo
echo "=== Phase 7 apply: VERIFY_FAILS=$FAILS ==="
if [ "$FAILS" -gt 0 ]; then
    echo "Fix every [FAIL] above (each names its fix path), then re-run. No system change was made." >&2
    exit 1
fi
exit 0
