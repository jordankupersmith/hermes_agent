#!/usr/bin/env bash
#
# Phase 7 guardrail test — OFFLINE, NON-PRIVILEGED, STANDALONE.
#
#   bash phase7_guardrail_test.sh
#
# No VM, no container, no network, no secret value is read or printed. Gates:
#   G0   phase7 scripts exist + bash -n clean
#   G1   phase3/4/5/6 scripts exist + bash -n clean
#   G2   phase3/4/5/6 guardrails each print VERIFY_FAILS=0 (sub-invoked)
#   G3   every tests/test_*.py passes
#   G4   phase7_diag.sh carries the S1–S11 check markers
#   G5   phase7_apply.sh carries the V1–V10 verification markers
#   G6   phase5_compose.yaml: no top-level or named volumes; every mapping is /data bind
#   G7   media_assistant.py: zero hardcoded 192.168.122.10
#   G8   *.env.example files exist (>=3) and each carries >=3 KEY= lines
#   G9   OPERATIONS.md exists with the eight required "# " sections
#   G10  phase7_diag.sh S10 migration-audit markers present
#   G11  split-host portability: no named volume, no hardcoded VM IP
#   G12  public-repo secret scan: no secret-shaped file tracked, no key material in tracked text
#   G13  phase7_diag.sh S11 counters: no "|| echo 0" double-zero idiom, "| head -n1" guard present
#   G14  fix 91: radarr_admin.sh --language mode + phase7_diag.sh "fix 91" language-policy audit
#   G15  item 2: media_remove.sh plan gate, fingerprint before writes, no bare rm, API-only deletes;
#        jellyfin_admin.sh --remove-item plan-by-default
#
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# REPO_DIR — the working tree that holds phase5_apply.sh, phase5_compose.yaml,
# media_assistant.py, OPERATIONS.md and tests/.
# The canonical root-owned copy of this guardrail lives under
# /usr/local/sbin/phase7, so ITS SCRIPT_DIR is NOT the repository: without
# this resolution G0/G1/G3/G6/G8/G9/G12 would look in the wrong directory.
#   1. PHASE7_REPO_DIR (exported by phase7_apply.sh) wins, if it is a repo
#   2. else the script's own directory, if it holds phase5_apply.sh
#   3. else the canonical working-tree path
if [ -n "${PHASE7_REPO_DIR:-}" ] && [ -f "$PHASE7_REPO_DIR/phase5_apply.sh" ]; then
    REPO_DIR="$PHASE7_REPO_DIR"
elif [ -f "$SCRIPT_DIR/phase5_apply.sh" ]; then
    REPO_DIR="$SCRIPT_DIR"
else
    REPO_DIR=/home/jordan/Documents/SystemBuild
fi
cd "$REPO_DIR" || { echo "FATAL: cannot cd to REPO_DIR=$REPO_DIR" >&2; exit 1; }

OUTDIR="${OUTDIR:-/tmp/opencode}"
mkdir -p "$OUTDIR"

FAILS=0
pass() { echo "  [PASS] $*"; }
fail() { echo "  [FAIL] $*"; FAILS=$((FAILS + 1)); }
note() { echo "  [note] $*"; }

P7_SCRIPTS=(phase7_apply.sh phase7_diag.sh phase7_step1_install.sh)
PRIOR_SCRIPTS=(
    phase3_apply.sh phase3_diag.sh phase3_guardrail_test.sh
    phase4_apply.sh phase4_diag.sh phase4_guardrail_test.sh
    phase5_apply.sh phase5_diag.sh phase5_guardrail_test.sh phase5_step1_install.sh
    phase6_apply.sh phase6_diag.sh phase6_guardrail_test.sh phase6_step1_install.sh
)
OPS_REQUIRED_HEADINGS=8

echo "=== Phase 7 guardrail test (static + offline) ==="

