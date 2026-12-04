#!/usr/bin/env python3
"""Offline test for prowlarr_admin.sh — no VM, no network, no root, no secrets.

The script runs AS-IS, end to end, against a mock Prowlarr API bound to
127.0.0.1 on an ephemeral port. Two shims sit first on PATH (temp dir only):

  id   reports uid 0, or 1000 for the refusal scenarios. The real `id` answers
       every other call, so the root check runs without sudo.
  ssh  logs the call and fails. The script reaches ssh only when the .env has
       no key, so this guarantees no test can touch the VM.

The API key is a sentinel string. It must never appear in stdout or stderr.

Known bugs are pinned as XFAIL: the suite still passes while the bug exists,
and the entry FAILS once the bug is fixed so it gets promoted to a hard check.

Run:  python3 tests/test_prowlarr_admin.py
"""
import glob
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "prowlarr_admin.sh")
SENTINEL = "SENTINEL-KEY-do-not-print-7f3a9c"
REAL_ID = shutil.which("id") or "/usr/bin/id"

fails = 0
checks = 0
known = 0
seen_output = []
mocks = []


def check(label, cond, detail=""):
    global fails, checks
    checks += 1
    if cond:
        print("  PASS  %s" % label)
    else:
        fails += 1
        print("  FAIL  %s %s" % (label, detail))


def known_bug(label, fixed, note):
    global fails, known
    if fixed:
        fails += 1
        print("  FAIL  %s — the known bug is fixed: promote this to a hard check" % label)
    else:
        known += 1
        print("  XFAIL %s — known bug: %s" % (label, note))


def definition(name, dname, privacy, url, flare=False, lang="en-US"):
    fields = [{"name": "baseUrl", "value": url},
              {"name": "requestDelay", "value": 0}]
    if flare:
        fields.append({"name": "flaresolverrUrl", "value": ""})
    return {"id": 0, "name": name, "definitionName": dname,
            "implementation": "Cardigann", "implementationName": name,
            "configContract": "CardigannSettings", "protocol": "torrent",
            "privacy": privacy, "language": lang, "indexerUrls": [url],
            "legacyUrls": [], "fields": fields, "tags": [], "enable": True,
            "priority": 25, "appProfileId": 1,
            "supportsRss": True, "supportsSearch": True}


SCHEMA = [
    definition("Knaben", "knaben", "public", "https://knaben.org/"),
    definition("The Pirate Bay", "thepiratebay", "public", "https://thepiratebay.org/"),
    definition("FlareDemo", "flaredemo", "public", "https://flare.example/", flare=True),
    definition("PrivX", "privx", "private", "https://privx.example/"),
    definition("MejorTorrent", "mejortorrent", "public", "https://mejortorrent.example/",
               lang="es-ES"),
]
INDEXERS0 = [
    {"id": 1, "name": "ThePirateBay", "definitionName": "thepiratebay",
     "implementation": "Cardigann", "protocol": "torrent", "enable": True,
     "priority": 25, "appProfileId": 1, "supportsRss": True, "supportsSearch": True,
     "tags": [], "fields": [{"name": "baseUrl", "value": "https://thepiratebay.org/"}]},
    {"id": 2, "name": "YTS", "definitionName": "yts",
     "implementation": "Cardigann", "protocol": "torrent", "enable": True,
     "priority": 25, "appProfileId": 1, "supportsRss": True, "supportsSearch": True,
     "tags": [], "fields": [{"name": "baseUrl", "value": "https://yts.mx/"}]},
]
APPS = [{"id": 1, "name": "Radarr", "enable": True, "syncLevel": "fullSync", "tags": []}]
PROXIES = []
HEALTH = [{"source": "UpdateCheck", "type": "notice", "message": "a newer Prowlarr exists"},
          {"source": "IndexerStatusCheck", "type": "warning", "message": "YTS unavailable"}]


