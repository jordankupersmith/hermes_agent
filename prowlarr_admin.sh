#!/usr/bin/env bash
#
# Prowlarr: add one more working public indexer and push it to Radarr (item 3).
#
# Why: coverage was only The Pirate Bay + YTS, and a brand-new 2026 Spanish
# title returned 0 releases from that pair. Prowlarr already reaches the
# internet from inside media-vm, so this needs NO port, VPN or firewall change
# and NO proxy: one definition from /api/v1/indexer/schema, tested with
# Prowlarr's own temporary-test endpoint, then POSTed and synced to Radarr.
#
#   sudo bash prowlarr_admin.sh                     # status (read-only)
#   sudo bash prowlarr_admin.sh --candidates        # public definitions in the schema (read-only)
#   sudo bash prowlarr_admin.sh --test Knaben       # temporary test, NEVER saved
#   sudo bash prowlarr_admin.sh --add Knaben        # show the plan, write nothing
#   sudo bash prowlarr_admin.sh --add Knaben --apply
#   sudo bash prowlarr_admin.sh --sync              # POST ApplicationIndexerSync
#   bash prowlarr_admin.sh --help                   # works without root (prints nothing sensitive)
#
# What it WILL touch (only with --apply):
#   - POST one new indexer to /api/v1/indexer (base URL from the definition's
#     own indexerUrls, or --url), appProfileId=1, priority=25, enable=true;
#   - write a 0600 backup of the pre-change indexer JSON to /var/backups/phase5;
#   - POST one ApplicationIndexerSync command so Radarr picks it up.
# What it will NOT touch:
#   - the two existing indexers, any application, download client or proxy;
#   - VPN, firewall, ports, compose — nothing below the API;
#   - nothing is deleted, no release is grabbed, no secret is echoed. The API
#     key is read from $ENVF and passed to the helper process in its
#     environment, never in argv and never printed.
#
# Key sourcing: PROWLARR_API_KEY in $ENVF (what phase5_apply writes, what
# phase5_diag S10 asserts). If the .env is missing or not readable, the key is
# harvested read-only from the VM's /data/config/prowlarr/config.xml through a
# 0600 /tmp copy that is deleted immediately — the value still never lands in
# output; a note on stderr says where it came from.
set -uo pipefail

usage() {
    cat >&2 <<'USAGE'
usage: sudo bash prowlarr_admin.sh [--status]
       sudo bash prowlarr_admin.sh --candidates
       sudo bash prowlarr_admin.sh --test <definition> [--url <base>]
       sudo bash prowlarr_admin.sh --add <definition> [--url <base>] [--apply]
       sudo bash prowlarr_admin.sh --sync
       bash prowlarr_admin.sh --help

  --apply       write. Without it every command only prints the plan.
  --test        build a TEMPORARY indexer instance from the schema and run it
                through Prowlarr's test endpoint: reports pass/fail and the
                error. Nothing is saved, ever, in this mode.
  --add         plan shows the base URL, appProfileId=1, priority=25 and
                enable=true; --apply POSTs it, backs up the pre-change indexer
                JSON (0600), reads the result back, then triggers
                ApplicationIndexerSync so Radarr receives it.
  --url         base URL override; default is the definition's first
                indexerUrls entry.
  --candidates  public definitions from GET /api/v1/indexer/schema that carry
                no FlareSolverr field (best effort: the schema does not say
                "Cloudflare"), plus public ones that DO carry one, flagged.
  --sync        POST /api/v1/command {"name":"ApplicationIndexerSync"}.
USAGE
}

# --help exits 0 without root: it prints no secret and no state, so it is not
# a privileged operation. Everything else is root-only, like radarr_admin.sh.
if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
    usage
    exit 0
fi

if [ "$(id -u)" -ne 0 ]; then
    echo "must run as root: sudo bash $0" >&2
    exit 1
fi

ENVF="${ENVF:-/opt/media-assistant/.env}"
KEY="$(grep -m1 '^PROWLARR_API_KEY=' "$ENVF" 2>/dev/null | cut -d= -f2-)"
BASE="${BASE:-http://192.168.122.10:9696}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/phase5}"
SSH_KEY="${SSH_KEY:-/etc/media-vm/deploy_ed25519}"
SSH_TARGET="${SSH_TARGET:-jordan@192.168.122.10}"

if [ -z "${KEY:-}" ]; then
    # Read-only harvest from the VM config: copy to a 0600 /tmp file, parse the
    # single <ApiKey> line, delete the copy — inside the one SSH command, so the
    # value never appears in a listing or in this process's argv.
    KEY="$(ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes \
        -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 "$SSH_TARGET" \
        'sudo cp /data/config/prowlarr/config.xml /tmp/prowlarr_admin_key.xml \
           && sudo chmod 600 /tmp/prowlarr_admin_key.xml \
           && sudo grep -oPm1 "(?<=<ApiKey>)[^<]+" /tmp/prowlarr_admin_key.xml; \
              rc=$?; sudo rm -f /tmp/prowlarr_admin_key.xml; exit $rc' 2>/dev/null)" || true
    if [ -n "${KEY:-}" ]; then
        echo "note: PROWLARR_API_KEY harvested from the VM config.xml (temporary /tmp copy, deleted); add it to $ENVF for a static config" >&2
    fi