# G0 phase7 artifacts exist and parse
for f in "${P7_SCRIPTS[@]}"; do
    if [ ! -f "$f" ]; then
        fail "G0 $f missing"
    elif bash -n "$f" 2>/dev/null; then
        pass "G0 $f exists, bash -n OK"
    else
        fail "G0 $f bash -n FAILED"
    fi
done

# G1 phase3/4/5/6 artifacts exist and parse
g1_bad=""
for f in "${PRIOR_SCRIPTS[@]}"; do
    if [ ! -f "$f" ]; then
        g1_bad="$g1_bad $f(missing)"
    elif ! bash -n "$f" 2>/dev/null; then
        g1_bad="$g1_bad $f(bash -n)"
    fi
done
if [ -z "$g1_bad" ]; then
    pass "G1 ${#PRIOR_SCRIPTS[@]} phase3/4/5/6 scripts exist, bash -n OK"
else
    fail "G1 prior-phase artifacts:$g1_bad"
fi

# G2 sub-invoke the prior-phase guardrails and parse their footer
for g in phase3_guardrail_test.sh phase4_guardrail_test.sh phase5_guardrail_test.sh phase6_guardrail_test.sh; do
    out="$OUTDIR/p7g2_${g%.sh}.out"
    if [ ! -f "$g" ]; then
        fail "G2 $g missing"
        continue
    fi
    bash "$g" >"$out" 2>&1
    rc=$?
    footer=$(grep -o 'VERIFY_FAILS=[0-9]*' "$out" | tail -n 1)
    if [ "$footer" = "VERIFY_FAILS=0" ]; then
        pass "G2 $g -> $footer (rc=$rc)"
    else
        fail "G2 $g -> ${footer:-no VERIFY_FAILS footer} (rc=$rc, log $out)"
    fi
done

# G3 every offline Python suite passes
shopt -s nullglob
suites=(tests/test_*.py)
shopt -u nullglob
if [ "${#suites[@]}" -eq 0 ]; then
    fail "G3 no tests/test_*.py suites found"
fi
for t in "${suites[@]}"; do
    out="$OUTDIR/p7g3_$(basename "$t" .py).out"
    if timeout 300 python3 "$t" >"$out" 2>&1; then
        pass "G3 $t passes"
    else
        fail "G3 $t FAILED (log $out)"
        tail -n 5 "$out" | sed 's/^/          /'
    fi
done

# G4 phase7_diag.sh S1–S11 markers
missing=""
for n in $(seq 1 11); do
    grep -qE "^#[[:space:]]+S${n}[[:space:]]" phase7_diag.sh 2>/dev/null || missing="$missing S$n"
done
[ -z "$missing" ] && pass "G4 phase7_diag.sh carries S1–S11" \
                  || fail "G4 phase7_diag.sh missing markers:$missing"

# G5 phase7_apply.sh V1–V10 markers
missing=""
for n in $(seq 1 10); do
    grep -qE "^#[[:space:]]+V${n}[[:space:]]" phase7_apply.sh 2>/dev/null || missing="$missing V$n"
done
[ -z "$missing" ] && pass "G5 phase7_apply.sh carries V1–V10" \
                  || fail "G5 phase7_apply.sh missing markers:$missing"

# G6 compose volumes are /data bind mounts only (structural parse)
COMPOSE=phase5_compose.yaml
if [ ! -f "$COMPOSE" ]; then
    fail "G6 $COMPOSE missing"
elif python3 - "$COMPOSE" <<'PY'
import re
import sys

bad = []
checked = 0
in_vol = False
vol_indent = 0
for raw in open(sys.argv[1], encoding="utf-8"):
    s = raw.rstrip()
    if not s.strip() or s.lstrip().startswith("#"):
        continue
    indent = len(s) - len(s.lstrip())
    if re.match(r"^volumes:\s*$", s):
        bad.append("top-level volumes block (named volumes are forbidden)")
        continue
    if re.match(r"^\s*volumes:\s*$", s):
        in_vol, vol_indent = True, indent
        continue
    if not in_vol:
        continue
    if indent <= vol_indent:
        in_vol = False
        continue
    m = re.match(r"^\s*-\s*['\"]?([^'\":]+)", s)
    if not m:
        continue
    checked += 1
    src = m.group(1).strip()
    if not (src == "/data" or src.startswith("/data/")):
        bad.append(s.strip())