class Mock:
    def __init__(self):
        self.indexers = json.loads(json.dumps(INDEXERS0))
        self.log = []
        self.bad_auth = 0
        self.test_result = (200, None)
        self.mangle = None          # None | profile | priority | name | vanish
        self.next_id = 3
        self.backup_dir = None
        self.backup_seen = None     # was a backup on disk when the POST arrived?
        self.srv = None
        self.base = None

    def start(self):
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, payload):
                body = b"" if payload is None else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                body = json.loads(raw) if raw else None
                mock.log.append((method, self.path, body))
                if self.headers.get("X-Api-Key") != SENTINEL:
                    mock.bad_auth += 1
                    return self._reply(401, {"message": "Unauthorized"})
                code, payload = mock.route(method, self.path, body)
                self._reply(code, payload)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def do_PUT(self):
                self._handle("PUT")

            def do_DELETE(self):
                self._handle("DELETE")

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.srv.server_address[1]
        mocks.append(self)

    def route(self, method, path, body):
        if method == "GET":
            if path == "/api/v1/system/status":
                return 200, {"version": "2.0.0.5000"}
            if path == "/api/v1/indexer":
                return 200, self.indexers
            if path == "/api/v1/indexerStatus":
                return 200, []
            if path == "/api/v1/applications":
                return 200, APPS
            if path == "/api/v1/indexerProxy":
                return 200, PROXIES
            if path == "/api/v1/health":
                return 200, HEALTH
            if path == "/api/v1/indexer/schema":
                return 200, SCHEMA
            if path.startswith("/api/v1/command/"):
                cid = int(path.rsplit("/", 1)[1])
                return 200, {"id": cid, "status": "completed"}
        elif method == "POST":
            if path == "/api/v1/indexer/test":
                return self.test_result
            if path == "/api/v1/indexer":
                return self.create(body)
            if path == "/api/v1/command":
                return 201, {"id": 77, "name": (body or {}).get("name")}
        return 404, {"message": "not mocked: %s %s" % (method, path)}

    def create(self, body):
        if self.backup_dir:
            self.backup_seen = bool(glob.glob(
                os.path.join(self.backup_dir, "prowlarr-indexers-*.json")))
        rec = dict(body or {}, id=self.next_id)
        self.next_id += 1
        if self.mangle == "profile":
            rec["appProfileId"] = 2
        elif self.mangle == "priority":
            rec["priority"] = 10
        elif self.mangle == "name":
            rec["name"] = "Someone Else"
        if self.mangle != "vanish":
            self.indexers.append(rec)
        return 201, rec

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


def new_mock():
    m = Mock()
    m.start()
    return m


def write_exec(path, text):
    with open(path, "w") as fh:
        fh.write(text)
    os.chmod(path, 0o755)


def invoke(mock, args, uid=0, key_file=True):
    root = tempfile.mkdtemp()
    bindir = os.path.join(root, "bin")
    os.makedirs(bindir)
    sshlog = os.path.join(root, "ssh.log")
    write_exec(os.path.join(bindir, "id"),
               '#!/bin/sh\nif [ "$1" = "-u" ]; then echo %d; exit 0; fi\n'
               'exec %s "$@"\n' % (uid, REAL_ID))
    write_exec(os.path.join(bindir, "ssh"),
               "#!/bin/sh\necho called >> %s\nexit 255\n" % sshlog)
    envf = os.path.join(root, "prowlarr.env")
    if key_file:
        with open(envf, "w") as fh:
            fh.write("PROWLARR_API_KEY=%s\n" % SENTINEL)
    backup = os.path.join(root, "backups")
    mock.backup_dir = backup
    mock.log = []
    env = dict(os.environ)
    env.update(PATH=bindir + os.pathsep + os.environ.get("PATH", ""),
               ENVF=envf, BASE=mock.base, BACKUP_DIR=backup,
               SSH_KEY=os.path.join(root, "no-key"), SSH_TARGET="jordan@127.0.0.1")
    env.pop("URLWANT", None)
    r = subprocess.run(["bash", SRC] + list(args), capture_output=True, text=True,
                       env=env, timeout=120)
    seen_output.append(r.stdout + r.stderr)
    r.ssh_called = os.path.exists(sshlog)
    r.backup = backup
    return r


