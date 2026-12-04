#!/usr/bin/env bash
#
# Phase 7 live audit — READ-ONLY, run AFTER phase7_apply.sh succeeded.
# Host: clawbox
#
#   sudo bash /usr/local/sbin/phase7/phase7_diag.sh
#   (or: sudo bash /home/jordan/Documents/SystemBuild/phase7_diag.sh)
#
# SAFETY:
#   * Prints NO secret values. Keys/passwords/tokens are read from the 600
#     env files ONLY to authenticate probes and to BUILD THE LEAK CHECK's
#     in-memory pattern set (S11); values are never echoed, never logged and
#     never written to a world-readable path (the S11 pattern file is a
#     root-only 600 file that is shredded on exit).
#   * Modifies NOTHING on the host or in the VM: virsh/ss/systemctl/iptables
#     queries, ufw status, curl probes (LAN + VM-side), read-only ssh commands
#     into media-vm (cat/grep/findmnt/df/docker inspect), sqlite reads of a
#     COPY of the assistant DB, and read-only git queries.
#
# CHECKS (S1–S11):
#   S1  host & VM service matrix: 12 host units (enabled+active), 7 in-VM
#       units (active), 9 docker containers (Up, not unhealthy/restarting;
#       gluetun+qbittorrent start-gated on vpn.env credentials)
#   S2  listener & LAN surface audit: only :22/:8096/:8443 TCP and
#       :7359/:8443(QUIC) UDP on 192.168.1.133; :4000/:8642/:9119 strictly on
#       127.0.0.1; no wildcard TCP listeners anywhere
#   S3  firewall & pivot-guard audit: ufw active + LAN-subnet-only rows,
#       media-vm-lan-guard DROPs at the TOP of FORWARD, live VM->192.168.1.1
#       probes blocked, DOCKER-USER guards (inbound source + torrent ports)
#   S4  VPN kill-switch & peer health: gluetun tun0, qBittorrent LISTENs on
#       37686 (0x9336) inside gluetun's netns, UseCategoryPathsInManualMode
#       =true, no ignored duplicate qBittorrent.conf (fix 72)
#   S5  AI stack chain: Hermes /health 200, garbage bearer 401/403,
#       Hermes /v1/models 200 (gateway), LiteLLM /v1/models == exactly the
#       3-model allowlist, forbidden model rejected by LiteLLM
#   S6  media stack inter-service wiring + Rule 0 version pairing: Jellyfin
#       12.4.x + ServerName "Family Media", UDP 7359 responder, Caddy :8443
#       -> Jellyseerr 200/302/307, Radarr download client valid (service-name
#       host), Custom Formats = the 6 managed formats, Bazarr 1.5.6 +
#       parse_embedded_audio_track=true + the 3-row language profile
#   S7  storage, hardlink & normalizer health: /data single ext4 mount on
#       virtio-media-data-lv, free >15%, normalize log has 0 unresolved
#       failures, newest library file = 1 audio (non-TrueHD) + Spanish-only
#       subs, synced normalize log present on the host
#   S8  Phase 6 Telegram assistant integration: media-assistant active, DB
#       schema valid, .env 19 auto-harvested keys clean (2 operator-supplied
#       Telegram keys + 2 optional best-effort keys are noted, not failed),
#       all target URLs reachable BY MEDIABOT (runuser, not root)
#   S9  current-run journal cleanliness (litellm, hermes-api, hermes-serve,
#       media-assistant, jellyfin-lan-proxy.socket, jellyfin-discovery,
#       caddy) — only errors from each unit's CURRENT run count (fix 88)
#   S10 Split-Host Migration Readiness Audit (evidence + blockers)
#   S11 Live-Secret Public-Git Leak Check: every live secret value is grepped
#       against the ENTIRE working tree (tracked + untracked non-ignored)
#       AND git history; ANY occurrence is a FAIL (values never echoed)
# =============================================================================

set -uo pipefail

OUTDIR=/tmp/opencode
mkdir -p "$OUTDIR"

DEB_KEY=/etc/media-vm/deploy_ed25519
DEB_KH=/etc/media-vm/deploy_known_hosts
KH_ALT=/etc/media-vm/known_hosts
HERMES_ENV=/etc/hermes/hermes.env
LITELLM_ENV=/etc/litellm/litellm.env
MEDIA_ASSISTANT_ENV=/opt/media-assistant/.env
VPN_ENV_HOST=/etc/media-vm/vpn.env
QBT_PW=/etc/media-vm/qbt_webui_password
SRC_DIR="${SRC_DIR:-/home/jordan/Documents/SystemBuild}"
VM_USER=jordan
VM_IP=192.168.122.10
LAN_IP=192.168.1.133
DISC_UNIT=/etc/systemd/system/jellyfin-discovery.service

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: run as root: sudo bash $0" >&2
    exit 1
fi

FAILS=0
pass() { echo "  [PASS] $*"; }
fail() { echo "  [FAIL] $*"; FAILS=$((FAILS + 1)); }
note() { echo "  [note] $*"; }

echo "=== Phase 7 live audit (read-only) ==="
echo

ssh_opts=(-i "$DEB_KEY" -o IdentitiesOnly=yes
          -o UserKnownHostsFile="$([ -f "$DEB_KH" ] && echo "$DEB_KH" || echo "$KH_ALT")"
          -o StrictHostKeyChecking=accept-new -o ConnectTimeout=6)
vmrun() { ssh "${ssh_opts[@]}" "$VM_USER@$VM_IP" "$@" 2>/dev/null; }

SSH_UP=0
if [ -r "$DEB_KEY" ]; then
    if vmrun 'echo vm-up' >/dev/null 2>&1; then
        SSH_UP=1
        pass "media-vm reachable via the host-only deploy key"
    else
        fail "media-vm SSH unreachable via $DEB_KEY (still booting first time?)"
    fi
else
    fail "deploy key $DEB_KEY missing/unreadable (run as root)"
fi

# masked .env line-shape validator (same rules as phase5/phase7 apply V2/V7 —
# values NEVER echoed; only line numbers + key names)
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

# get_var FILE KEY — read one env value (used only in curl headers / probes)
get_var() {
    awk -F= -v k="$2" '
        $0 !~ /^[[:space:]]*#/ && $1 ~ "^[[:space:]]*" k "[[:space:]]*$" {
            sub(/^[^=]*=/, ""); print
        }' "$1" 2>/dev/null | tail -n1
}

# credentials gate for gluetun/qbittorrent (same test as phase5 diag S4)
VPN_HAS_CREDS=0
if [ -f "$VPN_ENV_HOST" ] && grep -qE '^VPN_SERVICE_PROVIDER=[^[:space:]#]+' "$VPN_ENV_HOST"; then
    VPN_HAS_CREDS=1
fi

# =============================================================================
# S1 — host & VM service matrix
# =============================================================================
echo "--- S1: service matrix (host units + in-VM units + containers) ---"
HOST_UNITS=(ssh.socket ufw litellm hermes-api hermes-serve libvirtd
            media-vm-lan-guard jellyfin-lan-proxy.socket jellyfin-discovery
            caddy media-assistant media-normalize-sync.timer)
for U in "${HOST_UNITS[@]}"; do
    A="$(systemctl is-active "$U" 2>/dev/null)"
    E="$(systemctl is-enabled "$U" 2>/dev/null)"
    if [ "$A" = "active" ] && [ "$E" = "enabled" ]; then
        pass "host: $U active + enabled"
    elif [ "$A" = "active" ]; then
        fail "host: $U active but is-enabled='$E' (want enabled)"
    elif [ "$E" = "enabled" ]; then
        fail "host: $U enabled but is-active='$A'"
    else
        fail "host: $U is-active='$A' is-enabled='$E'"
    fi
done