for b in bad:
    print("BAD: " + b)
print("volume mappings checked: %d" % checked)
sys.exit(1 if bad or checked == 0 else 0)
PY
then
    pass "G6 $COMPOSE: every volume mapping is a /data bind mount"
else
    fail "G6 $COMPOSE volume check FAILED"
fi

# G7 no hardcoded VM address in the assistant daemon
n=$(grep -cF '192.168.122.10' media_assistant.py 2>/dev/null || true)
if [ "${n:-1}" -eq 0 ]; then
    pass "G7 media_assistant.py: 0 hardcoded 192.168.122.10"
else
    fail "G7 media_assistant.py: $n hardcoded 192.168.122.10 reference(s)"
fi

# G8 env templates
mapfile -t envex < <(find . -path ./.git -prune -o -name '*.env.example' -type f -print | sort)
if [ "${#envex[@]}" -lt 3 ]; then
    fail "G8 expected >=3 *.env.example files, found ${#envex[@]}"
else
    g8_bad=""
    for ex in "${envex[@]}"; do
        keys=$(grep -cE '^[A-Z][A-Z0-9_]*=' "$ex" 2>/dev/null || true)
        [ "${keys:-0}" -ge 3 ] || g8_bad="$g8_bad $ex($keys)"
    done
    if [ -z "$g8_bad" ]; then
        pass "G8 ${#envex[@]} *.env.example files, each with >=3 KEY= lines"
    else
        fail "G8 env templates with <3 KEY= lines:$g8_bad"
    fi
fi

# G9 OPERATIONS.md section headings
if [ ! -f OPERATIONS.md ]; then
    fail "G9 OPERATIONS.md missing"
else
    heads=$(grep -cE '^#{1,2} ' OPERATIONS.md || true)
    if [ "${heads:-0}" -ge "$OPS_REQUIRED_HEADINGS" ]; then
        pass "G9 OPERATIONS.md has $heads '# ' headings (need $OPS_REQUIRED_HEADINGS)"
    else
        fail "G9 OPERATIONS.md has ${heads:-0} '# ' headings, need $OPS_REQUIRED_HEADINGS"
    fi
fi

# G10 S10 split-host migration audit markers
g10_missing=""
for m in "Split-Host" "out-of-/data" "single ext4 mount" "MEDIA_HOST"; do
    grep -qF -- "$m" phase7_diag.sh 2>/dev/null || g10_missing="$g10_missing [$m]"
done
[ -z "$g10_missing" ] && pass "G10 S10 migration audit markers present" \
                      || fail "G10 S10 markers missing:$g10_missing"

# G11 split-host portability
named=$(grep -cE '^[[:space:]]*-[[:space:]]*[A-Za-z0-9][A-Za-z0-9_.-]*:/' "$COMPOSE" 2>/dev/null || true)
top=$(grep -cE '^volumes:' "$COMPOSE" 2>/dev/null || true)
if [ "${named:-1}" -eq 0 ] && [ "${top:-1}" -eq 0 ]; then
    pass "G11 $COMPOSE: no named volume"
else
    fail "G11 $COMPOSE: named-volume entries=$named top-level volumes=$top"
fi
n=$(grep -cF '192.168.122.10' media_assistant.py 2>/dev/null || true)
if [ "${n:-1}" -eq 0 ]; then
    pass "G11 media_assistant.py: 0 hardcoded 192.168.122.10"
else
    fail "G11 media_assistant.py: $n hardcoded 192.168.122.10 reference(s)"
fi

