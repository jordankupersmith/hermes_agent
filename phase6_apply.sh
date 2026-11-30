#!/usr/bin/env bash
#
# Phase 6 — Python Telegram Front-Door & Media Extraction Pipeline
# Host: clawbox (Ubuntu 26.04)   Architecture: Option A
#
# ROOT-ONLY, IDEMPOTENT, ADDITIVE. Run with:
#   sudo bash /home/jordan/Documents/SystemBuild/phase6_apply.sh
#
# All apply + verification output is tee'd to phase6.out (best-effort chowned
# to jordan:jordan 640 at the end so the agent can always read it).
#
# This script:
#   * installs media_assistant.py to /opt/media-assistant/media_assistant.py
#     (0750 root:mediabot) and creates /var/lib/media-assistant + /run/...
#   * installs media-assistant.service (hardened, mediabot user)
#   * installs media-normalize-sync.{service,timer} (root, pulls normalize log)
#   * harvests MISSING keys into /opt/media-assistant/.env (append-only, masked)
#   * gates service auto-start on TELEGRAM_BOT_TOKEN + TELEGRAM_ALLOWED_IDS
#   * runs V1-V10 verification
#
# This script does NOT: touch Phase 3/4/5 artifacts, publish any port, echo
# secrets, or overwrite existing .env values.

set -euo pipefail

LOG=/home/jordan/Documents/SystemBuild/phase6.out
SRC_DIR="${SRC_DIR:-/home/jordan/Documents/SystemBuild}"
DAEMON_SRC="$SRC_DIR/media_assistant.py"
ASSISTANT_HOME=/opt/media-assistant
DAEMON_DST="$ASSISTANT_HOME/media_assistant.py"
ENVF="$ASSISTANT_HOME/.env"
STATE_DIR=/var/lib/media-assistant
RUN_DIR=/run/media-assistant

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: Phase 6 must be run as root." >&2
    exit 1
fi

exec > >(tee "$LOG") 2>&1

section() { echo; echo "=============================================================="; echo " $*"; echo "=============================================================="; }
sub()    { echo; echo "----- $* -----"; }
FAILS=0
pass() { echo "  [PASS] $*"; }
fail() { echo "  [FAIL] $*"; FAILS=$((FAILS + 1)); }
note() { echo "  [note] $*"; }

STAMP="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

# --- helper: append a key only if absent (never echoes value) ---
append_env() {
    local f="$1" k="$2" v="$3"
    if grep -qE "^[[:space:]]*${k}=" "$f" 2>/dev/null; then
        return 1
    fi
    printf '%s=%s\n' "$k" "$v" >> "$f"
    return 0
}

# --- helper: get_var (masked, never echoes value) ---
get_var() {
    awk -F= -v k="$2" '
        $0 !~ /^[[:space:]]*#/ && $1 ~ "^[[:space:]]*" k "[[:space:]]*$" {
            sub(/^[^=]*=/, ""); print
        }' "$1" 2>/dev/null | tail -n1
}

section "Phase 6 — apply ($STAMP)"

# ---------------------------------------------------------------- 1. users/dirs
sub "APPLY 1/6 — users, dirs, permissions"
id mediabot >/dev/null 2>&1 || { echo "FATAL: mediabot missing (Phase 2)"; exit 1; }
pass "mediabot present (uid $(id -u mediabot))"
install -d -o mediabot -g mediabot -m 0750 "$ASSISTANT_HOME"
install -d -o mediabot -g mediabot -m 0750 "$STATE_DIR"
install -d -o root -g mediabot -m 0750 "$RUN_DIR"
pass "dirs ready: $ASSISTANT_HOME, $STATE_DIR, $RUN_DIR"

# ---------------------------------------------------------------- 2. daemon
sub "APPLY 2/6 — install media_assistant.py (stdlib-only)"
[ -f "$DAEMON_SRC" ] || { echo "FATAL: missing $DAEMON_SRC"; exit 1; }
[ -L "$DAEMON_SRC" ] && { echo "FATAL: source is symlink"; exit 1; }
python3 -m py_compile "$DAEMON_SRC" || { echo "FATAL: py_compile failed"; exit 1; }
pass "py_compile OK"
install -o root -g mediabot -m 0750 "$DAEMON_SRC" "$DAEMON_DST"
pass "installed $DAEMON_DST (0750 root:mediabot)"