if [ "$SSH_UP" -eq 1 ]; then
    VM_UNITS=(docker ufw torrent-port-guard.service media-normalize.timer media-normalize.path media-research.timer media-rename.timer)
    for U in "${VM_UNITS[@]}"; do
        A="$(vmrun "systemctl is-active $U" 2>/dev/null)"
        [ "$A" = "active" ] && pass "media-vm: $U active" \
                            || fail "media-vm: $U is '$A' (want active)"
    done
    PS_OUT="$(vmrun "sudo docker ps -a --format '{{.Names}}\t{{.Status}}' | sort" 2>/dev/null)"
    echo "$PS_OUT" | sed 's/^/  |containers| /'
    for C in prowlarr radarr lidarr sonarr bazarr jellyfin jellyseerr; do
        C_LINE="$(echo "$PS_OUT" | grep -E "^${C}[[:space:]]" || true)"
        if [ -n "$C_LINE" ] && printf '%s\n' "$C_LINE" | grep -qE 'Up' \
           && ! printf '%s\n' "$C_LINE" | grep -qF '(unhealthy)' \
           && ! printf '%s\n' "$C_LINE" | grep -qF 'Restarting'; then
            pass "container $C Up"
        else
            fail "container $C not Up/unhealthy: ${C_LINE:-absent}"
        fi
    done
    if [ "$VPN_HAS_CREDS" -eq 1 ]; then
        GH="$(vmrun "sudo docker inspect -f '{{.State.Health.Status}}' gluetun 2>/dev/null" 2>/dev/null)"
        for _i in $(seq 1 10); do
            [ "$GH" = "healthy" ] && break
            sleep 2
            GH="$(vmrun "sudo docker inspect -f '{{.State.Health.Status}}' gluetun 2>/dev/null" 2>/dev/null)"
        done
        case "$GH" in
            healthy) pass "container gluetun Up (healthy) — vpn profile active" ;;
            *)       fail "container gluetun health='${GH:-unknown}' (want healthy)" ;;
        esac
        QB_LINE="$(echo "$PS_OUT" | grep -E "^qbittorrent[[:space:]]" || true)"
        if [ -n "$QB_LINE" ] && printf '%s\n' "$QB_LINE" | grep -qE 'Up' \
           && ! printf '%s\n' "$QB_LINE" | grep -qF '(unhealthy)' \
           && ! printf '%s\n' "$QB_LINE" | grep -qF 'Restarting'; then
            pass "container qbittorrent Up (vpn profile active)"
        else
            fail "container qbittorrent NOT Up/unhealthy though real VPN credentials exist: ${QB_LINE:-absent}"
        fi
    else
        if echo "$PS_OUT" | grep -qE '^gluetun([[:space:]]|$)'; then
            fail "gluetun exists but vpn.env has no real provider values (must stay DOWN)"
        else
            pass "gluetun correctly absent (start-gated on credentials)"
        fi
        if echo "$PS_OUT" | grep -qE '^qbittorrent([[:space:]]|$)'; then
            fail "qbittorrent exists but vpn.env has no real provider values (must stay DOWN)"
        else
            pass "qbittorrent correctly absent (start-gated on credentials)"
        fi
    fi
else
    fail "S1 in-VM half skipped (media-vm unreachable)"
fi

# =============================================================================
# S2 — listener & LAN surface audit
# =============================================================================
echo
echo "--- S2: listener & LAN surface audit ---"
T_ALL="$(ss -tlnH 2>/dev/null | awk '{print $4}' | sort -u)"
U_ALL="$(ss -ulnH 2>/dev/null | awk '{print $4}' | sort -u)"
echo "  all TCP listeners:"
echo "$T_ALL" | sed 's/^/    /'
echo "  all UDP listeners:"
echo "$U_ALL" | sed 's/^/    /'
echo "  (127.0.0.53/.54:53 = resolved, :631 = cups, :5900 = qemu VNC, 192.168.122.1:53"
echo "   = libvirt dnsmasq — pre-existing system listeners, inventoried NOT policed)"

# (1) SSH shape of record (phase 0/1)
L22="$(printf '%s\n' "$T_ALL" | grep -E ':22$' | sort -u | tr '\n' ' ')"
[ "$L22" = "127.0.0.1:22 192.168.1.133:22 " ] \
    && pass "SSH listeners exactly 127.0.0.1:22 + $LAN_IP:22" \
    || fail "SSH listener set changed: '$L22'"

# (2) LAN TCP surface must be EXACTLY 22 / 8096 / 8443
LTCP="$(printf '%s\n' "$T_ALL" | grep -E "^${LAN_IP//./\\.}:" | sort -u | tr '\n' ' ')"
[ "$LTCP" = "${LAN_IP}:22 ${LAN_IP}:8096 ${LAN_IP}:8443 " ] \
    && pass "LAN TCP surface exact: :22, :8096, :8443 (nothing else on $LAN_IP)" \
    || fail "unexpected LAN TCP listeners: '$LTCP' (want :22 :8096 :8443 only)"

# (3) LAN UDP surface: discovery 7359 (pinned) + Caddy HTTP/3 on 8443
LUDP="$(printf '%s\n' "$U_ALL" | grep -E "^${LAN_IP//./\\.}:" | sort -u | tr '\n' ' ')"
if grep -qF 'bind=0.0.0.0' "$DISC_UNIT" 2>/dev/null; then
    WANT_LUDP="${LAN_IP}:8443 "
    WANT_7359="0.0.0.0:7359"
    DISC_MODE_HINT="broadcast"
else
    WANT_LUDP="${LAN_IP}:7359 ${LAN_IP}:8443 "
    WANT_7359="${LAN_IP}:7359"
    DISC_MODE_HINT="pinned"
fi
[ "$LUDP" = "$WANT_LUDP" ] \
    && pass "LAN UDP surface exact (mode=$DISC_MODE_HINT): $LUDP" \
    || fail "unexpected LAN UDP listeners: '$LUDP' (want '$WANT_LUDP')"
H7359="$(printf '%s\n' "$U_ALL" | grep -E ':7359$' | sort -u | tr '\n' ' ')"
[ "$H7359" = "$WANT_7359 " ] \
    && pass "discovery relay bound to exactly $WANT_7359" \
    || fail "unexpected 7359/udp listener set: '$H7359' (want '$WANT_7359')"

# (4) AI stack loopback trio strictly 127.0.0.1 (phase 3/4 posture)
PBAD=0
for P in 4000 8642 9119; do
    L="$(printf '%s\n' "$T_ALL" | grep -E ":${P}$" | sort -u | tr '\n' ' ')"
    [ "$L" = "127.0.0.1:${P} " ] && pass "127.0.0.1:$P listener strict" \
                                 || { fail ":$P listener changed: '$L'"; PBAD=1; }
done
[ "$PBAD" -eq 0 ] && pass "phase 3/4 loopback trio untouched"

# (5) NO wildcard TCP listener anywhere on this host (everything is pinned)
WTCP="$(printf '%s\n' "$T_ALL" | grep -E '^(\*|0\.0\.0\.0|\[::\]|::|\[::\]:)' | sort -u)"
if [ -z "$WTCP" ]; then
    pass "no wildcard TCP listener anywhere (all binds pinned)"
else
    fail "wildcard TCP listener(s) present: $WTCP"
fi
# UDP wildcards: the discovery relay must NOT be one (pinned mode); the known
# pre-Phase-0 system ones (avahi mDNS 5353, libvirt DHCP on virbr0) are notes.
UWC="$(printf '%s\n' "$U_ALL" | grep -E '^(\*|0\.0\.0\.0|\[::\]|::)' | sort -u)"
UWC_OK="$(printf '%s\n' "$UWC" | grep -v ':7359' | tr '\n' ' ')"
if [ "$DISC_MODE_HINT" = "pinned" ] && printf '%s\n' "$UWC" | grep -q ':7359'; then
    fail "wildcard 7359/udp bind in pinned mode (DISCOVERY_MODE unit/unit file mismatch)"
elif [ "$DISC_MODE_HINT" = "broadcast" ] && printf '%s\n' "$UWC" | grep -q ':7359'; then
    note "0.0.0.0:7359/udp present by configuration (DISCOVERY_MODE=broadcast; ufw + IPAddressDeny restrict it)"
fi
if [ -n "$UWC_OK" ]; then
    note "pre-existing system UDP wildcard listeners (not phase-owned): $UWC_OK"
else
    pass "no phase-owned wildcard UDP listener"
fi

# =============================================================================
# S3 — firewall & pivot-guard audit
# =============================================================================
echo
echo "--- S3: firewall & pivot-guard audit ---"
if ufw status 2>/dev/null | head -n1 | grep -q active; then
    pass "ufw active"
else
    fail "ufw not active"
fi
UFW_DEF="$(ufw status verbose 2>/dev/null | grep -m1 '^Default:' || true)"
case "$UFW_DEF" in
    "Default: deny (incoming)"*) pass "ufw default incoming deny preserved" ;;
    *)                           fail "ufw default incoming policy changed" ;;
esac
UFWS="$(ufw status 2>/dev/null)"
UFW_ROW_8096='^8096/tcp( on [^[:space:]]+)?[[:space:]]+(ALLOW|LIMIT)( IN)?[[:space:]]+192\.168\.1\.0/24'
UFW_ROW_7359='^7359/udp( on [^[:space:]]+)?[[:space:]]+(ALLOW|LIMIT)( IN)?[[:space:]]+192\.168\.1\.0/24'
UFW_ROW_8443='^8443/tcp( on [^[:space:]]+)?[[:space:]]+(ALLOW|LIMIT)( IN)?[[:space:]]+192\.168\.1\.0/24'
UFW_ANY_ROW='^(8096/tcp|7359/udp|8443/tcp)( \(v6\))?( on [^[:space:]]+)?[[:space:]]+(ALLOW|LIMIT)( IN)?[[:space:]]+(Anywhere|0\.0\.0\.0/0|::/0)'
printf '%s\n' "$UFWS" | grep -qE "$UFW_ROW_8096" \
    && pass "ufw allows 8096/tcp from 192.168.1.0/24 only (exact row)" \
    || fail "ufw has no '8096/tcp ... ALLOW 192.168.1.0/24' row"
printf '%s\n' "$UFWS" | grep -qE "$UFW_ROW_7359" \
    && pass "ufw allows 7359/udp from 192.168.1.0/24 only (exact row)" \
    || fail "ufw has no '7359/udp ... ALLOW 192.168.1.0/24' row"