# G12 public-repo secret scan (names and content; never prints matched values)
# NOTE: root runs this script but the repo is owned by jordan, so git would
# abort with 'fatal: detected dubious ownership' — every git call therefore
# carries -c safe.directory=<repo>.
GIT_SAFE=(-c "safe.directory=$PWD")
if ! git "${GIT_SAFE[@]}" rev-parse --git-dir >/dev/null 2>&1; then
    fail "G12 not a git repository"
else
    bad_names=""
    while IFS= read -r -d '' f; do
        case "$(basename "$f")" in
            *.env|*.key|*.pem|*.out|*.log|id_ed25519*|known_hosts|qbt_webui_password)
                bad_names="$bad_names $f" ;;
        esac
    done < <(git "${GIT_SAFE[@]}" ls-files -z)
    if [ -z "$bad_names" ]; then
        pass "G12 no secret-shaped file is tracked"
    else
        fail "G12 secret-shaped tracked files:$bad_names"
    fi

    leaks=""
    # The one literal that matches its own definition (and the OPERATIONS.md
    # prose that documents it): defined once, marked, and exempted per line.
    BYTEARRAY_PAT='@ByteArray'  # secret-scan:ok
    for pat in \
        '(^|[^A-Za-z0-9_])sk-[A-Za-z0-9_-]{20,}' \
        '(^|[^0-9])[0-9]{8,10}:[A-Za-z0-9_-]{35}' \
        'WIREGUARD_PRIVATE_KEY=[A-Za-z0-9+/]{40,}={0,2}' \
        'BEGIN [A-Z ]*PRIVATE KEY' \
        "$BYTEARRAY_PAT"; do
        hit=$(git "${GIT_SAFE[@]}" grep -IlE -e "$pat" -- . 2>/dev/null || true)
        [ -z "$hit" ] && continue
        # Only the byte-array pattern can be exempted, and only one line at a
        # time, because it is the single rule that matches its own definition
        # and the OPERATIONS.md text documenting it. Every other pattern has no
        # exemption: a line carrying "secret-scan:ok" next to an sk- token or a
        # PEM header still fails. The exemption is per line, never per file.
        allow=0
        [ "$pat" = "$BYTEARRAY_PAT" ] && allow=1
        hit=$(printf '%s\n' "$hit" | PAT="$pat" ALLOW="$allow" python3 -c '
import os, re, sys
pat = os.environ["PAT"]
allow = os.environ["ALLOW"] == "1"
for f in sys.stdin.read().split():
    try:
        lines = open(f, encoding="utf-8", errors="replace").read().splitlines()
    except Exception:
        print(f); continue
    for l in lines:
        if not re.search(pat, l):
            continue
        if allow and "secret-scan:ok" in l:
            continue
        print(f); break
')
        [ -n "$hit" ] && leaks="$leaks [$pat: $(echo "$hit" | tr '\n' ' ')]"
    done
    if [ -z "$leaks" ]; then
        pass "G12 no high-entropy secret pattern in tracked text"
    else
        fail "G12 high-entropy pattern in tracked files:$leaks"
    fi
fi

# G13 fix 90 — the S11 counters must not use the double-zero idiom.
# "X=$(grep -c ... || echo 0)" is a bug: when grep matches nothing it PRINTS
# "0" and exits 1, so the fallback appends a SECOND "0" and X becomes the
# two-line string "0\n0" — every "[ $X -ge 1 ]" then aborts with
# "[: 0\n0: integer expected" (the verdict stays right, the script is noisy).
# The safe idiom is "... | head -n1 || true": the count is taken from the
# FIRST output line and a failing grep cannot inject a second value.
# Static and offline only: this gate reads two files, runs no live command
# and never touches a secret.
G13_DIAG=phase7_diag.sh
if [ ! -f "$G13_DIAG" ]; then
    fail "G13 $G13_DIAG missing"
else
    g13_bad=""
    if grep -qF '|| echo 0' "$G13_DIAG" 2>/dev/null; then
        g13_bad="$g13_bad [double-zero-idiom]"
    fi
    # S11 region = from the LAST S11 marker line to EOF (S11 is the final
    # section of phase7_diag.sh).  Comment lines are excluded so that the
    # explanatory "# fix 90" comments cannot satisfy the guard on their own.
    g13_s11_start=$(grep -nE '^#[[:space:]]+S11[[:space:]]' "$G13_DIAG" 2>/dev/null | tail -n1 | cut -d: -f1)
    g13_s11_start="${g13_s11_start:-1}"
    g13_heads=$(awk -v s="$g13_s11_start" 'NR>=s' "$G13_DIAG" \
        | grep -v '^[[:space:]]*#' | grep -c 'head -n1' || true)
    g13_heads="${g13_heads:-0}"
    if [ "$g13_heads" -lt 2 ]; then
        g13_bad="$g13_bad [no-head-guard]"
    fi
    if [ -z "$g13_bad" ]; then
        pass "G13 S11 counters are double-zero-safe (no '|| echo 0' idiom, $g13_heads 'head -n1' guard(s) in the S11 region)"
    else
        fail "G13 phase7_diag.sh S11 counter idiom:$g13_bad"
    fi
fi

# G14 fix 91 — the quality-profile LANGUAGE policy.
# A Radarr quality profile's language spec compares the RELEASE TITLE's
# language against the pinned value, not the film's originalLanguage, so a
# profile pinned to a positive id (English=1) rejects every Spanish release
# and a Spanish film becomes permanently undownloadable. Only "Original" (-2)
# is correct: it judges each release against the movie's own
# originalLanguage. "Any" (-1) is also wrong — it stops the language check
# entirely and lets a dub win.
# This gate is static and offline: it reads two files and greps them. It
# asserts the fix is PRESENT in both the admin tool and the diagnostic, so a
# later edit cannot silently drop the language handling.
G14_ADMIN=radarr_admin.sh
G14_DIAG=phase7_diag.sh
if [ ! -f "$G14_ADMIN" ]; then
    fail "G14 $G14_ADMIN missing"
elif [ ! -f "$G14_DIAG" ]; then
    fail "G14 $G14_DIAG missing"
else
    g14_bad=""
    # the admin tool must expose --language and map it to Original (-2)
    grep -qE -- '--language\)' "$G14_ADMIN" 2>/dev/null \
        || g14_bad="$g14_bad [no---language-option]"
    grep -qE -- '\-2, *"Original"' "$G14_ADMIN" 2>/dev/null \
        || g14_bad="$g14_bad [no--2-Original-mapping]"
    grep -qE -- '\-1, *"Any"' "$G14_ADMIN" 2>/dev/null \
        || g14_bad="$g14_bad [no--1-Any-mapping]"
    grep -qF -- 'MODE == "language"' "$G14_ADMIN" 2>/dev/null \
        || g14_bad="$g14_bad [no-language-mode]"
    # the diagnostic must carry the marker and the evidence token.
    # The patterns are deliberately TIGHT: "fix 91" alone also matches the
    # pass message, and "radarr-lang" is a substring of "radarr-language",
    # so both would survive a broken diagnostic.
    grep -qF -- '# fix 91 —' "$G14_DIAG" 2>/dev/null \
        || g14_bad="$g14_bad [no-fix-91-marker]"
    grep -qE -- '\|radarr-lang\|' "$G14_DIAG" 2>/dev/null \
        || g14_bad="$g14_bad [no-radarr-lang-token]"
    if [ -z "$g14_bad" ]; then
        pass "G14 radarr_admin.sh --language + phase7_diag.sh fix 91 language-policy audit present"
    else
        fail "G14 fix 91 language policy:$g14_bad"
    fi
fi

# G15 — item 2 media_remove.sh and jellyfin_admin.sh --remove-item: plan by
# default; --apply only through the confirmation gate; a changed fingerprint
# refuses before the first write; no bare rm of a library file; every deletion
# goes through the Radarr, qBittorrent or Jellyfin API. Static and offline: it
# reads two scripts and runs neither of them.
G15_RM=media_remove.sh
G15_JF=jellyfin_admin.sh
if [ ! -f "$G15_RM" ]; then
    fail "G15 $G15_RM missing"
elif [ ! -f "$G15_JF" ]; then
    fail "G15 $G15_JF missing"
else
    g15_bad=""
    # code lines only: comments and blank lines are not evidence
    g15_code=$(grep -vE '^[[:space:]]*(#|$)' "$G15_RM")
    g15_jf=$(sed -n '/^if act == "--remove-item":/,/^if act == "--scan":/p' "$G15_JF")

    # plan is the default; --apply is the only way to write
    grep -qE '^APPLY=0$' "$G15_RM" || g15_bad="$g15_bad [APPLY-not-0-by-default]"
    grep -qE -- '--apply\) APPLY=1 ;;' "$G15_RM" || g15_bad="$g15_bad [no---apply-sets-APPLY]"
    grep -qE -- '--yes\) YES=1 ;;' "$G15_RM" || g15_bad="$g15_bad [no---yes-parse]"
    grep -qF -- 'PLAN_FP="$2"; shift ;;' "$G15_RM" || g15_bad="$g15_bad [no---plan-parse]"

    # confirmation gate: non-interactive needs BOTH --yes and --plan; interactive
    # needs the literal word yes
    grep -qF -- 'if APPLY and not sys.stdin.isatty() and not (YES and GIVEN_FP):' "$G15_RM" \
        || g15_bad="$g15_bad [no-yes+plan-gate]"
    grep -qF -- 'if not YES:' "$G15_RM" && grep -qF -- 'if answer != "yes":' "$G15_RM" \
        || g15_bad="$g15_bad [no-literal-yes-prompt]"

    # a changed fingerprint refuses before the first write
    grep -qF -- 'if GIVEN_FP and GIVEN_FP != fingerprint:' "$G15_RM" \
        || g15_bad="$g15_bad [no-fingerprint-refusal]"
    fp_calc=$(grep -nF -- 'fingerprint = hashlib.sha256(' "$G15_RM" | head -n1 | cut -d: -f1)
    fp_gate=$(grep -nF -- 'if GIVEN_FP and GIVEN_FP != fingerprint:' "$G15_RM" | head -n1 | cut -d: -f1)
    confirm=$(grep -nF -- 'if not YES:' "$G15_RM" | head -n1 | cut -d: -f1)
    apply1=$(grep -nF -- '== apply 1/5' "$G15_RM" | head -n1 | cut -d: -f1)
    first_mut=$(grep -nE -- '"(DELETE|PUT|POST)"|ALTER TABLE|UPDATE media_requests|qbt\.stop\(torrent_hash\)' "$G15_RM" \
        | grep -vE '^[0-9]+:[[:space:]]*#' | head -n1 | cut -d: -f1)
    order_ok=0
    if [ -n "$fp_calc" ] && [ -n "$fp_gate" ] && [ -n "$confirm" ] && [ -n "$apply1" ] \
       && [ "$fp_calc" -lt "$fp_gate" ] && [ "$fp_gate" -lt "$apply1" ] \
       && [ "$confirm" -lt "$apply1" ]; then
        order_ok=1
    fi
    [ "$order_ok" -eq 1 ] || g15_bad="$g15_bad [fingerprint-or-confirm-not-before-apply]"
    mut_ok=0
    if [ -n "$first_mut" ] && [ -n "$fp_gate" ] && [ "$first_mut" -gt "$fp_gate" ]; then
        mut_ok=1
    fi
    [ "$mut_ok" -eq 1 ] || g15_bad="$g15_bad [write-call-before-fingerprint-gate]"

    # no bare rm of a library file: no shell rm (command word or argv literal),
    # no Python file removal. The widened rm pattern also catches "rm" argv items
    # that tests/test_media_remove.py §9 would miss.
    if grep -qE '(^|[^[:alnum:]_])rm([^[:alnum:]_]|$)' <<<"$g15_code"; then
        g15_bad="$g15_bad [bare-rm]"
    fi
    if grep -qE 'os\.(remove|unlink|rmdir)|shutil\.rmtree|rmtree|\.unlink\(' <<<"$g15_code"; then
        g15_bad="$g15_bad [python-file-removal]"
    fi

    # every deletion goes through an owner API
    q=$(grep -F -A1 -- '/api/v3/movie/%s?deleteFiles=true&addImportExclusion=true' "$G15_RM")
    grep -qF -- '"DELETE")' <<<"$q" || g15_bad="$g15_bad [no-radarr-whole-entry-DELETE]"
    grep -qF -- 'rd_call("/api/v3/moviefile/%s" % file_id, "DELETE")' "$G15_RM" \
        || g15_bad="$g15_bad [no-radarr-moviefile-DELETE]"
    q=$(grep -F -A1 -- '/api/v3/queue/%s?removeFromClient=false&blocklist=false' "$G15_RM")
    grep -qF -- '"DELETE")' <<<"$q" || g15_bad="$g15_bad [no-radarr-queue-DELETE]"
    grep -qF -- '["bash", QBT_ADMIN, "--remove-torrent", torrent["name"], "--yes"]' "$G15_RM" \
        || g15_bad="$g15_bad [no-qbt_admin---remove-torrent]"
    grep -qF -- '["bash", JF_ADMIN, "--remove-item", title, "--apply"]' "$G15_RM" \
        || g15_bad="$g15_bad [no-jellyfin---remove-item-apply]"

    # jellyfin_admin.sh --remove-item: plan unless --apply, which only the
    # remove-item action may use
    grep -qF -- '--server-name|--remove-item)' "$G15_JF" || g15_bad="$g15_bad [no-remove-item-parse]"
    grep -qE '^APPLY=0$' "$G15_JF" || g15_bad="$g15_bad [jf-APPLY-not-0-by-default]"
    grep -qE -- '--apply\) APPLY=1 ;;' "$G15_JF" || g15_bad="$g15_bad [jf-no---apply-sets-APPLY]"
    grep -qF -- 'if [ "$APPLY" -eq 1 ] && [ "$ACTION" != "--remove-item" ]; then' "$G15_JF" \
        || g15_bad="$g15_bad [jf---apply-not-limited-to-remove-item]"
    grep -qF -- '"/Items/" + urllib.parse.quote(item_id, safe=""),' <<<"$g15_jf" \
        || g15_bad="$g15_bad [no-jellyfin-DELETE-target]"
    grep -qF -- 'token, "DELETE")' <<<"$g15_jf" || g15_bad="$g15_bad [no-jellyfin-DELETE]"
    jp=$(grep -nF -- 'if not apply_delete:' <<<"$g15_jf" | head -n1 | cut -d: -f1)
    jd=$(grep -nF -- 'token, "DELETE")' <<<"$g15_jf" | head -n1 | cut -d: -f1)
    jf_ok=0
    if [ -n "$jp" ] && [ -n "$jd" ] && [ "$jp" -lt "$jd" ]; then
        jf_ok=1
    fi
    [ "$jf_ok" -eq 1 ] || g15_bad="$g15_bad [jf-DELETE-not-behind-plan-gate]"
    if grep -qE '(^|[^[:alnum:]_])rm([^[:alnum:]_]|$)|os\.(remove|unlink)|rmtree' <<<"$g15_jf"; then
        g15_bad="$g15_bad [jf-remove-item-rm]"
    fi

    if [ -z "$g15_bad" ]; then
        pass "G15 media_remove.sh is plan-by-default with the yes+plan / literal-yes gate, refuses a changed fingerprint before any write, has no bare rm, deletes only via APIs; jellyfin_admin.sh --remove-item is plan-by-default"
    else
        fail "G15 media removal safety:$g15_bad"
    fi
fi

echo
echo "=== Phase 7 guardrail: VERIFY_FAILS=$FAILS ==="
[ "$FAILS" -eq 0 ] || exit 1
exit 0