fi

MODE=status
APPLY=0
DEF=""
URLWANT="${URLWANT:-}"

while [ $# -gt 0 ]; do
    case "$1" in
        --status)     MODE=status ;;
        --candidates) MODE=candidates ;;
        --sync)       MODE=sync ;;
        --apply)      APPLY=1 ;;
        --dry-run)    APPLY=0 ;;
        --test)       [ $# -ge 2 ] || { echo "--test needs a definition" >&2; usage; exit 2; }
                      MODE=test; DEF="${2:-}"; shift ;;
        --add)        [ $# -ge 2 ] || { echo "--add needs a definition" >&2; usage; exit 2; }
                      MODE=add; DEF="${2:-}"; shift ;;
        --url)        URLWANT="${2:?--url needs a value}"; shift ;;
        -h|--help)    usage; exit 0 ;;
        *) echo "unknown argument: $1" >&2; usage; exit 2 ;;
    esac
    shift
done

if [ -z "${KEY:-}" ]; then
    echo "no PROWLARR_API_KEY in $ENVF and the VM config was unreachable — re-run phase5_apply.sh first" >&2
    exit 1
fi

MODE="$MODE" APPLY="$APPLY" DEF="$DEF" URLWANT="$URLWANT" BACKUP_DIR="$BACKUP_DIR" \
BASE="$BASE" KEY="$KEY" python3 - <<'PY'
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ["BASE"].rstrip("/")
KEY = os.environ["KEY"]
MODE = os.environ.get("MODE", "status")
APPLY = os.environ.get("APPLY") == "1"
DEF = os.environ.get("DEF", "")
URLWANT = os.environ.get("URLWANT", "")
BACKUP_DIR = os.environ.get("BACKUP_DIR", "/var/backups/phase5")


def die(msg, code=1):
    print("FAIL: %s" % msg, file=sys.stderr)
    sys.exit(code)