printf '%s\n' "$UFWS" | grep -qE "$UFW_ROW_8443" \
    && pass "ufw allows 8443/tcp from 192.168.1.0/24 only (exact row)" \
    || fail "ufw has no '8443/tcp ... ALLOW 192.168.1.0/24' row"
printf '%s\n' "$UFWS" | grep -qE "$UFW_ANY_ROW" \
    && fail "wildcard-source 8096/7359/8443 allow present (must be LAN-subnet only)" \
    || pass "no wildcard-source 8096/7359/8443 allow"

if systemctl is-active --quiet media-vm-lan-guard.service; then
    pass "media-vm-lan-guard.service active (FORWARD-top pivot DROPs pinned)"
else
    fail "media-vm-lan-guard.service NOT active (VM->LAN pivot guard down)"
fi
FTOP="$(iptables -S FORWARD 2>/dev/null | head -n4)"
echo "$FTOP" | sed 's/^/  |fwd-top| /'
if echo "$FTOP" | grep -q '192.168.122.0/24' && echo "$FTOP" | grep -q 'DROP'; then
    pass "VM->LAN pivot DROPs sit at the TOP of FORWARD (above libvirt hooks)"
else
    fail "pivot DROPs not at the top of FORWARD — libvirt hooks may precede them"
fi

if [ "$SSH_UP" -eq 1 ]; then
    # fix 36 — only a TIMEOUT proves the packet was dropped (ECONNREFUSED
    # means the SYN REACHED the router). TCP is authoritative; ping is the
    # spec'd secondary probe (RC=0 = reached = regression).
    PROBE_OUT="$(vmrun 'sudo timeout 4 bash -c "exec 3<>/dev/tcp/192.168.1.1/80" 2>/dev/null; echo RC=$?')"
    case "$PROBE_OUT" in
        *RC=124*) pass "VM->LAN pivot TCP probe TIMED OUT at 192.168.1.1:80 (dropped — guard effective)" ;;
        *RC=126*|*RC=127*) fail "VM->LAN pivot TCP probe could not run (rc=126/127) — INCONCLUSIVE" ;;
        *RC=0*|*RC=1*) fail "VM reached 192.168.1.1:80 (connected/refused) — pivot guard NOT effective" ;;
        *) fail "VM->LAN pivot probe INCONCLUSIVE (no rc from the VM — ssh failure?): '${PROBE_OUT:-<empty>}'" ;;
    esac
    PING_OUT="$(vmrun 'sudo ping -c1 -W3 192.168.1.1 >/dev/null 2>&1; echo RC=$?')"
    case "$PING_OUT" in
        *RC=0*)   fail "VM->LAN pivot ping probe REACHED 192.168.1.1 — pivot rule regression" ;;
        *RC=124*) pass "VM->LAN pivot ping probe to 192.168.1.1 timed out (dropped)" ;;
        *RC=1*)   pass "VM->LAN pivot ping probe got no reply from 192.168.1.1 (dropped)" ;;
        *)        note "ping probe inconclusive (ssh failure?) — primary TCP probe is authoritative" ;;
    esac
    # DOCKER-USER guards inside media-vm (published ports bypass ufw INPUT)
    DU="$(vmrun "sudo iptables -S DOCKER-USER 2>/dev/null" 2>/dev/null)"
    echo "$DU" | sed 's/^/  |docker-user| /'
    NDROP="$(echo "$DU" | grep -cE '\-\-dport 6881:6889.*DROP')"
    [ "${NDROP:-0}" -ge 2 ] && pass "DOCKER-USER carries >=2 torrent-port DROP rules (tcp+udp)" \
                            || fail "DOCKER-USER torrent-port DROP count = ${NDROP:-0} (want >=2)"
    NDROP376="$(echo "$DU" | grep -cE '\-\-dport 37686.*DROP')"
    [ "${NDROP376:-0}" -ge 2 ] && pass "DOCKER-USER carries >=2 DROP rules for 37686 (tcp+udp)" \
                               || fail "DOCKER-USER 37686 DROP count = ${NDROP376:-0} (want >=2)"
    NIN="$(printf '%s\n' "$DU" | grep -cE '! -s 192\.168\.122\.0/24.*--ctorigdstport [0-9]+.*--ctdir ORIGINAL.*-j DROP')"
    [ "${NIN:-0}" -ge 8 ] && pass "DOCKER-USER inbound source guard covers all 8 stack ports" \
                          || fail "DOCKER-USER inbound guard count = ${NIN:-0} (want >=8)"
else
    note "S3 live pivot probes + DOCKER-USER skipped (SSH down)"
fi

# =============================================================================
# S4 — VPN kill-switch & peer health (in-VM)
# =============================================================================
if [ "$SSH_UP" -eq 1 ]; then
    echo
    echo "--- S4: VPN kill-switch & peer health ---"
    if [ "$VPN_HAS_CREDS" -eq 1 ]; then
        if vmrun "sudo docker exec gluetun sh -c 'grep -q tun0 /proc/net/dev'" 2>/dev/null; then
            pass "gluetun tunnel interface tun0 present inside the container"
        else
            fail "no tun0 inside gluetun — WireGuard/OpenVPN tunnel is NOT up"
        fi
        # fix 56 — the conf value is only real if the process LISTENS on it
        # inside gluetun's netns. 37686 = 0x9336 (state 0A = LISTEN).
        QBP_HEX="$(printf '%04X' 37686)"
        QBL=0
        for _i in 1 2 3 4 5 6; do
            QBL="$(vmrun "sudo docker exec gluetun grep -c ':$QBP_HEX 00000000:0000 0A' /proc/net/tcp" 2>/dev/null)"
            [ "${QBL:-0}" -ge 1 ] 2>/dev/null && break
            sleep 5
        done
        if [ "${QBL:-0}" -ge 1 ] 2>/dev/null; then
            pass "qBittorrent LISTENs on 37686 (0x$QBP_HEX) inside gluetun's netns"
        else
            fail "no LISTEN socket on 37686 (0x$QBP_HEX) in gluetun's netns — conf/process mismatch"
        fi
    else
        note "S4 tunnel/peer probes skipped — vpn.env has no real credentials (tunnel correctly DOWN)"
    fi
    # fix 70 — manual-mode path switch: *arr adds must honor the category path
    QBCAT="$(vmrun "sudo grep -F 'Session\UseCategoryPathsInManualMode=true' /data/config/qbittorrent/qBittorrent/qBittorrent.conf 2>/dev/null" 2>/dev/null)"
    QBCAT_OFF="$(vmrun "sudo grep -F 'Session\UseCategoryPathsInManualMode=false' /data/config/qbittorrent/qBittorrent/qBittorrent.conf 2>/dev/null" 2>/dev/null)"
    if [ -n "$QBCAT" ]; then
        pass "qBittorrent.conf Session\\UseCategoryPathsInManualMode=true (fix 70)"
    elif [ -n "$QBCAT_OFF" ]; then
        fail "qBittorrent.conf sets UseCategoryPathsInManualMode=false — *arr adds ignore the category path (fix 70)"
    else
        fail "qBittorrent.conf has no UseCategoryPathsInManualMode key — *arr adds ignore the category path (fix 70)"
    fi
    # fix 72 — the conf WITHOUT the qBittorrent/ subdirectory is never read;
    # its existence means an earlier apply's stale artifact is still around.
    if vmrun 'test -f /data/config/qbittorrent/qBittorrent.conf' 2>/dev/null; then
        fail "ignored duplicate /data/config/qbittorrent/qBittorrent.conf exists (fix 72)"
    else
        pass "no ignored duplicate qBittorrent.conf outside the qBittorrent/ subdirectory (fix 72)"
    fi
else
    note "S4 skipped (SSH down)"
fi

# =============================================================================
# S5 — AI stack chain (loopback; secrets only in curl headers)
# =============================================================================
echo
echo "--- S5: AI stack chain (Hermes -> LiteLLM -> allowlist) ---"
ASKEY="$(get_var "$HERMES_ENV" API_SERVER_KEY)"
LMKEY="$(get_var "$LITELLM_ENV" LITELLM_MASTER_KEY)"

# --- Hermes gateway (:8642): reachable, auth-gated, model list served -----
if [ -z "$ASKEY" ]; then
    note "API_SERVER_KEY not present in $HERMES_ENV — Hermes probes skipped (fill secrets, re-run phase4 apply/diag)"