def mutating(m):
    return [x for x in m.log if x[0] != "GET"]


def body_of(m, method, path):
    bodies = [b for (mt, p, b) in m.log if mt == method and p == path]
    return bodies[0] if bodies else None


def base_url(body):
    for f in (body or {}).get("fields") or []:
        if f.get("name") == "baseUrl":
            return f.get("value")
    return None


def section(title):
    print("\n== %s ==" % title)


# ------------------------------------------------------------------- tests --
section("root check and --help")
m = new_mock()
r = invoke(m, ["--status"], uid=1000)
print(r.stderr.rstrip())
check("non-root refuses with exit 1", r.returncode == 1, r.returncode)
check("names the refusal", "must run as root" in r.stderr, r.stderr[-200:])
check("non-root makes no API call", m.log == [], m.log)
check("non-root never reaches ssh", not r.ssh_called)
r = invoke(m, ["--help"], uid=1000)
check("--help works without root", r.returncode == 0 and "usage:" in r.stderr,
      r.returncode)
check("--help makes no API call", m.log == [], m.log)

section("--status is read-only")
m = new_mock()
r = invoke(m, ["--status"])
print(r.stdout.rstrip())
check("exit 0", r.returncode == 0, r.stderr[-300:])
check("only GET calls", all(x[0] == "GET" for x in m.log), m.log)
check("prints the version", "== Prowlarr 2.0.0.5000 ==" in r.stdout)
check("lists both indexers", "ThePirateBay" in r.stdout and "YTS" in r.stdout)
check("prints an indexer base URL", "https://yts.mx/" in r.stdout)
check("lists the application and its sync level",
      "Radarr" in r.stdout and "syncLevel=fullSync" in r.stdout)
check("reports no indexer status rows", "indexer status rows: none" in r.stdout)
check("reports no proxies", "indexer proxies: none" in r.stdout)
check("prints a real health warning",
      "health: warning/IndexerStatusCheck: YTS unavailable" in r.stdout)
check("skips the UpdateCheck notice", "a newer Prowlarr" not in r.stdout)
check("the key was sent on every request", m.bad_auth == 0, m.bad_auth)
check("status never reaches ssh", not r.ssh_called)

section("--candidates filters the schema")
m = new_mock()
r = invoke(m, ["--candidates"])
print(r.stdout.rstrip())
check("exit 0", r.returncode == 0, r.stderr[-300:])
check("only GET calls", all(x[0] == "GET" for x in m.log), m.log)
head, _, flare = r.stdout.partition("== public but WITH a FlareSolverr")
check("counts 5 definitions, 4 public, 3 clean",
      "== schema: 5 definitions, 4 public, 3 public without FlareSolverr field ==" in r.stdout)
check("public clean definition is a candidate", "knaben" in head)
check("second public clean definition is a candidate", "mejortorrent" in head)
check("configured definition is marked",
      any("thepiratebay" in ln and "(already configured)" in ln
          for ln in head.splitlines()))
check("FlareSolverr-flagged definition is not a candidate", "flaredemo" not in head)
check("FlareSolverr-flagged definition is reported separately", "flaredemo" in flare)
check("private definition is never listed", "privx" not in r.stdout)

section("--test is temporary: posts to the test endpoint, never saves")
m = new_mock()
m.test_result = (200, None)
r = invoke(m, ["--test", "Knaben"])
print(r.stdout.rstrip())
check("exit 0", r.returncode == 0, r.stderr[-300:])
check("reports PASS", "test: PASS" in r.stdout)
check("exactly one write, to the test endpoint",
      [(x[0], x[1]) for x in mutating(m)] == [("POST", "/api/v1/indexer/test")],
      mutating(m))
