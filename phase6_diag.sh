#!/usr/bin/env bash
#
# Phase 6 live smoke — READ-ONLY, run AFTER phase6_apply.sh succeeded.
#   sudo bash /home/jordan/Documents/SystemBuild/phase6_diag.sh
#
set -u

ASSISTANT_HOME=/opt/media-assistant
DAEMON="$ASSISTANT_HOME/media_assistant.py"
ENVF="$ASSISTANT_HOME/.env"
STATE_DIR=/var/lib/media-assistant
RUN_DIR=/run/media-assistant

FAILS=0
pass() { echo "  [PASS] $*"; }
fail() { echo "  [FAIL] $*"; FAILS=$((FAILS + 1)); }
note() { echo "  [note] $*"; }

echo "=== Phase 6 live smoke (read-only) ==="
echo

# S1 service states
echo "--- S1: service states ---"
for U in media-assistant media-normalize-sync.timer; do
    if systemctl is-active --quiet "$U" 2>/dev/null; then
        pass "$U active"
    else
        # timer may be inactive if token unset — note, not fail
        if [ "$U" = "media-normalize-sync.timer" ]; then
            fail "$U NOT active"
        else
            TBOT="$(grep -m1 '^TELEGRAM_BOT_TOKEN=' "$ENVF" 2>/dev/null | cut -d= -f2- | tr -d '[:space:]')"
            if [ -z "$TBOT" ] || [ "$TBOT" = "#" ]; then
                note "$U held (TELEGRAM_BOT_TOKEN unset) — expected"
            else
                fail "$U NOT active"
            fi
        fi
    fi
done

# S2 listeners: no unexpected LAN binds from this phase (daemon has no listener)
echo
echo "--- S2: no new listeners introduced by Phase 6 ---"
BAD="$(ss -tlnH 2>/dev/null | awk '{print $4}' | grep -E ':(8097|8098|9000)$' || true)"
[ -z "$BAD" ] && pass "no stray Phase-6 listeners" || fail "unexpected listeners: $BAD"

# S3 .env
echo
echo "--- S3: .env ownership + line-shape ---"
OW="$(stat -c '%U:%G %a' "$ENVF" 2>/dev/null || echo MISSING)"
[ "$OW" = "mediabot:mediabot 600" ] && pass ".env is 600 mediabot:mediabot" || fail ".env: $OW"
BAD="$(grep -vE '^[[:space:]]*(#|$)' "$ENVF" 2>/dev/null | grep -E ' #' || true)"
[ -z "$BAD" ] && pass ".env line-shape clean" || fail ".env line-shape violations"

# S4 key names (masked)
echo
echo "--- S4: harvested key names (values masked) ---"
for k in RADARR_URL RADARR_API_KEY SONARR_URL SONARR_API_KEY LIDARR_URL \
         LIDARR_API_KEY BAZARR_URL BAZARR_API_KEY JELLYFIN_URL \
         JELLYSEERR_URL QBITTORRENT_URL HERMES_API_URL HERMES_API_KEY \
         HERMES_MODEL QBITTORRENT_USER QBITTORRENT_PASS JELLYFIN_API_KEY \
         PROWLARR_URL PROWLARR_API_KEY; do
    if grep -qE "^[[:space:]]*${k}=" "$ENVF" 2>/dev/null; then
        pass "$k present"
    else
        note "$k missing (may be expected pre-first-boot)"
    fi
done

# S5 daemon file
echo
echo "--- S5: daemon artifact ---"
[ -f "$DAEMON" ] && pass "daemon present" || fail "daemon missing"
DOW="$(stat -c '%U:%G %a' "$DAEMON" 2>/dev/null || echo MISSING)"
[ "$DOW" = "root:mediabot 750" ] && pass "daemon 0750 root:mediabot" || fail "daemon mode: $DOW"
python3 -m py_compile "$DAEMON" 2>/dev/null && pass "daemon py_compile OK" || fail "daemon py_compile FAILED"

# S6 dirs
echo
echo "--- S6: state + run dirs ---"
[ -d "$STATE_DIR" ] && pass "state dir present" || fail "state dir missing"
[ -d "$RUN_DIR" ] && pass "run dir present" || fail "run dir missing"

# S7 DB schema (if exists)
echo
echo "--- S7: SQLite DB (if present) ---"
DB="$STATE_DIR/requests.db"
if [ -f "$DB" ]; then
    if python3 - "$DB" >/dev/null 2>&1 <<'PY'
import sqlite3,sys
c=sqlite3.connect(sys.argv[1])
cols=[r[1] for r in c.execute("PRAGMA table_info(media_requests)")]
need={"id","media_type","title","chat_id","state","last_notified_state","announced_stalled"}
missing=need-set(cols)
if missing:
    sys.exit(1)
sys.exit(0)
PY
    then
        pass "media_requests schema OK"
    else
        fail "media_requests schema incomplete"
    fi
else
    note "DB not yet created (service not started) — OK"
fi

# S8 Hermes reachability
echo
echo "--- S8: Hermes loopback (no secret printed) ---"
code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:8642/health 2>/dev/null || echo 000)
[ "$code" = "200" ] && pass "Hermes /health -> 200" || note "Hermes /health -> $code (may be down)"

# S9 journal scan (current run only)
echo
echo "--- S9: journal error scan (this run) ---"
if systemctl is-active --quiet media-assistant 2>/dev/null; then
    ERRS=$(journalctl -u media-assistant -b --no-pager 2>/dev/null | grep -iE 'error|traceback|exception' | wc -l)
    if [ "$ERRS" -eq 0 ]; then
        pass "media-assistant journal clean (this boot)"
    else
        note "media-assistant journal: $ERRS error-signature line(s) (this boot)"
    fi
else
    note "media-assistant not active — skipping journal scan"
fi

# S10 normalizer sync log
echo
echo "--- S10: normalizer sync log ---"
if [ -r "$RUN_DIR/media-normalize.log" ]; then
    N=$(wc -l < "$RUN_DIR/media-normalize.log")
    pass "synced normalize log present ($N lines)"
else
    note "synced normalize log not yet present (timer may not have run)"
fi

echo
echo "=== Phase 6 diag: VERIFY_FAILS=$FAILS ==="
[ "$FAILS" -eq 0 ] || exit 1
exit 0