else
    # fix 90 — the old fallback appended a SECOND status line: curl -w
    # already prints "000" on a failed connection and then exits non-zero,
    # so the trailing `|| echo` fallback (which printed a literal 000)
    # produced the two-line string "000\n000" (the sibling of the S11
    # double-zero bug below).  "|| true" keeps exactly one line and is the
    # idiom the other curl probes here use.
    code=$(curl -s -m 10 -o "$OUTDIR/p7_health.json" -w '%{http_code}' http://127.0.0.1:8642/health 2>/dev/null || true)
    [ "$code" = "200" ] && pass "Hermes /health -> 200" || fail "Hermes /health -> $code"

    code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' \
        -H "Content-Type: application/json" -H "Authorization: Bearer diag-garbage-key" \
        -d '{"model":"glm-5.3-flash","messages":[{"role":"user","content":"hi"}]}' \
        http://127.0.0.1:8642/v1/chat/completions 2>/dev/null || true)
    case "$code" in
        401|403) pass "garbage bearer rejected with HTTP $code (gate engaged)" ;;
        *)       fail "garbage bearer -> HTTP $code (want 401/403 — chat completions must REQUIRE auth)" ;;
    esac

    # Hermes is a GATEWAY: its /v1/models legitimately advertises its own
    # gateway model ('hermes-agent'), NOT the LiteLLM 3-model allowlist.
    # So here we only require that the real key is served a model list.
    code=$(curl -s -m 10 -o "$OUTDIR/p7_models.json" -w '%{http_code}' \
        -H "Authorization: Bearer $ASKEY" http://127.0.0.1:8642/v1/models 2>/dev/null || true)
    if [ "$code" = "200" ]; then
        pass "Hermes /v1/models with the real key -> 200 (gateway model list served)"
    else
        fail "Hermes /v1/models with the real key -> HTTP $code (want 200)"
    fi
fi

# --- LiteLLM (:4000): the 3-model allowlist of record lives HERE ---------
# LiteLLM is the router that owns the CLOSED model_list (phase3_config.yaml);
# the 3-model allowlist and the forbidden-model rejection are LiteLLM's job.
if [ -z "$LMKEY" ]; then
    note "LITELLM_MASTER_KEY not present in $LITELLM_ENV — LiteLLM allowlist checks skipped (phase 3 must be live)"
else
    code=$(curl -s -m 10 -o "$OUTDIR/p7_litellm_models.json" -w '%{http_code}' \
        -H "Authorization: Bearer $LMKEY" http://127.0.0.1:4000/v1/models 2>/dev/null || true)
    if [ "$code" != "200" ]; then
        fail "LiteLLM /v1/models with the master key -> HTTP $code"
    else
        IDS="$(python3 - "$OUTDIR/p7_litellm_models.json" <<'PY' 2>/dev/null
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    items = d.get("data", d) if isinstance(d, dict) else d
    ids = sorted(str(m.get("id", "")).strip() for m in items)
    print(" ".join(i for i in ids if i))
except Exception:
    pass
PY
)"
        if [ "$IDS" = "beam-free glm-5.3-flash kimi-k2.7-code" ]; then
            pass "LiteLLM /v1/models == exactly the 3-model allowlist (beam-free, glm-5.3-flash, kimi-k2.7-code)"
        else
            fail "LiteLLM /v1/models allowlist wrong: '${IDS:-<unparseable>}' (want exactly beam-free glm-5.3-flash kimi-k2.7-code)"
        fi
    fi

    code=$(curl -s -m 30 -o "$OUTDIR/p7_forbidden.json" -w '%{http_code}' \
        -H "Content-Type: application/json" -H "Authorization: Bearer $LMKEY" \
        -d '{"model":"gpt-5","messages":[{"role":"user","content":"hi"}],"max_tokens":5}' \
        http://127.0.0.1:4000/v1/chat/completions 2>/dev/null || true)
    case "$code" in
        400|401|403|404|422) pass "forbidden model 'gpt-5' rejected by LiteLLM with HTTP $code (allowlist closed)" ;;
        200)                 fail "forbidden model 'gpt-5' ACCEPTED by LiteLLM (HTTP 200) — allowlist hole!" ;;
        *)                   fail "forbidden model probe inconclusive: HTTP $code" ;;
    esac
fi

# =============================================================================
# S6 — media stack inter-service wiring + Rule 0 version pairing
# =============================================================================
echo
echo "--- S6: media wiring + Rule 0 (Jellyfin 12.4 / Caddy / Radarr / Bazarr) ---"
code=$(curl -s -m 10 -o "$OUTDIR/p7_jfin_vm.json" -w '%{http_code}' "http://$VM_IP:8096/System/Info/Public" 2>/dev/null || true)
[ "$code" = "200" ] && pass "Jellyfin answers on the VM-side address" \
                    || fail "Jellyfin VM-side -> HTTP $code"
code=$(curl -s -m 10 -o "$OUTDIR/p7_jfin_lan.json" -w '%{http_code}' "http://$LAN_IP:8096/System/Info/Public" 2>/dev/null || true)
[ "$code" = "200" ] && pass "Jellyfin answers through the $LAN_IP:8096 relay" \
                    || fail "Jellyfin LAN relay -> HTTP $code"
JFVER="$(sed -n 's/.*"Version":"\([^"]*\)".*/\1/p' "$OUTDIR/p7_jfin_lan.json" 2>/dev/null | head -n1)"
[ -n "$JFVER" ] || JFVER="$(sed -n 's/.*"Version":"\([^"]*\)".*/\1/p' "$OUTDIR/p7_jfin_vm.json" 2>/dev/null | head -n1)"
case "$JFVER" in
    12.4*) pass "Jellyfin reports version $JFVER (Rule 0: matches the pinned 12.4 server image)" ;;
    *)     fail "Jellyfin version '${JFVER:-unknown}' (want 12.4.x — Rule 0 pairing with the 12.z client)" ;;
esac
JSNAME="$(grep -oE '"ServerName"\s*:\s*"[^"]+"' "$OUTDIR/p7_jfin_lan.json" 2>/dev/null | head -n1 | sed 's/.*:\s*"//;s/"$//')"
[ "$JSNAME" = "Family Media" ] \
    && pass 'Jellyfin ServerName = "Family Media"' \
    || fail "Jellyfin ServerName '${JSNAME:-<none>}' (want 'Family Media' — rename in Dashboard -> General)"

if command -v socat >/dev/null 2>&1; then
    DISCO_VM="$(printf 'who is JellyfinServer?' | timeout 4 socat - "UDP4:$VM_IP:7359" 2>/dev/null | head -c 200)"
    [ -n "$DISCO_VM" ] && pass "UDP 7359 responder answers on the VM side (discovery published)" \
                       || fail "no reply from $VM_IP:7359 — 7359/udp not published or discovery disabled"
    if [ "$DISC_MODE_HINT" = "pinned" ]; then
        DISCO_LANR="$(printf 'who is JellyfinServer?' | timeout 4 socat - "UDP4:$LAN_IP:7359" 2>/dev/null | head -c 200)"
        [ -n "$DISCO_LANR" ] && pass "LAN discovery path answers end-to-end (relay -> responder)" \
                             || note "LAN discovery relay gave no reply (clients can still enter $LAN_IP:8096 manually)"
    fi
else
    note "socat not installed — 7359 responder probe skipped"
fi

if systemctl is-active --quiet caddy; then
    pass "caddy.service active (family requests TLS terminator)"
else
    fail "caddy.service NOT active — https://$LAN_IP:8443 is down"
fi
CADDY_CODE="$(curl -ks -m 8 -o /dev/null -w '%{http_code}' "https://$LAN_IP:8443/" 2>/dev/null || true)"
case "$CADDY_CODE" in
    200|302|307) pass "https://$LAN_IP:8443 -> HTTP $CADDY_CODE (Caddy -> Jellyseerr)" ;;
    *)           fail "https://$LAN_IP:8443 -> HTTP ${CADDY_CODE:-<none>} (want 200/302/307)" ;;
esac

# Radarr API checks (key read from .env, used in headers only)
RKEY="$(get_var "$MEDIA_ASSISTANT_ENV" RADARR_API_KEY)"
RURL="$(get_var "$MEDIA_ASSISTANT_ENV" RADARR_URL)"
BKEY="$(get_var "$MEDIA_ASSISTANT_ENV" BAZARR_API_KEY)"
BURL="$(get_var "$MEDIA_ASSISTANT_ENV" BAZARR_URL)"
if [ -n "$RKEY" ] && [ -n "$RURL" ]; then
    code=$(curl -s -m 15 -o "$OUTDIR/p7_radarr_dc.json" -w '%{http_code}' -H "X-Api-Key: $RKEY" "$RURL/api/v3/downloadclient" 2>/dev/null || true)
    if [ "$code" != "200" ]; then
        fail "Radarr /api/v3/downloadclient -> HTTP $code (key or URL wrong?)"
    else
        DC="$(python3 - "$OUTDIR/p7_radarr_dc.json" <<'PY' 2>/dev/null
import json, sys
try:
    dcs = json.load(open(sys.argv[1]))
    for c in dcs:
        fields = {f.get("name"): f.get("value") for f in (c.get("fields") or [])}
        print("%s|%s|%s|%s" % (c.get("implementation", "?"), bool(c.get("enable")),
                               fields.get("host", "?"), fields.get("port", "?")))
except Exception:
    pass
PY
)"
        echo "$DC" | sed 's/^/  |radarr-dc| /'
        QBT_DC="$(printf '%s\n' "$DC" | grep -iE '^[^|]*qbittorrent[^|]*\|[Tt]rue\|' | head -n1)"
        if [ -z "$QBT_DC" ]; then
            fail "Radarr has no ENABLED qBittorrent download client"
        else
            DCHOST="$(printf '%s\n' "$QBT_DC" | cut -d'|' -f3)"
            # 'gluetun' is a compose SERVICE NAME too, and the correct host:
            # qBittorrent shares gluetun's netns (network_mode: service:gluetun),
            # so it is reachable at 'gluetun' as well as at 'qbittorrent'.
            # An IP address / localhost / empty host is NOT acceptable — it
            # breaks the split-host migration.
            case "$DCHOST" in
                qbittorrent|gluetun)
                    pass "Radarr download client valid: QBittorrent, enabled, host='$DCHOST' (compose service name, not an IP)" ;;
                *)
                    fail "Radarr qBittorrent download client host='$DCHOST' (must be a compose service name: 'qbittorrent' or 'gluetun' — an IP/localhost/empty breaks the split-host migration)" ;;
            esac
        fi
    fi
    code=$(curl -s -m 15 -o "$OUTDIR/p7_radarr_cf.json" -w '%{http_code}' -H "X-Api-Key: $RKEY" "$RURL/api/v3/customformat" 2>/dev/null || true)
    if [ "$code" != "200" ]; then
        fail "Radarr /api/v3/customformat -> HTTP $code"
    else
        CFNAMES="$(python3 - "$OUTDIR/p7_radarr_cf.json" <<'PY' 2>/dev/null
