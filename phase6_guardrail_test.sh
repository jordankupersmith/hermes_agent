#!/usr/bin/env bash
#
# Phase 6 guardrail test — NON-PRIVILEGED, STANDALONE, OFFLINE.
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DAEMON="$SCRIPT_DIR/media_assistant.py"
APPLY="$SCRIPT_DIR/phase6_apply.sh"
DIAG="$SCRIPT_DIR/phase6_diag.sh"

FAILS=0
pass() { echo "  [PASS] $*"; }
fail() { echo "  [FAIL] $*"; FAILS=$((FAILS + 1)); }
note() { echo "  [note] $*"; }

echo "=== Phase 6 guardrail test (static, offline) ==="

# G0 artifacts exist
for f in "$DAEMON" "$APPLY" "$DIAG"; do
    [ -f "$f" ] && pass "G0 $(basename $f) exists" || fail "G0 $(basename $f) missing"
done
[ -f "$SCRIPT_DIR/tests/test_media_assistant.py" ] && pass "G0 tests/test_media_assistant.py exists" || fail "G0 tests/test_media_assistant.py missing"

# G1 python syntax
python3 -m py_compile "$DAEMON" 2>/dev/null && pass "G1 daemon py_compile OK" || fail "G1 daemon py_compile FAILED"

# G2 stdlib only (no import of third-party)
if grep -nE '^(import|from) (requests|aiohttp|telebot|python-telegram-bot|sqlalchemy|pydantic)' "$DAEMON" >/dev/null 2>&1; then
    fail "G2 daemon imports third-party module"
else
    pass "G2 daemon uses stdlib only"
fi

# G3 no hardcoded secrets
if grep -qE 'TELEGRAM_BOT_TOKEN=[A-Za-z0-9]{10,}' "$DAEMON" "$APPLY" 2>/dev/null; then
    fail "G3 hardcoded token found"
else
    pass "G3 no hardcoded secrets"
fi

# G4 allowlist gate present
grep -q 'TELEGRAM_ALLOWED_IDS' "$DAEMON" && pass "G4 allowlist referenced" || fail "G4 allowlist missing"

# G5 beam-free primary + fallback
grep -q 'beam-free' "$DAEMON" && pass "G5 beam-free referenced" || fail "G5 beam-free missing"
grep -q 'glm-5.3-flash' "$DAEMON" && pass "G5 fallback glm-5.3-flash referenced" || fail "G5 fallback missing"

# G6 state machine states
for s in requested found downloading stalled preparing ready expired; do
    grep -q "\"$s\"" "$DAEMON" && pass "G6 state '$s' present" || fail "G6 state '$s' missing"
done

# G7 two-sample downloading gate
grep -q 'dlspeed' "$DAEMON" && grep -q 'last_progress_at' "$DAEMON" && \
    pass "G7 download gate present" || fail "G7 download gate missing"

# G8 anti-spam flags
for f in announced_found announced_downloading announced_stalled announced_preparing announced_ready timeout_6h_sent timeout_48h_sent last_notified_state; do
    grep -q "$f" "$DAEMON" && pass "G8 flag '$f' present" || fail "G8 flag '$f' missing"
done

# G9 no LAN port binding in daemon (no listen/socket)
if grep -qE 'HTTPServer|ThreadingHTTPServer|bind\(' "$DAEMON"; then
    fail "G9 daemon must not bind any port"
else
    pass "G9 daemon binds no port"
fi

# G10 bash syntax
for s in "$APPLY" "$DIAG"; do
    bash -n "$s" && pass "G10 $(basename $s) syntax OK" || fail "G10 $(basename $s) syntax FAIL"
done

# G11 env line-shape lint present in apply
grep -q 'line-shape' "$APPLY" && pass "G11 env lint present" || fail "G11 env lint missing"

# G12 mediabot user in service
if grep -q 'User=mediabot' "$APPLY"; then pass "G12 mediabot user in apply"; else fail "G12 mediabot missing"; fi

# G13 offline tests pass
if python3 "$SCRIPT_DIR/tests/test_media_assistant.py" >/tmp/opencode/p6test.out 2>&1; then
    pass "G13 offline tests pass (VERIFY_FAILS=0)"
else
    fail "G13 offline tests FAILED"
    tail -20 /tmp/opencode/p6test.out
fi

echo
echo "=== Phase 6 guardrail: VERIFY_FAILS=$FAILS ==="
[ "$FAILS" -eq 0 ] || exit 1
exit 0