check("never saves an indexer",
      not any(x[0] == "POST" and x[1] == "/api/v1/indexer" for x in m.log))
check("indexer list unchanged", len(m.indexers) == 2, len(m.indexers))
check("test body carries the schema URL",
      base_url(body_of(m, "POST", "/api/v1/indexer/test")) == "https://knaben.org")

section("--test failure is reported and still never saves")
m = new_mock()
m.test_result = (400, [{"propertyName": "BaseUrl",
                        "errorMessage": "Unable to connect to https://knaben.org"}])
r = invoke(m, ["--test", "Knaben"])
print(r.stdout.rstrip())
print(r.stderr.rstrip())
check("non-zero exit", r.returncode != 0, r.returncode)
check("shows the validation error", "Unable to connect" in r.stdout + r.stderr,
      r.stderr[-300:])
check("failure still never saves",
      not any(x[0] == "POST" and x[1] == "/api/v1/indexer" for x in m.log))
check("non-2xx test reply exits 4", r.returncode == 4, r.returncode)
check("non-2xx test reply reports 'test: FAIL (HTTP 400)'",
      "test: FAIL (HTTP 400)" in r.stdout, r.stdout)
check("non-2xx test reply is not a POST error", "POST /api/v1/indexer/test" not in r.stderr,
      r.stderr[-200:])

section("--test and --add argument errors")
m = new_mock()
r = invoke(m, ["--test"])
check("bare --test exits 2", r.returncode == 2, r.returncode)
check("bare --test makes no API call", m.log == [], m.log)
r = invoke(m, ["--test", "Nope"])
check("unknown definition exits 2",
      r.returncode == 2 and "no definition named" in r.stderr, r.stderr[-200:])
check("unknown definition writes nothing", mutating(m) == [], mutating(m))

section("--add without --apply writes nothing")
m = new_mock()
r = invoke(m, ["--add", "Knaben"])
print(r.stdout.rstrip())
check("exit 0", r.returncode == 0, r.stderr[-300:])
check("says nothing written", "nothing written" in r.stdout)
check("plan shows the base URL", "https://knaben.org" in r.stdout)
check("plan shows appProfileId 1", "appProfileId  : 1" in r.stdout)
check("plan shows priority 25", "priority      : 25" in r.stdout)
check("zero mutating calls", mutating(m) == [], mutating(m))
check("no backup written", not os.path.exists(r.backup))
check("indexer list unchanged", len(m.indexers) == 2, len(m.indexers))

section("--add --apply: one POST, read-back, then the sync")
m = new_mock()
r = invoke(m, ["--add", "Knaben", "--apply"])
print(r.stdout.rstrip())
check("exit 0", r.returncode == 0, r.stderr[-300:])
seq = [(x[0], x[1]) for x in m.log]
i = seq.index(("POST", "/api/v1/indexer")) if ("POST", "/api/v1/indexer") in seq else -1
j = seq.index(("POST", "/api/v1/command")) if ("POST", "/api/v1/command") in seq else -1
check("exactly one indexer POST and one command POST",
      [s for s in seq if s[0] == "POST"] ==
      [("POST", "/api/v1/indexer"), ("POST", "/api/v1/command")], seq)
check("read-back GET happens between the POST and the sync",
      0 <= i < j and ("GET", "/api/v1/indexer") in seq[i + 1:j], seq)
body = body_of(m, "POST", "/api/v1/indexer")
check("POST has appProfileId 1", body.get("appProfileId") == 1, body.get("appProfileId"))
check("POST has priority 25", body.get("priority") == 25, body.get("priority"))
check("POST has enable true", body.get("enable") is True, body.get("enable"))
check("POST name is the definition", body.get("name") == "knaben", body.get("name"))
check("POST baseUrl is the definition URL", base_url(body) == "https://knaben.org",
      base_url(body))