import json, sys
try:
    cfs = json.load(open(sys.argv[1]))
    print(",".join(sorted(str(c.get("name", "")) for c in cfs)))
except Exception:
    pass
PY
)"
        echo "  radarr custom formats (total $(printf '%s' "$CFNAMES" | awk -F, '{print NF}')): $CFNAMES"
        MISSCF=0
        for CF in "NO TrueHD / Atmos" "NO DTS-HD / DTS-X" "NO Remux" "NO MULTi / DUAL" "PREF H.264" "PREF AC3"; do
            printf '%s' "$CFNAMES" | grep -qF "$CF" || MISSCF=$((MISSCF + 1))
        done
        if [ "$MISSCF" -eq 0 ]; then
            pass "all 6 managed Radarr Custom Formats present (anti-remux radar — fix 87)"
        else
            fail "$MISSCF of 6 managed Custom Formats missing (fix 87)"
        fi
    fi
    # fix 91 — the quality-profile LANGUAGE spec decides which releases Radarr
    # accepts. The spec compares the RELEASE TITLE's language against the pinned
    # value, not the film's originalLanguage: a profile pinned to a positive id
    # (e.g. English=1) therefore rejects every Spanish release, so a Spanish
    # film ("A Poet", 2025) is permanently undownloadable — "English is wanted,
    # but found Spanish". Only "Original" (-2) judges a release against the
    # movie's own originalLanguage, which is the household policy (keep the
    # original-language audio, let Bazarr supply the Spanish subtitles).
    # "Any" (-1) is also wrong: it stops the language check entirely and lets
    # a dub win.
    code=$(curl -s -m 15 -o "$OUTDIR/p7_radarr_profiles.json" -w '%{http_code}' -H "X-Api-Key: $RKEY" "$RURL/api/v3/qualityprofile" 2>/dev/null || true)
    if [ "$code" != "200" ]; then
        fail "Radarr /api/v3/qualityprofile -> HTTP $code"
    else
        LANGPROFS="$(python3 - "$OUTDIR/p7_radarr_profiles.json" <<'PY' 2>/dev/null
import json, sys
try:
    profs = json.load(open(sys.argv[1]))
    for p in profs:
        lang = p.get("language") or {}
        lid = lang.get("id")
        lname = lang.get("name")
        print("%s|%s|%s|%s" % (p.get("id"), p.get("name"),
                               "unset" if lid is None else lid,
                               "unset" if lname is None else lname))
except Exception:
    pass
PY
)"
        echo "$LANGPROFS" | sed 's/^/  |radarr-lang| /'
        BADLANG=""
        NPROF=0
        while IFS='|' read -r pid pname lid lname; do
            [ -n "${pid:-}" ] || continue
            NPROF=$((NPROF + 1))
            if [ "$lid" != "-2" ]; then
                BADLANG="$BADLANG $pname(id=$lid${lname:+, $lname})"
            fi
        done <<EOF
$LANGPROFS
EOF
        if [ "$NPROF" -eq 0 ]; then
            fail "Radarr returned no quality profile — language policy unverifiable"
        elif [ -n "$BADLANG" ]; then
            fail "quality profile(s) not on Original (-2):$BADLANG (fix 91 — a fixed language rejects the film's own-language releases)"
        else
            pass "all $NPROF Radarr quality profile(s) use Original (-2) language spec (fix 91)"
        fi
    fi
else
    fail "RADARR_URL / RADARR_API_KEY missing in $MEDIA_ASSISTANT_ENV — Radarr wiring unverifiable"
fi

# Bazarr: image pin, ffprobe audio-source flag, 3-row language profile
if [ "$SSH_UP" -eq 1 ]; then
    BZ_IMG="$(vmrun "sudo docker inspect -f '{{.Config.Image}}' bazarr 2>/dev/null" 2>/dev/null)"
    case "$BZ_IMG" in
        *bazarr:1.5.6) pass "Bazarr image $BZ_IMG (1.5.6 pin — OpenSubtitles.com gate)" ;;
        *)             fail "Bazarr image '${BZ_IMG:-absent}' (want 1.5.6)" ;;
    esac
else
    note "Bazarr image pin check skipped (SSH down)"
fi
if [ -n "$BKEY" ] && [ -n "$BURL" ]; then
    code=$(curl -s -m 15 -o "$OUTDIR/p7_bz_settings.json" -w '%{http_code}' -H "X-API-KEY: $BKEY" "$BURL/api/system/settings" 2>/dev/null || true)
    if [ "$code" != "200" ]; then
        fail "Bazarr /api/system/settings -> HTTP $code (key or URL wrong?)"
    else
        FLAG="$(python3 -c '
import json, sys
try:
    g = (json.load(open(sys.argv[1])) or {}).get("general") or {}
    print(str(g.get("parse_embedded_audio_track", "")).lower())
except Exception:
    pass' "$OUTDIR/p7_bz_settings.json" 2>/dev/null)"
        [ "$FLAG" = "true" ] \
            && pass "Bazarr parse_embedded_audio_track=true (fix 85: audio judged from the FILE)" \
            || fail "Bazarr parse_embedded_audio_track='$FLAG' (want true — fix 85)"
    fi
    code=$(curl -s -m 15 -o "$OUTDIR/p7_bz_profiles.json" -w '%{http_code}' -H "X-API-KEY: $BKEY" "$BURL/api/system/languages/profiles" 2>/dev/null || true)
    if [ "$code" != "200" ]; then
        fail "Bazarr /api/system/languages/profiles -> HTTP $code"
    else
        PROF="$(python3 - "$OUTDIR/p7_bz_profiles.json" <<'PY' 2>/dev/null
import json, sys

def as_bool(v):
    return str(v).strip().lower() == "true"

try:
    profiles = json.load(open(sys.argv[1]))
    for p in profiles:
        items = p.get("items") or []
        rows = [(i.get("language"), as_bool(i.get("hi")), as_bool(i.get("forced"))) for i in items]
        print("P|%s|%s|%s" % (p.get("profileId"), len(rows), ";".join("%s,%s,%s" % r for r in rows)))
except Exception:
    pass
PY
)"
        echo "$PROF" | sed 's/^/  |bz-profile| /'
        HIT="$(printf '%s\n' "$PROF" | grep -E 'P\|[0-9]*\|3\|ea,False,False;es,False,False;es,True,False' | head -n1)"
        if [ -n "$HIT" ]; then
            PID="$(printf '%s\n' "$HIT" | cut -d'|' -f2)"
            pass "Bazarr 3-row language profile present (LatAm non-HI, Castilian non-HI, Castilian HI — fix 83; profile id=${PID:-?})"
        else
            fail "no Bazarr profile matches the 3-row shape ea,es,es.hi with all rows non-forced (fix 83)"
        fi
    fi
else
    fail "BAZARR_URL / BAZARR_API_KEY missing in $MEDIA_ASSISTANT_ENV — Bazarr wiring unverifiable"
fi