def call(path, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"X-Api-Key": KEY, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except Exception:                                    # noqa: BLE001
            parsed = raw[:500]
        return e.code, parsed
    except Exception as e:                                   # noqa: BLE001
        die("cannot reach Prowlarr at %s: %r" % (BASE, e), 2)


def get(path):
    code, body = call(path)
    if code != 200:
        die("GET %s -> HTTP %s %s" % (path, code, str(body)[:400]), 2)
    return body


def post(path, body, code_ok=(200, 201, 202)):
    code, out = call(path, "POST", body)
    if code not in code_ok:
        die("POST %s -> HTTP %s %s" % (path, code, json.dumps(out)[:600]
                                       if not isinstance(out, str) else out), 5)
    return code, out


def has_flare(r):
    return any("flaresolverr" in str(f.get("name", "")).lower()
               for f in r.get("fields") or [] if isinstance(f, dict))


def base_url_of(r):
    for f in r.get("fields") or []:
        if isinstance(f, dict) and f.get("name") == "baseUrl":
            return f.get("value")
    return None


def first_official_url(r):
    urls = r.get("indexerUrls") or []
    return urls[0] if urls else None


status = get("/api/v1/system/status")
print("== Prowlarr %s ==" % status.get("version", "?"))

indexers = get("/api/v1/indexer")
by_def = {str(i.get("definitionName", "")).lower(): i for i in indexers}
by_name = {str(i.get("name", "")).lower(): i for i in indexers}

if MODE == "status":
    print("== indexers (%d configured) ==" % len(indexers))
    for i in indexers:
        print("  id=%-2s %-18s %-7s enable=%-5s priority=%-3s appProfile=%-2s baseUrl=%s"
              % (i.get("id"), i.get("name"), i.get("protocol"), i.get("enable"),
                 i.get("priority"), i.get("appProfileId"), base_url_of(i) or "-"))
        print("        definition=%s supportsRss=%s supportsSearch=%s tags=%s"
              % (i.get("definitionName"), i.get("supportsRss"), i.get("supportsSearch"),
                 i.get("tags")))
    # Test state lives in a separate resource (a configured-but-never-tested
    # indexer has no row there, which is itself the answer).
    ist = get("/api/v1/indexerStatus")
    if ist:
        print("== indexer status rows ==")
        for row in ist:
            keep = {k: v for k, v in row.items()
                    if k in ("indexerId", "status", "initialFailure", "lastFailure",
                             "lastFailureTime")}
            print("  %s" % json.dumps(keep))
    else:
        print("== indexer status rows: none (never failed a test) ==")
    apps = get("/api/v1/applications")
    print("== applications (%d) — sync levels ==" % len(apps))
    for a in apps:
        print("  id=%-2s %-10s enable=%-5s syncLevel=%-10s tags=%s"
              % (a.get("id"), a.get("name"), a.get("enable"), a.get("syncLevel"),
                 a.get("tags")))
    proxies = get("/api/v1/indexerProxy")
    if proxies:
        print("== indexer proxies (%d) ==" % len(proxies))
        for p in proxies:
            print("  id=%-2s %-18s implementation=%-16s enable=%s"
                  % (p.get("id"), p.get("name"), p.get("implementation"), p.get("enable")))
    else:
        print("== indexer proxies: none ==")
    for h in get("/api/v1/health"):
        if h.get("source") == "UpdateCheck":
            continue                       # benign: a newer Prowlarr exists
        print("  health: %s/%s: %s" % (h.get("type"), h.get("source"), h.get("message")))
    sys.exit(0)

schema = get("/api/v1/indexer/schema")
if not isinstance(schema, list) or not schema:
    die("GET /api/v1/indexer/schema returned nothing usable", 2)

if MODE == "candidates":
    pub = [r for r in schema if r.get("privacy") == "public"]
    clean = [r for r in pub if not has_flare(r)]
    flary = [r for r in pub if has_flare(r)]
    print("== schema: %d definitions, %d public, %d public without FlareSolverr field =="
          % (len(schema), len(pub), len(clean)))
    configured = {str(i.get("definitionName", "")).lower() for i in indexers}
    for r in sorted(clean, key=lambda x: str(x.get("definitionName", "")).lower()):
        mark = " (already configured)" if str(r.get("definitionName", "")).lower() in configured else ""
        print("  %-22s impl=%-12s lang=%-5s %s%s"
              % (r.get("definitionName"), r.get("implementation"), r.get("language"),
                 first_official_url(r) or "-", mark))
    if flary:
        print("== public but WITH a FlareSolverr field (may need one — not candidates) ==")
        for r in sorted(flary, key=lambda x: str(x.get("definitionName", "")).lower()):
            print("  %-22s impl=%-12s lang=%-5s %s"
                  % (r.get("definitionName"), r.get("implementation"), r.get("language"),
                     first_official_url(r) or "-"))
    sys.exit(0)


def find_definition():
    """Exact, case-insensitive match on definitionName or the display name."""
    if not DEF:
        die("no definition given", 2)
    lc = DEF.lower()
    hits = [r for r in schema
            if str(r.get("definitionName", "")).lower() == lc
            or str(r.get("name", "")).lower() == lc]
    if not hits:
        die("no definition named %r in the schema — try --candidates (%d definitions)"
            % (DEF, len(schema)), 2)
    if len(hits) > 1:
        die("definition %r is ambiguous: %s"
            % (DEF, ", ".join(sorted(r.get("definitionName", "") for r in hits))), 2)
    return hits[0]


def resolve_base_url(r):
    url = URLWANT.rstrip("/") or first_official_url(r)
    if not url:
        die("definition %r lists no official URL — pass one with --url" % DEF, 2)
    return url.rstrip("/")


def build_body(r, url):
    body = json.loads(json.dumps(r))         # deep copy: the schema is read-only
    body["name"] = r.get("definitionName")   # display name, not the implementation
    body.pop("id", None)
    body["enable"] = True
    body["appProfileId"] = 1
    body["priority"] = 25
    for f in body.get("fields") or []:
        if isinstance(f, dict) and f.get("name") == "baseUrl":
            f["value"] = url
    return body


if MODE == "test":
    r = find_definition()
    url = resolve_base_url(r)
    if r.get("privacy") != "public":
        print("  NOTE: %r is privacy=%r — a private tracker needs credentials and"
              " will test as invalid without them" % (DEF, r.get("privacy")))
    print("== temporary test: %s @ %s (Prowlarr builds it in memory, NEVER saved) =="
          % (DEF, url))
    code, out = call("/api/v1/indexer/test", "POST", build_body(r, url))
    if 200 <= code < 300 and out in ({}, None, []):
        print("  test: PASS (HTTP %s, no validation errors)" % code)
    else:
        print("  test: FAIL (HTTP %s)" % code)
        print("  %s" % (json.dumps(out)[:600] if not isinstance(out, str) else out))
        sys.exit(4)
    sys.exit(0)

if MODE == "sync":
    print("== ApplicationIndexerSync ==")
    code, cmd = post("/api/v1/command", {"name": "ApplicationIndexerSync"})
    cid = (cmd or {}).get("id")
    print("  queued command id=%s (HTTP %s)" % (cid, code))
    if cid is None:
        sys.exit(0)
    for _ in range(30):
        time.sleep(2)
        _, c = call("/api/v1/command/%s" % cid)
        st = (c or {}).get("status", "?")
        if st in ("completed", "failed"):
            break
    print("  status: %s" % st)
    if st == "failed":
        print("  message: %s" % (c or {}).get("message", "-"))
        sys.exit(4)
    if st != "completed":
        print("  NOTE: still %s after ~60 s — check Prowlarr -> Tasks later" % st)
    sys.exit(0)

# --------------------------------------------------------------------- add
r = find_definition()
url = resolve_base_url(r)

already = [i for i in indexers
           if str(i.get("definitionName", "")).lower() == DEF.lower()
           or str(i.get("name", "")).lower() == DEF.lower()]
if already:
    i = already[0]
    print("== %s is already configured ==" % DEF)
    print("  id=%s name=%r baseUrl=%s appProfileId=%s priority=%s enable=%s"
          % (i.get("id"), i.get("name"), base_url_of(i), i.get("appProfileId"),
             i.get("priority"), i.get("enable")))
    if base_url_of(i) == url:
        print("  nothing to do — run --sync to push it to the applications again")
        sys.exit(0)
    print("  NOTE: configured with a different base URL (%s); remove that entry"
          " in the Prowlarr UI first if you really want the new one" % url)
    sys.exit(2)

print("== add plan: %s ==" % DEF)
print("  base URL      : %s" % url)
print("  appProfileId  : 1")
print("  priority      : 25")
print("  enable        : true")
print("  then          : POST /api/v1/indexer -> read back -> ApplicationIndexerSync")

if not APPLY:
    print("  nothing written — re-run with --apply")
    sys.exit(0)


def backup(indexer_list):
    """One 0600 file per write, never overwrite one (radarr_admin.sh pattern):
    the snapshot that matters is the state BEFORE the POST."""
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ")
        for n in range(1000):
            path = os.path.join(BACKUP_DIR, "prowlarr-indexers-%s-%s%s.json"
                                % (stamp, DEF.lower().replace(" ", "-"),
                                   "" if n == 0 else "-%d" % n))
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            with os.fdopen(fd, "w") as fh:
                json.dump(indexer_list, fh, indent=1, sort_keys=True)
            return path
        die("1000 backups share the name %s* — refusing to POST" % stamp, 6)
    except SystemExit:
        raise
    except Exception as e:                                   # noqa: BLE001
        die("cannot write the pre-change backup in %s (%r) — refusing to POST"
            % (BACKUP_DIR, e), 6)


path = backup(indexers)
print("  backup: %s" % path)

sent = build_body(r, url)
code, created = post("/api/v1/indexer", sent, code_ok=(200, 201))
cid = (created or {}).get("id")
if cid is None:
    die("Prowlarr accepted the indexer but returned no id (HTTP %s)" % code, 5)

# A 201 is not proof. Read the created indexer back and compare what we control.
after = get("/api/v1/indexer")
got = next((i for i in after if str(i.get("id")) == str(cid)), None)
if got is None:
    die("created id=%s but it is not in GET /api/v1/indexer — remove it in the UI"
        " or DELETE /api/v1/indexer/%s" % (cid, cid), 3)
bad = []
if got.get("name") != sent["name"]:
    bad.append("name=%s" % got.get("name"))
if str(got.get("appProfileId")) != "1":
    bad.append("appProfileId=%s" % got.get("appProfileId"))
if str(got.get("priority")) != "25":
    bad.append("priority=%s" % got.get("priority"))
if got.get("enable") is not True:
    bad.append("enable=%s" % got.get("enable"))
if base_url_of(got) != url:
    bad.append("baseUrl=%s" % base_url_of(got))
if bad:
    die("read-back does not match the plan: %s — rollback with DELETE /api/v1/indexer/%s"
        % (", ".join(bad), cid), 3)

print("  created: id=%s name=%r baseUrl=%s (verify: OK)" % (cid, got.get("name"), url))
print("  rollback if needed: DELETE /api/v1/indexer/%s" % cid)

print("== sync to applications ==")
code, cmd = post("/api/v1/command", {"name": "ApplicationIndexerSync"})
scid = (cmd or {}).get("id")
print("  queued command id=%s" % scid)
if scid is not None:
    for _ in range(30):
        time.sleep(2)
        _, c = call("/api/v1/command/%s" % scid)
        st = (c or {}).get("status", "?")
        if st in ("completed", "failed"):
            break
    print("  status: %s" % st)
    if st == "failed":
        die("ApplicationIndexerSync failed: %s (the indexer IS added; retry --sync)"
            % (c or {}).get("message", "-"), 4)
    if st != "completed":
        print("  NOTE: still %s after ~60 s — check Prowlarr -> Tasks later" % st)
PY

RC=$?
exit "$RC"