check("POST sends no id", "id" not in body, body.get("id"))
check("sync command is ApplicationIndexerSync",
      body_of(m, "POST", "/api/v1/command") == {"name": "ApplicationIndexerSync"},
      body_of(m, "POST", "/api/v1/command"))
check("backup existed when the POST arrived", m.backup_seen is True, m.backup_seen)
backs = glob.glob(os.path.join(r.backup, "prowlarr-indexers-*-knaben.json"))
check("exactly one backup file", len(backs) == 1, backs)
check("backup is 0600",
      bool(backs) and stat.S_IMODE(os.stat(backs[0]).st_mode) == 0o600,
      oct(stat.S_IMODE(os.stat(backs[0]).st_mode)) if backs else "-")
saved = json.load(open(backs[0])) if backs else []
check("backup is the pre-change list",
      sorted(x.get("name") for x in saved) == ["ThePirateBay", "YTS"], saved)
check("read-back verifies", "verify: OK" in r.stdout)
check("rollback id is named", "rollback if needed: DELETE /api/v1/indexer/3" in r.stdout)
check("sync completed", "status: completed" in r.stdout)
check("the new indexer is now configured",
      any(x.get("definitionName") == "knaben" for x in m.indexers))

section("read-back mismatch: non-zero exit and the created id for rollback")
for mangle, needle in [("profile", "appProfileId=2"),
                       ("priority", "priority=10"),
                       ("name", "name=Someone Else"),
                       ("vanish", "not in GET /api/v1/indexer")]:
    m = new_mock()
    m.mangle = mangle
    r = invoke(m, ["--add", "Knaben", "--apply"])
    print("  [%s] rc=%d %s" % (mangle, r.returncode,
                               (r.stderr.strip().splitlines() or [""])[-1][:160]))
    check("%s mismatch exits 3" % mangle, r.returncode == 3, r.returncode)
    check("%s mismatch names the problem" % mangle,
          needle in r.stdout + r.stderr, r.stderr[-200:])
    check("%s mismatch names the created id" % mangle,
          "DELETE /api/v1/indexer/3" in r.stdout + r.stderr, r.stderr[-200:])
    check("%s mismatch stops before the sync" % mangle,
          not any(x[1] == "/api/v1/command" for x in m.log), m.log)

section("--sync posts only the sync command")
m = new_mock()
r = invoke(m, ["--sync"])
print(r.stdout.rstrip())
check("exit 0", r.returncode == 0, r.stderr[-300:])
check("exactly one write, the sync command",
      [(x[0], x[1]) for x in mutating(m)] == [("POST", "/api/v1/command")], mutating(m))
check("command body is ApplicationIndexerSync",
      body_of(m, "POST", "/api/v1/command") == {"name": "ApplicationIndexerSync"})
check("reports completed", "status: completed" in r.stdout)

section("no key in .env: refuses after the VM harvest, no API call")
m = new_mock()
r = invoke(m, ["--status"], key_file=False)
print(r.stderr.rstrip())
check("exit 1", r.returncode == 1, r.returncode)
check("says no key was found", "no PROWLARR_API_KEY" in r.stderr, r.stderr[-200:])
check("no API call without a key", m.log == [], m.log)
check("the harvest was attempted (through the fake ssh)", r.ssh_called)

section("the API key never appears in any output")
check("sentinel key is absent from every stdout and stderr",
      not any(SENTINEL in o for o in seen_output),
      [o[-120:] for o in seen_output if SENTINEL in o])
check("the key was sent on every API request in every run",
      all(mk.bad_auth == 0 for mk in mocks), [mk.bad_auth for mk in mocks])

for mk in mocks:
    mk.stop()

print("\n%d checks, %d known bug(s) pinned as XFAIL" % (checks, known))
print("%s" % ("ALL PASS" if not fails else "%d FAILURE(S)" % fails))
sys.exit(1 if fails else 0)