# =============================================================================
# S7 — storage, hardlink & normalizer health
# =============================================================================
if [ "$SSH_UP" -eq 1 ]; then
    echo
    echo "--- S7: storage, hardlink & normalizer health ---"
    MROWS="$(vmrun "findmnt -rn -o TARGET,SOURCE,FSTYPE -R /data" 2>/dev/null)"
    echo "$MROWS" | sed 's/^/  |mount| /'
    # findmnt prints the KERNEL name (/dev/vdb), never the by-id link, so a
    # string match on 'virtio-media-data-lv' is a FALSE POSITIVE. Resolve
    # BOTH sides and compare the device paths:
    #   fstype == ext4  AND  readlink -f "$source" == readlink -f <by-id>
    DSRC="$(vmrun "findmnt -rn -o SOURCE /data 2>/dev/null | head -n1")"
    DFST="$(vmrun "findmnt -rn -o FSTYPE /data 2>/dev/null | head -n1")"
    DID="$(vmrun "readlink -f /dev/disk/by-id/virtio-media-data-lv 2>/dev/null")"
    DRSRC=""
    if [ -n "$DSRC" ]; then
        DRSRC="$(vmrun "readlink -f -- $(printf '%q' "$DSRC") 2>/dev/null")"
    fi
    if [ "$DFST" = "ext4" ] && [ -n "$DID" ] && [ -n "$DRSRC" ] && [ "$DRSRC" = "$DID" ]; then
        pass "/data is ext4 on virtio-media-data-lv (the serial pin of record, resolves to $DID)"
    else
        fail "/data mount shape unexpected (fstype='${DFST:-<none>}' source='${DSRC:-<none>}' resolved='${DRSRC:-<none>}' by-id='${DID:-<none>}') — want ext4 whose source resolves to /dev/disk/by-id/virtio-media-data-lv"
    fi
    MCOUNT="$(printf '%s\n' "$MROWS" | grep -c . || true)"
    [ "${MCOUNT:-0}" -eq 1 ] && pass "/data is a single mount (no submounts)" \
                             || fail "/data has $MCOUNT mount rows (want exactly 1)"
    USE="$(vmrun "df -P /data | awk 'NR==2{print \$5}'" 2>/dev/null | tr -d '%')"
    case "$USE" in
        ''|*[!0-9]*) fail "/data usage unreadable: '$USE'" ;;
        *) if [ "$USE" -lt 85 ]; then
               pass "/data free space >15% (used ${USE}%)"
           else
               fail "/data used ${USE}% (free <=15%) — normalize/migrate risk"
           fi ;;
    esac

    # normalize log: each failure must be paired with a LATER success for the
    # SAME path (fix 61/88); only unpaired failures are live faults.
    NORM_AWK="$(cat <<'NORMAWK'
/ fail\(/ && /kept original: / {
    p = $0; sub(/^.*kept original: /, "", p)
    nf++; fp[nf] = p; ok[nf] = 0; next
}
/ fail\(/ { other++; next }
/ done: / {
    p = $0; sub(/^[^ ]+ done: /, "", p); sub(/ \(audio:.*$/, "", p)
    for (i = 1; i <= nf; i++) if (fp[i] == p) ok[i] = 1
    next
}
/ ok\(already normalized\): / {
    p = $0; sub(/^[^ ]+ ok\(already normalized\): /, "", p)
    for (i = 1; i <= nf; i++) if (fp[i] == p) ok[i] = 1
    next
}
END {
    r = 0; u = 0
    for (i = 1; i <= nf; i++) { if (ok[i]) r++; else { u++; print "UNRESOLVED_FILE=" fp[i] } }
    print "FAIL_LINES=" nf + other
    print "RESOLVED=" r
    print "UNRESOLVED=" u + other
}
NORMAWK
)"
    NORM="$(vmrun 'sudo cat /var/log/media-normalize.log 2>/dev/null' | awk "$NORM_AWK")"
    NFL="$(printf '%s\n' "$NORM" | sed -n 's/^FAIL_LINES=//p')"
    NUNR="$(printf '%s\n' "$NORM" | sed -n 's/^UNRESOLVED=//p')"
    if [ -z "${NFL:-}" ]; then
        fail "normalizer log unreadable in the VM — normalizer health UNKNOWN"
    elif [ "${NUNR:-0}" -eq 0 ]; then
        pass "normalizer log: ${NFL} failure line(s), 0 unresolved (each followed by a later success)"
    else
        fail "${NUNR} of ${NFL} normalizer failure line(s) have NO later success for the same file:"
        printf '%s\n' "$NORM" | sed -n 's/^UNRESOLVED_FILE=/    /p'
        note "(a fail keeps the original — nothing lost; but this is an unresolved normalize fault)"
    fi

    # newest library file: 1 audio (non-TrueHD) + Spanish-only or 0 subs (fix 78)
    NEWF="$(vmrun "sudo find /data/media/movies -type f \\( -iname '*.mkv' -o -iname '*.mp4' \\) -printf '%T@ %p\n' 2>/dev/null | sort -n | tail -1 | cut -d' ' -f2-")"
    if [ -n "$NEWF" ]; then
        QNEWF="$(printf '%q' "$NEWF")"
        PROBE="$(vmrun "sudo bash -s -- $QNEWF" <<'PROBEEOF' 2>/dev/null
f="$1"
p() { sudo docker run --rm --entrypoint /usr/lib/jellyfin-ffmpeg/ffprobe \
        -v "$f":"$f":ro jellyfin/jellyfin:12.4 -v error "$@" "$f" 2>/dev/null; }
a=$(p -select_streams a -show_entries stream=index -of csv=p=0 | grep -c .)
ac=$(p -select_streams a -show_entries stream=codec_name -of csv=p=0 | head -n1 | tr '[:upper:]' '[:lower:]')
raw=$(p -select_streams s -show_entries stream=index:stream_tags=language -of csv=p=0)
n=$(printf '%s' "$raw" | grep -c . || true)
langs=$(printf '%s\n' "$raw" | cut -d, -f2 | tr '[:upper:]' '[:lower:]' \
        | grep -v '^$' | paste -sd, -)
echo "NA=$a"
echo "AC=$ac"
echo "NS=${n:-0}"
echo "NLANGS=$langs"
PROBEEOF
)"
        NA="$(printf '%s\n' "$PROBE" | sed -n 's/^NA=//p')"
        AC="$(printf '%s\n' "$PROBE" | sed -n 's/^AC=//p')"
        NS="$(printf '%s\n' "$PROBE" | sed -n 's/^NS=//p')"
        NLANGS="$(printf '%s\n' "$PROBE" | sed -n 's/^NLANGS=//p')"
        if [ -z "${NA:-}" ]; then
            note "newest library file probe returned nothing (quoting or docker error) — UNKNOWN, NOT 'none in the source'"
        else
            case "$AC" in
                truehd|mlp|dtsihd) fail "newest library file audio codec '$AC' (policy: never TrueHD/Atmos/DTS-HD — fix 59/78)" ;;
                *) pass "newest library file: audio=${NA} codec=${AC:-?} (TV-decodable)" ;;
            esac
            [ "${NA:-0}" -eq 1 ] && pass "newest library file has exactly 1 audio track (fix 59)" \
                                 || fail "newest library file has ${NA} audio tracks (policy: exactly 1)"
            NSUB="${NS:-0}"
            if [ "$NSUB" = "0" ]; then
                note "newest library file: subs=0 (policy allows Spanish subs; none in the source — Bazarr supplies the .srt)"
            else
                NONES="$(printf '%s' "${NLANGS:-}" | tr ',' '\n' | grep -vE '^(spa|es|es-.*|spanish)$' | grep -c . || true)"
                if [ "${NONES:-0}" -eq 0 ]; then
                    pass "newest library file: subs=$NSUB all Spanish (${NLANGS:-?}) — fix 78 shape"
                else
                    fail "newest library file has $NONES non-Spanish subtitle track(s) (${NLANGS:-?}) — policy not applied"
                fi
            fi
        fi
    else
        note "no library file found under /data/media/movies — newest-file probe skipped"
    fi

    # synced normalize log on the host (phase 6 timer product)
    if [ -r /run/media-assistant/media-normalize.log ]; then
        N="$(wc -l < /run/media-assistant/media-normalize.log)"
        pass "synced normalize log present on the host ($N lines)"
    else
        fail "/run/media-assistant/media-normalize.log missing — media-normalize-sync.timer product absent"
    fi
else
    note "S7 skipped (SSH down)"
fi

# =============================================================================
# S8 — Phase 6 Telegram assistant integration
# =============================================================================
echo
echo "--- S8: Phase 6 Telegram assistant integration ---"
if systemctl is-active --quiet media-assistant; then
    pass "media-assistant active"
else
    fail "media-assistant NOT active (TELEGRAM_BOT_TOKEN / TELEGRAM_ALLOWED_IDS set? journalctl -u media-assistant)"
fi
DB=/var/lib/media-assistant/requests.db
if [ -f "$DB" ]; then
    if python3 - "$DB" >/dev/null 2>&1 <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
cols = [r[1] for r in c.execute("PRAGMA table_info(media_requests)")]
need = {"id", "media_type", "title", "chat_id", "state",
        "last_notified_state", "announced_stalled"}
sys.exit(0 if not (need - set(cols)) else 1)
PY
    then
        pass "requests.db media_requests schema OK"
    else
        fail "requests.db media_requests schema incomplete"
    fi
else
    note "requests.db not yet created (service idle) — OK"
fi
OW="$(stat -c '%U:%G %a' "$MEDIA_ASSISTANT_ENV" 2>/dev/null || echo MISSING)"
[ "$OW" = "mediabot:mediabot 600" ] && pass ".env is 600 mediabot:mediabot" \
                                    || fail ".env owner/mode: $OW"