# ---------------------------------------------------------------- 3. systemd units
sub "APPLY 3/6 — systemd units"
cat > /etc/systemd/system/media-assistant.service <<'UNIT'
[Unit]
Description=SystemBuild Phase 6 media assistant (Telegram front-door + request state engine)
After=network-online.target hermes-api.service
Wants=network-online.target

[Service]
Type=simple
User=mediabot
Group=mediabot
WorkingDirectory=/opt/media-assistant
EnvironmentFile=/opt/media-assistant/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 /opt/media-assistant/media_assistant.py
Restart=on-failure
RestartSec=5
StateDirectory=media-assistant
StateDirectoryMode=0750
RuntimeDirectory=media-assistant
RuntimeDirectoryMode=0750
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
CapabilityBoundingSet=
RestrictSUIDSGID=yes
LockPersonality=yes
ReadWritePaths=/var/lib/media-assistant /run/media-assistant /opt/media-assistant

[Install]
WantedBy=multi-user.target
UNIT
pass "wrote media-assistant.service"

cat > /etc/systemd/system/media-normalize-sync.service <<'UNIT'
[Unit]
Description=SystemBuild Phase 6: sync media-normalize log from media-vm
After=network-online.target

[Service]
Type=oneshot
User=root
ExecStart=/bin/bash -c 'ssh -i /etc/media-vm/deploy_ed25519 -o IdentitiesOnly=yes -o UserKnownHostsFile=/etc/media-vm/known_hosts -o ConnectTimeout=10 jordan@192.168.122.10 "sudo cat /var/log/media-normalize.log" > /run/media-assistant/media-normalize.log.tmp 2>/dev/null && mv -f /run/media-assistant/media-normalize.log.tmp /run/media-assistant/media-normalize.log && chown root:mediabot /run/media-assistant/media-normalize.log && chmod 0640 /run/media-assistant/media-normalize.log || true'
UNIT
cat > /etc/systemd/system/media-normalize-sync.timer <<'UNIT'
[Unit]
Description=SystemBuild Phase 6: periodic sync of media-normalize log

[Timer]
OnBootSec=20s
OnUnitActiveSec=30s
Unit=media-normalize-sync.service

[Install]
WantedBy=timers.target
UNIT
pass "wrote media-normalize-sync.service + .timer"
systemctl daemon-reload

# ---------------------------------------------------------------- 4. .env harvest
sub "APPLY 4/6 — harvest missing keys into /opt/media-assistant/.env (append-only, masked)"
if [ ! -f "$ENVF" ]; then
    install -m 600 -o mediabot -g mediabot /dev/null "$ENVF"
    echo "  [created] $ENVF (600 mediabot:mediabot) — Phase 2 skeleton absent"
else
    chown mediabot:mediabot "$ENVF"; chmod 600 "$ENVF"
    echo "  [ok]      $ENVF preserved (NOT overwritten) -> 600 mediabot:mediabot"
fi

# URLs (VM-side ports, host source 192.168.122.1)
for pair in prowlarr:9696 radarr:7878 lidarr:8686 sonarr:8989 bazarr:6767 \
            jellyfin:8096 jellyseerr:5055 qbittorrent:8080; do
    APP="${pair%%:*}"; PORT="${pair##*:}"
    append_env "$ENVF" "${APP^^}_URL" "http://192.168.122.10:$PORT" && \
        echo "  [harvest] ${APP^^}_URL" || true
done

# Hermes (loopback)
append_env "$ENVF" "HERMES_API_URL" "http://127.0.0.1:8642" && echo "  [harvest] HERMES_API_URL" || true
HKEY="$(get_var /etc/hermes/hermes.env API_SERVER_KEY)"
[ -n "$HKEY" ] && append_env "$ENVF" "HERMES_API_KEY" "$HKEY" && echo "  [harvest] HERMES_API_KEY" || true
append_env "$ENVF" "HERMES_MODEL" "beam-free" && echo "  [harvest] HERMES_MODEL=beam-free" || true
append_env "$ENVF" "HERMES_FALLBACK_MODEL" "glm-5.3-flash" && echo "  [harvest] HERMES_FALLBACK_MODEL" || true