LINTOUT="$(env_lint "$MEDIA_ASSISTANT_ENV")"
LR="$?"
[ -n "$LINTOUT" ] && [ "$LINTOUT" != "missing" ] && echo "$LINTOUT"
[ "$LR" -eq 0 ] && pass ".env line-shape clean" || fail ".env line-shape violations above"
# Reconciled key contract (P7-5) — reconciled against phase5_apply.sh APPLY 7/7
# and phase6_apply.sh APPLY 4/6:
#   * 19 unconditional auto-harvested keys  -> must be present, else FAIL
#   *  2 best-effort optional API keys      -> present = PASS, absent = NOTE
#   *  2 operator-supplied Telegram keys    -> present = PASS, empty = NOTE
# Values are never echoed.
MISS=0
for K in PROWLARR_URL PROWLARR_API_KEY RADARR_URL RADARR_API_KEY SONARR_URL \
         SONARR_API_KEY LIDARR_URL LIDARR_API_KEY BAZARR_URL BAZARR_API_KEY \
         JELLYFIN_URL JELLYSEERR_URL QBITTORRENT_URL QBITTORRENT_USER \
         QBITTORRENT_PASS HERMES_API_URL HERMES_API_KEY HERMES_MODEL \
         HERMES_FALLBACK_MODEL; do
    V="$(get_var "$MEDIA_ASSISTANT_ENV" "$K")"
    if [ -n "$V" ]; then
        pass ".env key $K present"
    else
        fail ".env key $K missing/empty (19-key auto-harvested set of record)"
        MISS=$((MISS + 1))
    fi
done
[ "$MISS" -eq 0 ] && pass "all 19 .env keys of record present (values never echoed)"

# optional, best-effort harvest (phase6_apply.sh APPLY 4/6 writes these only
# when the source service already has a key — absence is a NOTE, not a FAIL)
for K in JELLYFIN_API_KEY JELLYSEERR_API_KEY; do
    V="$(get_var "$MEDIA_ASSISTANT_ENV" "$K")"
    if [ -n "$V" ]; then
        pass "optional .env key $K present"
    else
        note "optional .env key $K absent (best-effort harvest — not a failure)"
    fi
done

# operator-supplied (never auto-harvested): required only while the assistant
# service is active; empty means the service was held by phase6_apply.sh
for K in TELEGRAM_BOT_TOKEN TELEGRAM_ALLOWED_IDS; do
    V="$(get_var "$MEDIA_ASSISTANT_ENV" "$K")"
    if [ -n "$V" ]; then
        pass "operator .env key $K present"
    else
        note "operator .env key $K empty (media-assistant.service held — expected until filled)"
    fi
done

# every target URL must be reachable BY MEDIABOT (the service user), not root
if [ "$MISS" -lt 19 ] && command -v runuser >/dev/null 2>&1; then
    NUNREACH=0
    for K in PROWLARR_URL RADARR_URL SONARR_URL LIDARR_URL BAZARR_URL \
             JELLYFIN_URL JELLYSEERR_URL HERMES_API_URL QBITTORRENT_URL; do
        [ -n "$(get_var "$MEDIA_ASSISTANT_ENV" "$K")" ] || continue
        if [ "$K" = "QBITTORRENT_URL" ] && [ "$VPN_HAS_CREDS" -eq 0 ]; then
            note "$K target skipped (qBt start-gated on vpn.env credentials)"
            continue
        fi
        U="$(get_var "$MEDIA_ASSISTANT_ENV" "$K")"
        # fix 90 — the old trailing fallback appended a SECOND 000 (curl -w
        # already prints 000 on a failed connection and then exits non-zero),
        # so $C became the two-line string "000\n000" and the "!= 000" test
        # wrongly reported an unreachable target as reachable.  One line
        # only, and an empty result (curl could not run at all) still means
        # "not reachable".
        C="$(runuser -u mediabot -- curl -s -m 8 -o /dev/null -w '%{http_code}' "$U" 2>/dev/null | head -n1 || true)"
        C="${C:-000}"
        if [ "$C" != "000" ]; then
            pass "$K reachable by mediabot (HTTP $C)"
        else
            fail "$K NOT reachable by mediabot (connection failed as the service user)"
            NUNREACH=$((NUNREACH + 1))
        fi
    done
    [ "$NUNREACH" -eq 0 ] && pass "every reachable target answers for mediabot (no root-privilege dependency)"
elif [ "$MISS" -ge 19 ]; then
    note ".env harvest missing — URL reachability skipped"
else
    note "runuser unavailable — URL reachability skipped"
fi

# =============================================================================
# S9 — current-run journal cleanliness (fix 88: only the CURRENT run counts)
# =============================================================================
echo
echo "--- S9: journal cleanliness (current run only) ---"
JRNL_AWK="$(cat <<'JRANLEOF'
/status=143|exiting on signal 15|Stopping |Stopped / { stop=1; next }
/Failed with result .exit-code./ && stop == 1 { next }
/ Started | Listening on / { n=0; stop=0; next }
{ stop=0; n++; buf[n]=$0 }
END { for (i = 1; i <= n; i++) print buf[i] }
JRANLEOF
)"
CADDY_BENIGN='pki.ca.local","msg":"failed to install root certificate'
for U in litellm hermes-api hermes-serve media-assistant \
         jellyfin-lan-proxy.socket jellyfin-discovery caddy; do
    if ! systemctl is-active --quiet "$U" 2>/dev/null; then
        note "$U not active — journal scan skipped"
        continue
    fi
    RAW="$(journalctl -b -u "$U" -n 60 --no-pager 2>/dev/null)"
    BENIGN=0
    if [ "$U" = "caddy" ]; then
        BENIGN="$(printf '%s\n' "$RAW" | grep -cF "$CADDY_BENIGN" || true)"
        RAW="$(printf '%s\n' "$RAW" | grep -vF "$CADDY_BENIGN" || true)"
    fi
    ERRS="$(printf '%s\n' "$RAW" | awk "$JRNL_AWK" \
        | grep -ciE 'traceback|critical|failed|denied|ordering cycle|deleted to break' || true)"
    if [ "${ERRS:-0}" -ge 1 ]; then
        note "$U: $ERRS error-signature line(s) in the current run — review: journalctl -b -u $U -n 20"
    elif [ "${BENIGN:-0}" -ge 1 ]; then
        pass "$U journal clean ($BENIGN documented local-CA line ignored — AGENTS.md)"
    else
        pass "$U journal clean of failure signatures (current run)"
    fi
done

# =============================================================================
# S10 — Split-Host Migration Readiness Audit
# =============================================================================
echo
echo "--- S10: Split-Host Migration Readiness Audit ---"
if [ "$SSH_UP" -eq 1 ]; then
    MROWS="$(vmrun "findmnt -rn -o TARGET,SOURCE,FSTYPE -R /data" 2>/dev/null)"
    MCOUNT="$(printf '%s\n' "$MROWS" | grep -c . || true)"
    # same robust probe as S7: resolve the by-id link and compare device
    # paths (findmnt only ever prints the kernel name /dev/vdb).
    DSRC="$(vmrun "findmnt -rn -o SOURCE /data 2>/dev/null | head -n1")"
    DFST="$(vmrun "findmnt -rn -o FSTYPE /data 2>/dev/null | head -n1")"
    DID="$(vmrun "readlink -f /dev/disk/by-id/virtio-media-data-lv 2>/dev/null")"
    DRSRC=""
    if [ -n "$DSRC" ]; then
        DRSRC="$(vmrun "readlink -f -- $(printf '%q' "$DSRC") 2>/dev/null")"
    fi
    if [ "$DFST" = "ext4" ] && [ -n "$DID" ] && [ -n "$DRSRC" ] && [ "$DRSRC" = "$DID" ]; then
        pass "/data = ONE ext4 mount on virtio-media-data-lv (single rsync source)"
    else
        fail "/data mount shape unexpected (fstype='${DFST:-<none>}' source='${DSRC:-<none>}' resolved='${DRSRC:-<none>}' by-id='${DID:-<none>}') — a migration needs exactly one ext4 mount on virtio-media-data-lv"
    fi
    [ "${MCOUNT:-0}" -eq 1 ] || fail "/data has $MCOUNT mount row(s) (must be exactly 1)"

    NVOL="$(vmrun "sudo docker volume ls -q | wc -l" 2>/dev/null)"
    [ "${NVOL:-?}" = "0" ] && pass "no named docker volumes (all state lives under /data)" \
                            || fail "named docker volumes present ($NVOL) — their contents live outside /data"
    VBIND="$(vmrun "sudo docker inspect -f '{{range .Mounts}}{{.Type}} {{end}}' \$(sudo docker ps -aq) 2>/dev/null" \
            | grep -co 'volume' || true)"
    [ "${VBIND:-0}" -eq 0 ] && pass "no container mount of type=volume (binds only)" \
                            || fail "$VBIND container mount(s) of type=volume (binds only, please)"

    FOOT="$(vmrun "sudo du -sh /data 2>/dev/null" 2>/dev/null | awk '{print $1}')"
    HL="$(vmrun "sudo find /data -type f -links +1 2>/dev/null | wc -l" 2>/dev/null)"
    if [ -n "$FOOT" ] && [ -n "$HL" ]; then
        pass "/data footprint ${FOOT} | hardlinked files (>1 link): ${HL}"
        [ "${HL:-0}" -gt 0 ] \
            && note "hardlinks are the Radarr/Sonarr no-copy import — any migration copy must preserve them (-H)" || true
    else
        fail "/data footprint or hardlink count unreadable"
    fi

    ODN=0
    for PF in /var/lib/media-normalize/done.list; do
        if vmrun "sudo test -f $PF" 2>/dev/null; then
            pass "out-of-/data item (VM): $PF present"
            ODN=$((ODN + 1))
        else
            note "out-of-/data item (VM): $PF absent (nothing to migrate at this path yet)"
        fi
    done
    for HF in "$VPN_ENV_HOST" /etc/media-vm/family-media-ca.crt /etc/media-vm/deploy_ed25519.pub; do
        [ -f "$HF" ] && pass "out-of-/data item (host): $HF present" \
                     || fail "out-of-/data item (host): $HF MISSING (required for migration)"
    done
    if [ -f "$QBT_PW" ]; then
        pass "out-of-/data item (host): $QBT_PW present"
    else
        note "out-of-/data item (host): $QBT_PW absent (optional — fix 71)"
    fi

    COMPOSE="$SRC_DIR/phase5_compose.yaml"
    if [ -f "$COMPOSE" ]; then
        BADURLS="$(grep -nE 'https?://' "$COMPOSE" \
                   | grep -v 'JELLYFIN_PublishedServerUrl' \
                   | grep -E '(192\.168\.|127\.0\.0\.1|localhost)' || true)"
        [ -z "$BADURLS" ] \
            && pass "compose spec: no IP/localhost inter-container URL (service names only)" \
            || { fail "compose spec contains IP/localhost URLs outside JELLYFIN_PublishedServerUrl:"; echo "$BADURLS" | sed 's/^/    /'; }
    else
        fail "compose spec missing: $COMPOSE"
    fi
    if [ -n "$RURL" ] && [ -n "$RKEY" ] && [ -f "$OUTDIR/p7_radarr_dc.json" ]; then
        DCHOST="$(python3 - "$OUTDIR/p7_radarr_dc.json" <<'PY' 2>/dev/null
import json, sys
try:
    for c in json.load(open(sys.argv[1])):
        if str(c.get("implementation", "")).lower() == "qbittorrent":
            fields = {f.get("name"): f.get("value") for f in (c.get("fields") or [])}
            print(fields.get("host", "?")); break
except Exception:
    pass
PY
)"
        # 'gluetun' is a compose service name as well (qBittorrent shares
        # gluetun's netns) — both are valid; an IP/localhost is not.
        case "$DCHOST" in
            qbittorrent|gluetun)
                pass "Radarr -> qBittorrent uses the compose service name (no IP hard-coded)" ;;
            *)
                note "Radarr download-client host: '${DCHOST:-?}' (S6 already verdicts this)" ;;
        esac
    fi

    if [ -f "$MEDIA_ASSISTANT_ENV" ]; then
        MHKEYS="$(grep -E '^[A-Za-z_][A-Za-z0-9_]*=.*192\.168\.122\.10' "$MEDIA_ASSISTANT_ENV" 2>/dev/null | cut -d= -f1 | tr '\n' ' ')"
        if [ -n "$MHKEYS" ]; then
            note "env keys pointing at $VM_IP today (migration touch-list; names only):"
            note "MEDIA_HOST = $VM_IP (the value that changes to <NEW_MEDIA_LAN_IP> after split-host migration)"
            echo "$MHKEYS" | tr ' ' '\n' | grep . | sed 's/^/    /'
        else
            note "no .env key references $VM_IP (MEDIA_HOST already migrated?)"
        fi
    else
        fail "$MEDIA_ASSISTANT_ENV missing — cannot build the migration key inventory"
    fi
else
    fail "S10 skipped — media-vm unreachable (SSH down): no migration evidence"
fi

# =============================================================================
# S11 — Live-Secret Public-Git Leak Check
# =============================================================================
echo
echo "--- S11: live-secret public-git leak check ---"
# Load every live secret-shaped value into a root-only pattern file (values are
# NEVER echoed, never printed, not even a length). Then grep the ENTIRE working
# tree (tracked + untracked non-ignored) and `git log -p --all` for ANY
# occurrence. Secret-shaped = var name contains KEY/PASSWORD/TOKEN/SECRET/
# PRIVATE/PASS; value length >= 6; values starting with '/' (filesystem paths)
# are excluded. A hit is a FAIL: public git must never contain a live secret.
PFILE="$OUTDIR/p7_secret_patterns.txt"
GITDUMP="$OUTDIR/p7_gitlog_dump.txt"
FOUND="$OUTDIR/p7_leak_hits.txt"
cleanup_s11() { shred -u "$PFILE" "$GITDUMP" "$FOUND" 2>/dev/null || rm -f "$PFILE" "$GITDUMP" "$FOUND"; }
: >"$PFILE"; : >"$FOUND"
chmod 600 "$PFILE" "$FOUND"
umask 077
collect_secrets() {
    awk -F= '
        $0 !~ /^[[:space:]]*#/ && $1 ~ /^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*[[:space:]]*$/ {
            k = $1; gsub(/[[:space:]]/, "", k)
            v = substr($0, index($0, "=") + 1)
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
            if (k ~ /(KEY|PASSWORD|TOKEN|SECRET|PRIVATE|PASS)/ && length(v) >= 6 && substr(v, 1, 1) != "/")
                print v
        }' "$1" 2>/dev/null
}
NSECR=0
for SF in "$LITELLM_ENV" "$HERMES_ENV" "$MEDIA_ASSISTANT_ENV" "$VPN_ENV_HOST"; do
    if [ -f "$SF" ]; then
        collect_secrets "$SF" >>"$PFILE"
    else
        note "secret source absent: $SF (skipped)"
    fi
done
if [ -f "$QBT_PW" ]; then
    QPW="$(tr -d '[:space:]' <"$QBT_PW" 2>/dev/null)"
    [ -n "$QPW" ] && printf '%s\n' "$QPW" >>"$PFILE"
fi
# de-duplicate, drop empties, keep order-insensitive
sort -u "$PFILE" | grep -vE '^$' >"$PFILE.f" 2>/dev/null || true
mv -f "$PFILE.f" "$PFILE"
# fix 90 — DOUBLE-ZERO bug: `grep -c` PRINTS "0" and exits 1 when it matches
# nothing, so the trailing `|| echo` fallback (which printed a literal zero)
# appended a SECOND "0" and X became the two-line string "0\n0" — every
# `[ "$X" -ge 1 ]` then died with "[: 0\n0: integer expected" (the verdict
# itself stayed right, but the script printed a shell error to the operator).
# The safe idiom: take the count from the FIRST output line and swallow the
# failing grep's non-zero exit with "|| true" — this script runs under
# "set -uo pipefail", so a failing grep inside the pipeline would otherwise
# make the whole substitution non-zero.
NSECR="$(grep -c . "$PFILE" 2>/dev/null | head -n1 || true)"
if [ "${NSECR:-0}" -eq 0 ]; then
    note "no live secret-shaped value found to scan (skeleton envs?) — leak check vacuous"
else
    echo "  loaded $NSECR live secret value(s) into memory (never echoed)"
    # the greps MUST run with $SRC_DIR as cwd: git ls-files prints paths
    # relative to the repo root, so a grep from elsewhere would silently miss
    # every file and report a false "clean".
    # NOTE: root runs this script but the repo is owned by jordan, so git
    # would abort with 'fatal: detected dubious ownership' — every git call
    # therefore carries -c safe.directory=<repo>.
    if git -c "safe.directory=$SRC_DIR" -C "$SRC_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        ( cd "$SRC_DIR" && git -c "safe.directory=$SRC_DIR" ls-files -z \
            | xargs -0 -r grep -lF -f "$PFILE" -- 2>/dev/null ) >>"$FOUND" || true
        ( cd "$SRC_DIR" && git -c "safe.directory=$SRC_DIR" ls-files --others --exclude-standard -z \
            | xargs -0 -r grep -lF -f "$PFILE" -- 2>/dev/null ) >>"$FOUND" || true
        # full git history (every commit diff ever published or staged)
        git -c "safe.directory=$SRC_DIR" -C "$SRC_DIR" log --all -p --no-color >"$GITDUMP" 2>/dev/null || true
        # fix 90 — same double-zero idiom as NSECR above: keep the
        # "| head -n1 || true" guard so the counter is always ONE numeric line.
        GITHITS="$(grep -cF -f "$PFILE" "$GITDUMP" 2>/dev/null | head -n1 || true)"
        TREEHITS="$(sort -u "$FOUND" | grep -c . | head -n1 || true)"
        if [ "${TREEHITS:-0}" -ge 1 ]; then
            fail "LIVE SECRET VALUE(S) FOUND IN THE WORKING TREE — files (names only, lines never printed):"
            sort -u "$FOUND" | sed 's/^/    /'
        else
            pass "no live secret value occurs in any tracked or untracked non-ignored file"
        fi
        if [ "${GITHITS:-0}" -ge 1 ]; then
            fail "LIVE SECRET VALUE OCCURS IN GIT HISTORY ($GITHITS line(s)) — rotate the affected credential and rewrite history"
        else
            pass "no live secret value occurs anywhere in git history (git log -p --all)"
        fi
    else
        fail "$SRC_DIR is not a git work tree — public-git leak check impossible"
    fi
fi
cleanup_s11

echo
echo "=== Phase 7 live audit complete ==="
echo "=== VERIFY_FAILS=$FAILS ==="
if [ "$FAILS" -gt 0 ]; then
    echo "Paste EVERYTHING above back to the agent (no secrets in output — all values masked)." >&2
fi
exit 0