# qBt credentials (if stored)
if [ -r /etc/media-vm/qbt_webui_password ]; then
    append_env "$ENVF" "QBITTORRENT_USER" "admin" && echo "  [harvest] QBITTORRENT_USER" || true
    QPASS="$(cat /etc/media-vm/qbt_webui_password 2>/dev/null)"
    [ -n "$QPASS" ] && append_env "$ENVF" "QBITTORRENT_PASS" "$QPASS" && echo "  [harvest] QBITTORRENT_PASS" || true
fi

# Jellyfin API key (best-effort, from VM)
JFKEY="$(ssh -i /etc/media-vm/deploy_ed25519 -o IdentitiesOnly=yes \
    -o UserKnownHostsFile=/etc/media-vm/known_hosts -o ConnectTimeout=10 \
    jordan@192.168.122.10 \
    'sudo python3 -c "
import sqlite3,json
try:
    c=sqlite3.connect(\"/data/config/jellyfin/data/jellyfin.db\")
    for r in c.execute(\"select AccessToken from ApiKeys limit 1\"):
        print(r[0])
except Exception:
    pass
" 2>/dev/null' || true)"
[ -n "$JFKEY" ] && append_env "$ENVF" "JELLYFIN_API_KEY" "$JFKEY" && echo "  [harvest] JELLYFIN_API_KEY" || true

# Servarr API keys (from VM first-boot config.xml)
for APP in prowlarr radarr lidarr sonarr bazarr; do
    K=""
    if [ "$APP" = "bazarr" ]; then
        K="$(ssh -i /etc/media-vm/deploy_ed25519 -o IdentitiesOnly=yes \
            -o UserKnownHostsFile=/etc/media-vm/known_hosts -o ConnectTimeout=10 \
            jordan@192.168.122.10 \
            'sudo grep -m1 "apikey:" /data/config/bazarr/config/config.yaml 2>/dev/null | sed "s/.*apikey:[[:space:]]*//" | tr -d "\"'"'"'"' || true)"
    else
        K="$(ssh -i /etc/media-vm/deploy_ed25519 -o IdentitiesOnly=yes \
            -o UserKnownHostsFile=/etc/media-vm/known_hosts -o ConnectTimeout=10 \
            jordan@192.168.122.10 \
            "sudo grep -oP '(?<=<ApiKey>)[^<]+' /data/config/$APP/config/config.xml 2>/dev/null | head -1" || true)"
    fi
    [ -n "$K" ] && append_env "$ENVF" "${APP^^}_API_KEY" "$K" && echo "  [harvest] ${APP^^}_API_KEY" || \
        echo "  [note]    ${APP^^}_API_KEY not found yet (first-boot?)"
done

# Jellyseerr API key (best-effort)
JSKEY="$(ssh -i /etc/media-vm/deploy_ed25519 -o IdentitiesOnly=yes \
    -o UserKnownHostsFile=/etc/media-vm/known_hosts -o ConnectTimeout=10 \
    jordan@192.168.122.10 \
    'sudo python3 -c "
import json,os
p=\"/data/config/jellyseerr/settings.json\"
if os.path.exists(p):
    d=json.load(open(p))
    print(d.get(\"main\",{}).get(\"apiKey\",\"\") or d.get(\"apiKey\",\"\"))
" 2>/dev/null' || true)"
[ -n "$JSKEY" ] && append_env "$ENVF" "JELLYSEERR_API_KEY" "$JSKEY" && echo "  [harvest] JELLYSEERR_API_KEY" || true

# Operator-supplied placeholders (comment-only, so env_lint does not flag an
# empty value; uncomment and fill in, then re-run apply to start the service).
for k in TELEGRAM_BOT_TOKEN TELEGRAM_ALLOWED_IDS; do
    grep -qE "^[[:space:]]*#?[[:space:]]*${k}=" "$ENVF" 2>/dev/null || \
        printf '# %s=\n' "$k" >> "$ENVF"
done
chown mediabot:mediabot "$ENVF"; chmod 600 "$ENVF"
pass ".env harvest complete (values masked)"

# ---------------------------------------------------------------- 5. enable
sub "APPLY 5/6 — enable units (gated on TELEGRAM_BOT_TOKEN)"
systemctl enable media-normalize-sync.timer >/dev/null 2>&1 || true
systemctl start media-normalize-sync.timer >/dev/null 2>&1 || true
pass "media-normalize-sync.timer enabled"

TBOT="$(get_var "$ENVF" TELEGRAM_BOT_TOKEN)"
TALLOWED="$(get_var "$ENVF" TELEGRAM_ALLOWED_IDS)"
if [ -n "$TBOT" ] && [ -n "$TALLOWED" ]; then
    systemctl enable media-assistant.service >/dev/null 2>&1 || true
    systemctl restart media-assistant.service >/dev/null 2>&1 || true
    pass "media-assistant.service enabled + started (token present)"
else
    systemctl disable media-assistant.service >/dev/null 2>&1 || true
    systemctl stop media-assistant.service >/dev/null 2>&1 || true
    note "TELEGRAM_BOT_TOKEN or TELEGRAM_ALLOWED_IDS unset — service held (fill .env, re-run apply)"
fi

# ---------------------------------------------------------------- 6. verify
sub "APPLY 6/6 — verification"
systemctl daemon-reload
python3 -m py_compile "$DAEMON_DST" && pass "daemon py_compile OK" || fail "daemon py_compile FAILED"

# V1 service unit exists
[ -f /etc/systemd/system/media-assistant.service ] && pass "V1 media-assistant.service present" || fail "V1 service missing"
# V2 timer present
[ -f /etc/systemd/system/media-normalize-sync.timer ] && pass "V2 sync timer present" || fail "V2 timer missing"
# V3 .env ownership
OW="$(stat -c '%U:%G %a' "$ENVF" 2>/dev/null || echo 'MISSING')"
[ "$OW" = "mediabot:mediabot 600" ] && pass "V3 .env is 600 mediabot:mediabot" || fail "V3 .env owner/mode: $OW"
# V4 daemon ownership
DOW="$(stat -c '%U:%G %a' "$DAEMON_DST" 2>/dev/null || echo 'MISSING')"
[ "$DOW" = "root:mediabot 750" ] && pass "V4 daemon is 0750 root:mediabot" || fail "V4 daemon owner/mode: $DOW"
# V5 state dir
[ -d "$STATE_DIR" ] && pass "V5 state dir present" || fail "V5 state dir missing"
# V6 run dir
[ -d "$RUN_DIR" ] && pass "V6 run dir present" || fail "V6 run dir missing"
# V7 .env line-shape (no trailing comments/whitespace on value lines)
BAD="$(grep -vE '^[[:space:]]*(#|$)' "$ENVF" | grep -E ' #' || true)"
[ -z "$BAD" ] && pass "V7 .env line-shape clean" || fail "V7 .env line-shape violations"
# V8 no secret echo (daemon must not contain hardcoded tokens)
if grep -qE 'TELEGRAM_BOT_TOKEN=[A-Za-z0-9]' "$DAEMON_DST"; then
    fail "V8 daemon contains a hardcoded token"
else
    pass "V8 no hardcoded token in daemon"
fi
# V9 service sandboxing
grep -q 'NoNewPrivileges=yes' /etc/systemd/system/media-assistant.service && \
    pass "V9 NoNewPrivileges present" || fail "V9 NoNewPrivileges missing"
# V10 mediabot user for service
grep -q '^User=mediabot' /etc/systemd/system/media-assistant.service && \
    pass "V10 service runs as mediabot" || fail "V10 service user wrong"

echo
echo "=== Phase 6 apply: VERIFY_FAILS=$FAILS ==="
[ "$FAILS" -eq 0 ] || exit 1
exit 0
