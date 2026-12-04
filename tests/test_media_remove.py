#!/usr/bin/env python3
"""Offline end-state tests for media_remove.sh (backlog item 2, subtask B2).

media_remove.sh runs for real, in plan and apply modes. Only its external edges
are redirected, never its decision logic:

  * Radarr, qBittorrent and Jellyfin HTTP -> three mock servers on 127.0.0.1
    (RD_BASE / QB_BASE / JF_TEST_BASE). Every request is logged with its method.
  * qbt_admin.sh   -> a stub (QBT_ADMIN) that deletes through the qBt mock.
  * jellyfin_admin.sh -> a stub (JF_ADMIN) that runs the REAL embedded Python
    block extracted from jellyfin_admin.sh. Only the probe base and the Jellyfin
    DB path are redirected. The real script's only extra step is the ssh hop.
  * `id -u` -> a PATH shim that reports root, so the root check passes here.
  * the assistant DB -> a temp SQLite file created by media_assistant.py's own
    open_db() (its real SCHEMA). mark_ready() is that module's real function.

Fake credentials only. No VM, no containers, no real network.

Run:  python3 tests/test_media_remove.py
"""
import errno
import importlib.util
import json
import os
import pty
import re
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
REMOVE = os.path.join(ROOT, "media_remove.sh")
JF_SRC = os.path.join(ROOT, "jellyfin_admin.sh")
MA_SRC = os.path.join(ROOT, "media_assistant.py")

TITLE = "Broken Flowers"
RD_KEY = "fake-radarr-key-0001"
JF_TOKEN = "fake-jellyfin-token-0001"
TORRENT_HASH = "a" * 40
SAFE = ("GET", "HEAD")
FP_RE = re.compile(r"plan fingerprint: ([0-9a-f]{64})")
CONFIRM_PROMPT = "Type the literal word 'yes' to apply this exact plan: "

fails = 0
checks = 0


def check(label, cond, detail=""):
    global fails, checks
    checks += 1
    if cond:
        print("  PASS  %s" % label)
    else:
        fails += 1
        print("  FAIL  %s %s" % (label, detail))


# media_assistant.py reads its DB path from the environment at import time.
# Point it at a scratch location; every fixture then overrides DB_PATH itself.
_MA_SCRATCH = tempfile.mkdtemp(prefix="media-remove-ma-")
os.environ["MEDIA_ASSISTANT_DB"] = os.path.join(_MA_SCRATCH, "unused.db")
os.environ["MEDIA_ASSISTANT_ENV"] = os.path.join(_MA_SCRATCH, "no.env")
_spec = importlib.util.spec_from_file_location("media_assistant", MA_SRC)
ma = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ma)


# ---- mock services ----------------------------------------------------------
class World:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []                 # (service, method, path-with-query)
        self.movies = {}
        self.exclusions = []
        self.queue = []
        self.torrents = []
        self.items = []
        self.jf_fail_deletes = 0
        self.deleted_files = []


def mock_delete_file(world, path):
    # Stands in for Radarr's/qBittorrent's own deleteFiles. Only ever called
    # with a path inside this test's temp directory.
    if path and os.path.exists(path):
        os.remove(path)
        world.deleted_files.append(path)


def radarr_route(world, headers, method, path, query, body):
    if headers.get("X-Api-Key") != RD_KEY:
        return 401, {"message": "Unauthorized"}
    q = urllib.parse.parse_qs(query)
    if method == "GET" and path == "/api/v3/movie":
        return 200, list(world.movies.values())
    if method == "GET" and path == "/api/v3/queue":
        return 200, {"page": 1, "records": list(world.queue)}
    if method == "GET" and path == "/api/v3/importlist/exclusion":
        return 200, list(world.exclusions)
    m = re.fullmatch(r"/api/v3/movie/(\d+)", path)
    if m and method == "GET":
        mv = world.movies.get(int(m.group(1)))
        return (200, mv) if mv else (404, {"message": "NotFound"})
    m = re.fullmatch(r"/api/v3/queue/(\d+)", path)
    if m and method == "DELETE":
        before = len(world.queue)
        world.queue = [r for r in world.queue if r["id"] != int(m.group(1))]
        return (200, {}) if len(world.queue) < before else (404, {})
    m = re.fullmatch(r"/api/v3/movie/(\d+)", path)
    if m and method == "DELETE":
        mid = int(m.group(1))
        mv = world.movies.get(mid)
        if mv is None:
            return 404, {}
        if q.get("deleteFiles") == ["true"] and mv.get("movieFile"):
            mock_delete_file(world, mv["movieFile"]["path"])
        if q.get("addImportExclusion") == ["true"]:
            world.exclusions.append({"id": len(world.exclusions) + 1,
                                     "tmdbId": mv["tmdbId"],
                                     "movieTitle": mv["title"],
                                     "movieYear": mv["year"]})
        del world.movies[mid]
        return 200, {}
    m = re.fullmatch(r"/api/v3/moviefile/(\d+)", path)
    if m and method == "DELETE":
        fid = int(m.group(1))
        for mv in world.movies.values():
            mf = mv.get("movieFile")
            if mf and mf["id"] == fid:
                mock_delete_file(world, mf["path"])
                mv["movieFile"] = None
                mv["hasFile"] = False
                mv["sizeOnDisk"] = 0
                return 200, {}
        return 404, {}
    if method == "PUT" and path == "/api/v3/movie/editor":
        spec = json.loads(body or b"{}")
        for mid in spec.get("movieIds", []):
            mv = world.movies.get(mid)
            if mv and "monitored" in spec:
                mv["monitored"] = spec["monitored"]
        return 202, {}
    return 404, {}


def qbt_route(world, headers, method, path, query, body):
    if method == "GET" and path == "/api/v2/app/version":
        return 200, b"v5.0.4"
    if method == "GET" and path == "/api/v2/torrents/info":
        return 200, json.dumps(world.torrents).encode()
    if method == "POST" and path in ("/api/v2/torrents/stop", "/api/v2/torrents/pause"):
        h = urllib.parse.parse_qs(body.decode()).get("hashes", [""])[0]
        for t in world.torrents:
            if t["hash"] == h:
                t["state"] = "stoppedUP"
        return 200, b""
    if method == "POST" and path == "/api/v2/torrents/delete":
        f = urllib.parse.parse_qs(body.decode())
        h = f.get("hashes", [""])[0]
        delete_files = f.get("deleteFiles", [""])[0] == "true"
        keep = []
        for t in world.torrents:
            if t["hash"] == h:
                if delete_files:
                    mock_delete_file(world, t.get("content_path"))
            else:
                keep.append(t)
        world.torrents = keep
        return 200, b""
    return 404, b""


def jellyfin_route(world, headers, method, path, query, body):
    if method == "GET" and path == "/System/Info/Public":
        return 200, {"Version": "12.4.0"}
    if headers.get("X-Emby-Token") != JF_TOKEN:
        return 401, {"error": "unauthorized"}
    if method == "GET" and path == "/Users":
        return 200, [{"Id": "u-1", "Name": "admin"}]
    if method == "GET" and path in ("/Items", "/Users/u-1/Items"):
        return 200, {"Items": [dict(i) for i in world.items]}
    m = re.fullmatch(r"/Items/([^/]+)", path)
    if m:
        item_id = urllib.parse.unquote(m.group(1))
        item = next((i for i in world.items if i["Id"] == item_id), None)
        if method == "GET":
            return (200, item) if item else (404, {})
        if method == "DELETE":
            if world.jf_fail_deletes > 0:
                world.jf_fail_deletes -= 1
                return 500, {"error": "injected failure"}
            if item is None:
                return 404, {}
            world.items = [i for i in world.items if i["Id"] != item_id]
            return 204, None
    return 404, {}


def serve(world, name, route):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _handle(self, method):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            parsed = urllib.parse.urlsplit(self.path)
            with world.lock:
                world.calls.append((name, method, self.path))
                status, payload = route(world, self.headers, method, parsed.path,
                                        parsed.query, body)
            if isinstance(payload, bytes):
                raw = payload
            elif payload is None:
                raw = b""
            else:
                raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self._handle("GET")

        def do_HEAD(self):
            self._handle("HEAD")

        def do_POST(self):
            self._handle("POST")

        def do_PUT(self):
            self._handle("PUT")

        def do_DELETE(self):
            self._handle("DELETE")

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def get(url, key=None, token=None):
    req = urllib.request.Request(url)
    if key:
        req.add_header("X-Api-Key", key)
    if token:
        req.add_header("X-Emby-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            try:
                return r.status, (json.loads(raw) if raw else None)
            except ValueError:
                return r.status, raw
    except urllib.error.HTTPError as e:
        return e.code, None


# ---- stubs for the two helpers media_remove.sh shells out to ---------------
QBT_STUB_PY = r'''
import json, os, re, sys, urllib.parse, urllib.request
base = os.environ["QB_BASE"]
def norm(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())
args = sys.argv[1:]
if len(args) < 2 or args[0] != "--remove-torrent":
    print("usage: --remove-torrent <name> [--yes]"); sys.exit(2)
name = args[1]
if "--yes" not in args:
    print("DRY RUN"); sys.exit(0)
rows = json.load(urllib.request.urlopen(base + "/api/v2/torrents/info", timeout=20))
hits = [t for t in rows if norm(name) and norm(name) in norm(t.get("name"))]
if len(hits) != 1:
    print("ERROR: %d torrents match %r" % (len(hits), name)); sys.exit(1)
data = urllib.parse.urlencode({"hashes": hits[0]["hash"], "deleteFiles": "true"}).encode()
req = urllib.request.Request(base + "/api/v2/torrents/delete", data=data, method="POST")
with urllib.request.urlopen(req, timeout=20) as r:
    print("  HTTP %d" % r.status)
'''

JF_STUB_SH = '''#!/usr/bin/env bash
# Test stand-in for jellyfin_admin.sh: same argv, no ssh hop.
ACTION=""; NAME=""; APPLY=0
while [ $# -gt 0 ]; do
    case "$1" in
        --remove-item) ACTION=--remove-item; NAME="$2"; shift ;;
        --apply) APPLY=1 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done
export JF_ACTION="$ACTION" JF_NEWNAME="$NAME" JF_APPLY="$APPLY"
exec python3 %s
'''


def jellyfin_block():
    src = open(JF_SRC).read()
    m = re.search(r"python3 -\" <<'PY'\n(.*?)\nPY\n", src, re.S)
    if not m:
        sys.exit("could not extract the jellyfin_admin.sh python block")
    block = m.group(1)
    probe = '("http://192.168.122.10:8096", "http://127.0.0.1:8096")'
    db = 'DB   = "/data/config/jellyfin/data/jellyfin.db"'
    if block.count(probe) != 1 or block.count(db) != 1:
        sys.exit("jellyfin_admin.sh block changed: cannot redirect probe/DB")
    return (block.replace(probe, '(os.environ["JF_TEST_BASE"],)')
                 .replace(db, 'DB   = os.environ["JF_TEST_DB"]'))


# ---- fixtures ----------------------------------------------------------------
def movie(mid, title, year, tmdb, has_file=False, file_path=None, file_id=None):
    mf = None
    if has_file:
        mf = {"id": file_id, "path": file_path, "size": 1024}
    return {"id": mid, "title": title, "year": year, "tmdbId": tmdb,
            "path": "/data/media/movies/%s (%d)" % (title, year),
            "hasFile": has_file, "monitored": has_file, "movieFile": mf,
            "sizeOnDisk": 1024 if has_file else 0}


class Fixture:
    def __init__(self, torrent=True, jf_item=True, row=True, extra_movies=(), queue=()):
        self.dir = tempfile.mkdtemp(prefix="media-remove-test-")
        self.movie_file = os.path.join(self.dir, "library", "Broken Flowers (2005)",
                                       "Broken.Flowers.2005.1080p.mkv")
        self.torrent_path = os.path.join(self.dir, "torrents",
                                         "Broken.Flowers.2005.1080p.BluRay.x264-FAKE")
        self.db = os.path.join(self.dir, "requests.db")
        self.jf_db = os.path.join(self.dir, "jellyfin.db")
        self.envf = os.path.join(self.dir, "assistant.env")
        self.shim_dir = os.path.join(self.dir, "bin")
        self.qbt_stub = os.path.join(self.dir, "qbt_admin_stub.sh")
        self.jf_stub = os.path.join(self.dir, "jf_admin_stub.sh")
        self.world = World()
        self.servers = []

        os.makedirs(os.path.dirname(self.movie_file))
        os.makedirs(os.path.dirname(self.torrent_path))
        for p in (self.movie_file, self.torrent_path):
            with open(p, "wb") as fh:
                fh.write(b"x" * 1024)

        w = self.world
        w.movies[7] = movie(7, "Broken Flowers", 2005, 1234, True, self.movie_file, 70)
        w.movies[3] = movie(3, "Heat", 1995, 949)
        for mv in extra_movies:
            w.movies[mv["id"]] = mv
        if torrent:
            w.torrents.append({"hash": TORRENT_HASH,
                               "name": "Broken.Flowers.2005.1080p.BluRay.x264-FAKE",
                               "save_path": "/data/torrents/movies",
                               "state": "stalledUP", "size": 1024,
                               "content_path": self.torrent_path})
        if jf_item:
            w.items.append({"Id": "jf-1001", "Name": "Broken Flowers",
                            "Path": self.movie_file})
        w.queue.extend(queue)

        rd = serve(w, "radarr", radarr_route)
        qb = serve(w, "qbt", qbt_route)
        jf = serve(w, "jellyfin", jellyfin_route)
        self.servers = [rd, qb, jf]
        self.rd_url = "http://127.0.0.1:%d" % rd.server_address[1]
        self.qb_url = "http://127.0.0.1:%d" % qb.server_address[1]
        self.jf_url = "http://127.0.0.1:%d" % jf.server_address[1]

        os.makedirs(self.shim_dir)
        real_id = shutil.which("id")
        with open(os.path.join(self.shim_dir, "id"), "w") as fh:
            fh.write('#!/bin/sh\nif [ "$1" = "-u" ]; then echo 0; else exec %s "$@"; fi\n'
                     % real_id)
        os.chmod(os.path.join(self.shim_dir, "id"), 0o755)

        with open(self.envf, "w") as fh:
            fh.write("RADARR_API_KEY=%s\n" % RD_KEY)
        os.chmod(self.envf, 0o600)

        con = sqlite3.connect(self.jf_db)
        con.execute("create table ApiKeys (Id text, AccessToken text, Name text)")
        con.execute("insert into ApiKeys values (?,?,?)", ("1", JF_TOKEN, "helper"))
        con.commit()
        con.close()

        ma.DB_PATH = self.db
        assistant = ma.open_db()
        assistant.close()
        if row:
            con = sqlite3.connect(self.db)
            con.execute(
                "INSERT INTO media_requests (chat_id, user_id, media_type, query, title, "
                "year, radarr_id, state, last_notified_state, announced_ready, "
                "created_at, updated_at) VALUES (4242, 77, 'movie', 'broken flowers', "
                "'Broken Flowers', 2005, 7, 'found', 'found', 0, '2026-12-01T10:00:00', "
                "'2026-12-02T10:00:00')")
            con.commit()
            con.close()

        with open(self.qbt_stub, "w") as fh:
            fh.write('#!/usr/bin/env bash\nexec python3 -c %s "$@"\n'
                     % shell_quote(QBT_STUB_PY))
        with open(self.jf_stub, "w") as fh:
            fh.write(JF_STUB_SH % shell_quote(self.write_jf_block()))
        os.chmod(self.jf_stub, 0o755)

    def write_jf_block(self):
        path = os.path.join(self.dir, "jellyfin_block.py")
        with open(path, "w") as fh:
            fh.write(jellyfin_block())
        return path

    def env(self):
        env = dict(os.environ)
        env.pop("QB_PASS", None)
        env.update({
            "PATH": self.shim_dir + os.pathsep + os.environ.get("PATH", ""),
            "RD_BASE": self.rd_url,
            "QB_BASE": self.qb_url,
            "QBPWF": os.path.join(self.dir, "no-qbt-password"),
            "ENVF": self.envf,
            "MEDIA_ASSISTANT_DB": self.db,
            "QBT_ADMIN": self.qbt_stub,
            "JF_ADMIN": self.jf_stub,
            "JF_TEST_BASE": self.jf_url,
            "JF_TEST_DB": self.jf_db,
        })
        return env

    def run(self, title, extra=(), timeout=150):
        return subprocess.run(["bash", REMOVE, title] + list(extra),
                              capture_output=True, text=True, env=self.env(),
                              stdin=subprocess.DEVNULL, start_new_session=True,
                              timeout=timeout)

    def run_pty(self, title, extra=(), response=None, timeout=150):
        """Run with a real controlling pty; optionally answer the real prompt."""
        args = ["bash", REMOVE, title] + list(extra)
        pid, master = pty.fork()
        if pid == 0:
            os.execvpe(args[0], args, self.env())

        output = bytearray()
        answered = False
        timed_out = False
        deadline = time.monotonic() + timeout
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    os.kill(pid, signal.SIGKILL)
                    break
                readable, _, _ = select.select([master], [], [], min(remaining, 0.1))
                if not readable:
                    continue
                try:
                    chunk = os.read(master, 4096)
                except OSError as exc:
                    if exc.errno == errno.EIO:  # child exited and closed the pty
                        break
                    raise
                if not chunk:
                    break
                output.extend(chunk)
                if response is not None and not answered \
                        and CONFIRM_PROMPT.encode() in output:
                    os.write(master, response)
                    answered = True
            _, status = os.waitpid(pid, 0)
        except BaseException:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)
            raise
        finally:
            os.close(master)

        if timed_out:
            output.extend(b"\nPTY TEST TIMEOUT\n")
        returncode = 124 if timed_out else os.waitstatus_to_exitcode(status)
        return subprocess.CompletedProcess(args, returncode,
                                           output.decode("utf-8", "replace"), "")

    def reset_log(self):
        with self.world.lock:
            self.world.calls = []

    def log(self):
        with self.world.lock:
            return list(self.world.calls)

    def row(self, radarr_id=7):
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        r = con.execute("SELECT * FROM media_requests WHERE radarr_id=? ORDER BY id",
                        (radarr_id,)).fetchone()
        con.close()
        return dict(r) if r else None

    def close(self):
        for srv in self.servers:
            srv.shutdown()
            srv.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def shell_quote(s):
    import shlex
    return shlex.quote(s)


def fingerprint(out):
    m = FP_RE.search(out or "")
    return m.group(1) if m else None


def writes(calls):
    return [c for c in calls if c[1] not in SAFE]


def db_snapshot(path):
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT * FROM media_requests ORDER BY id").fetchall()
    finally:
        con.close()


def no_reannounce(fx, row):
    sent = []
    saved = (ma.tg_send, ma.bazarr_subtitle_status, ma.DB_PATH)
    ma.tg_send = lambda chat_id, text: sent.append((chat_id, text))
    ma.bazarr_subtitle_status = lambda req: "n/a"
    ma.DB_PATH = fx.db
    try:
        ma.mark_ready(row, "movie", ma.now_iso())
    finally:
        ma.tg_send, ma.bazarr_subtitle_status, ma.DB_PATH = saved
    return sent


# ---- scenarios ---------------------------------------------------------------
def scenario_whole_entry():
    print("\n== 1. default whole-entry delete pins every end state ==")
    with Fixture() as fx:
        plan = fx.run(TITLE)
        fp = fingerprint(plan.stdout)
        check("plan exits 0", plan.returncode == 0, plan.stderr[-300:])
        check("plan names the whole-entry mode",
              "whole entry + files + import exclusion" in plan.stdout)
        check("plan prints a 64-char fingerprint", fp is not None)

        fx.reset_log()
        r = fx.run(TITLE, ["--apply", "--yes", "--plan", fp])
        print(r.stdout.rstrip())
        log = fx.log()
        check("apply exits 0", r.returncode == 0, r.stderr[-400:])
        check("apply reports the complete read-back", "removed complete" in r.stdout)
        check("Radarr DELETE carries deleteFiles and addImportExclusion",
              ("radarr", "DELETE", "/api/v3/movie/7?deleteFiles=true&addImportExclusion=true")
              in log, log)

        st, _ = get(fx.rd_url + "/api/v3/movie/7", key=RD_KEY)
        check("GET /api/v3/movie/7 -> 404", st == 404, st)
        st, ex = get(fx.rd_url + "/api/v3/importlist/exclusion", key=RD_KEY)
        check("import exclusion present (tmdbId 1234)",
              st == 200 and any(str(e.get("tmdbId")) == "1234" for e in ex or []), ex)
        check("library file removed by Radarr deleteFiles",
              not os.path.exists(fx.movie_file))

        st, torrents = get(fx.qb_url + "/api/v2/torrents/info")
        check("torrent gone from qBittorrent", st == 200 and not torrents, torrents)
        check("torrent data removed with the torrent", not os.path.exists(fx.torrent_path))

        st, _ = get(fx.jf_url + "/Items/jf-1001", token=JF_TOKEN)
        check("Jellyfin item GET -> 404", st == 404, st)

        row = fx.row(7)
        check("assistant row state=removed", row is not None and row["state"] == "removed",
              row)
        check("announced_ready=1 and last_notified_state=removed",
              row is not None and row["announced_ready"] == 1
              and row["last_notified_state"] == "removed", row)
        check("removed_at stamped", bool(row and row.get("removed_at")), row)

        print("\n  -- re-run: a second apply is idempotent --")
        p2 = fx.run(TITLE)
        fp2 = fingerprint(p2.stdout)
        check("re-plan reports resume mode", "entry already absent; resume" in p2.stdout,
              p2.stdout[-300:])
        fx.reset_log()
        r2 = fx.run(TITLE, ["--apply", "--yes", "--plan", fp2])
        check("re-apply exits 0 and says already removed",
              r2.returncode == 0 and "already removed" in r2.stdout, r2.stderr[-300:])
        check("re-apply performs zero writes", not writes(fx.log()), writes(fx.log()))

        print("\n  -- the assistant must not re-announce the removed row --")
        still_active = any(r["id"] == row["id"] for r in ma.db_active())
        sent = no_reannounce(fx, row)
        check("mark_ready() on the removed row sends no Telegram message", sent == [], sent)
        print("  NOTE  pre-B3: db_active() still lists the removed row: %s; mark_ready() "
              "then sets state=%r. Closing this is subtask B3's job."
              % (still_active, fx.row(7)["state"]))


def scenario_file_only():
    print("\n== 2. --file-only keeps the entry, unmonitors, removes the rest ==")
    with Fixture() as fx:
        plan = fx.run(TITLE, ["--file-only"])
        fp = fingerprint(plan.stdout)
        check("plan names the file-only mode", "file-only + unmonitor" in plan.stdout)
        fx.reset_log()
        r = fx.run(TITLE, ["--file-only", "--apply", "--yes", "--plan", fp])
        print(r.stdout.rstrip())
        log = fx.log()
        check("apply exits 0", r.returncode == 0, r.stderr[-400:])
        check("apply reports the complete read-back", "removed complete" in r.stdout)
        check("Radarr moviefile DELETE and editor PUT were used",
              ("radarr", "DELETE", "/api/v3/moviefile/70") in log
              and ("radarr", "PUT", "/api/v3/movie/editor") in log, log)
        check("no import exclusion added in file-only mode",
              not any(c[2].startswith("/api/v3/movie/7?") for c in log), log)

        st, mv = get(fx.rd_url + "/api/v3/movie/7", key=RD_KEY)
        check("movie entry kept (GET -> 200)", st == 200, st)
        check("hasFile=false", isinstance(mv, dict) and mv.get("hasFile") is False, mv)
        check("monitored=false", isinstance(mv, dict) and mv.get("monitored") is False, mv)
        check("movieFile is gone", isinstance(mv, dict) and mv.get("movieFile") is None, mv)
        check("library file removed", not os.path.exists(fx.movie_file))

        st, torrents = get(fx.qb_url + "/api/v2/torrents/info")
        check("torrent gone from qBittorrent", st == 200 and not torrents, torrents)
        st, _ = get(fx.jf_url + "/Items/jf-1001", token=JF_TOKEN)
        check("Jellyfin item GET -> 404", st == 404, st)

        row = fx.row(7)
        check("assistant row state=removed, announced_ready=1",
              row is not None and row["state"] == "removed" and row["announced_ready"] == 1,
              row)

        p2 = fx.run(TITLE, ["--file-only"])
        fp2 = fingerprint(p2.stdout)
        check("re-plan after file-only exits 0 with a fingerprint",
              p2.returncode == 0 and fp2 is not None, p2.stderr[-300:])
        fx.reset_log()
        r2 = fx.run(TITLE, ["--file-only", "--apply", "--yes", "--plan", fp2])
        check("re-apply exits 0 with zero writes",
              r2.returncode == 0 and "already removed" in r2.stdout and not writes(fx.log()),
              r2.stdout[-300:])


def scenario_plan_is_read_only():
    print("\n== 3. plan mode issues only GET/HEAD and changes nothing ==")
    for extra in ([], ["--file-only"]):
        label = "file-only" if extra else "whole-entry"
        with Fixture() as fx:
            before = db_snapshot(fx.db)
            fx.reset_log()
            r = fx.run(TITLE, extra)
            calls = fx.log()
            check("%s plan exits 0" % label, r.returncode == 0, r.stderr[-300:])
            check("%s plan says nothing was written" % label,
                  "PLAN only" in r.stdout)
            check("%s plan made requests (log is not empty)" % label, len(calls) > 0)
            check("%s plan: zero mutating HTTP calls" % label,
                  not writes(calls), writes(calls))
            check("%s plan: DB snapshot unchanged" % label,
                  db_snapshot(fx.db) == before)
            check("%s plan: library file and torrent still present" % label,
                  os.path.exists(fx.movie_file) and os.path.exists(fx.torrent_path))


def scenario_ambiguous_title():
    print("\n== 4. ambiguous title refuses with zero writes ==")
    rocky = [movie(4, "Rocky II", 1979, 1247), movie(5, "Rocky III", 1982, 1248)]
    with Fixture(torrent=False, jf_item=False, row=False, extra_movies=rocky) as fx:
        before = db_snapshot(fx.db)
        fx.reset_log()
        p = fx.run("Rocky")
        check("plan refuses (non-zero)", p.returncode != 0, p.returncode)
        check("names the ambiguity", "ambiguous title" in p.stderr, p.stderr[-300:])
        check("lists both candidate ids", "id=4" in p.stderr and "id=5" in p.stderr,
              p.stderr[-300:])
        a = fx.run("Rocky", ["--apply", "--yes", "--plan", "0" * 64])
        check("apply refuses (non-zero)", a.returncode != 0, a.returncode)
        check("apply refuses for the same ambiguity", "ambiguous title" in a.stderr,
              a.stderr[-300:])
        check("zero mutating calls for both runs", not writes(fx.log()), writes(fx.log()))
        check("DB unchanged", db_snapshot(fx.db) == before)

        d = fx.run("Rocky", ["--id", "4"])
        check("--id 4 disambiguates and plans Rocky II",
              d.returncode == 0 and "Rocky II" in d.stdout, d.stderr[-300:])
        check("disambiguated plan is still read-only", not writes(fx.log()), writes(fx.log()))


def scenario_fingerprint_changed():
    print("\n== 5. fingerprint changed between plan and apply refuses ==")
    with Fixture() as fx:
        fp = fingerprint(fx.run(TITLE).stdout)
        # Radarr re-files the movie between plan and apply: the movieFile id changes.
        fx.world.movies[7]["movieFile"]["id"] = 71
        before = db_snapshot(fx.db)
        fx.reset_log()
        r = fx.run(TITLE, ["--apply", "--yes", "--plan", fp])
        check("apply refuses (non-zero)", r.returncode != 0, r.returncode)
        check("says the fingerprint changed", "plan fingerprint changed" in r.stderr,
              r.stderr[-300:])
        check("zero mutating calls", not writes(fx.log()), writes(fx.log()))
        check("DB unchanged", db_snapshot(fx.db) == before)
        check("library file and torrent still present",
              os.path.exists(fx.movie_file) and os.path.exists(fx.torrent_path))
        st, _ = get(fx.rd_url + "/api/v3/movie/7", key=RD_KEY)
        check("Radarr entry still present", st == 200, st)

        current = fingerprint(fx.run(TITLE).stdout)
        fx.reset_log()
        nc = fx.run(TITLE, ["--apply", "--plan", current])
        check("--apply without --yes is refused non-interactively",
              nc.returncode != 0 and "requires BOTH" in nc.stderr, nc.stderr[-300:])
        bad = fx.run(TITLE, ["--apply", "--yes", "--plan", "not-a-fingerprint"])
        check("malformed --plan is refused", bad.returncode != 0 and "64-character" in bad.stderr,
              bad.stderr[-300:])
        check("both refusals perform zero writes", not writes(fx.log()), writes(fx.log()))


def scenario_partial_failure_then_resume():
    print("\n== 6. a failed step exits non-zero, reports residue; a re-run finishes ==")
    with Fixture() as fx:
        fx.world.jf_fail_deletes = 1
        fp = fingerprint(fx.run(TITLE).stdout)
        r = fx.run(TITLE, ["--apply", "--yes", "--plan", fp])
        print(r.stdout.rstrip())
        print(r.stderr.rstrip())
        row_id = fx.row(7)["id"]
        check("apply exits 1", r.returncode == 1, r.returncode)
        check("reports the stopped removal", "removal stopped" in r.stderr, r.stderr[-300:])
        check("residue: Radarr entry absent", "Radarr: movie absent" in r.stdout, r.stdout[-400:])
        check("residue: torrent absent",
              "qBittorrent: hash=%s absent" % TORRENT_HASH in r.stdout, r.stdout[-400:])
        check("residue: Jellyfin item still present",
              "Jellyfin: id=jf-1001 still present" in r.stdout, r.stdout[-400:])
        check("residue: assistant row unchanged",
              "assistant row %d: state=found" % row_id in r.stdout, r.stdout[-400:])
        st, _ = get(fx.rd_url + "/api/v3/movie/7", key=RD_KEY)
        check("Radarr GET -> 404 after the partial run", st == 404, st)
        check("library file removed by the partial run", not os.path.exists(fx.movie_file))
        st, _ = get(fx.jf_url + "/Items/jf-1001", token=JF_TOKEN)
        check("Jellyfin item still present (GET -> 200)", st == 200, st)
        row = fx.row(7)
        check("assistant row NOT marked removed on partial failure",
              row["state"] == "found" and row["announced_ready"] == 0, row)

        stale = fx.run(TITLE, ["--apply", "--yes", "--plan", fp])
        check("the pre-failure plan is refused after the partial run",
              stale.returncode != 0 and "plan fingerprint changed" in stale.stderr,
              stale.stderr[-300:])

        p2 = fx.run(TITLE)
        fp2 = fingerprint(p2.stdout)
        check("re-plan shows the resume state", "entry already absent; resume" in p2.stdout,
              p2.stdout[-300:])
        fx.reset_log()
        r2 = fx.run(TITLE, ["--apply", "--yes", "--plan", fp2])
        log2 = fx.log()
        print(r2.stdout.rstrip())
        check("re-run exits 0", r2.returncode == 0, r2.stderr[-400:])
        check("re-run reports removed complete", "removed complete" in r2.stdout)
        check("re-run does not re-DELETE the Radarr entry",
              not any(c[1] == "DELETE" and c[2].startswith("/api/v3/movie/7") for c in log2),
              log2)
        check("re-run deletes the Jellyfin item",
              ("jellyfin", "DELETE", "/Items/jf-1001") in log2, log2)
        st, _ = get(fx.jf_url + "/Items/jf-1001", token=JF_TOKEN)
        check("Jellyfin item GET -> 404 after the re-run", st == 404, st)
        row = fx.row(7)
        check("assistant row removed after the re-run",
              row["state"] == "removed" and row["announced_ready"] == 1, row)
        st, ex = get(fx.rd_url + "/api/v3/importlist/exclusion", key=RD_KEY)
        check("import exclusion still present", st == 200 and len(ex or []) == 1, ex)


def scenario_torrent_already_absent():
    print("\n== 7. torrent already absent is noted, not fatal ==")
    with Fixture(torrent=False) as fx:
        fp = fingerprint(fx.run(TITLE).stdout)
        fx.reset_log()
        r = fx.run(TITLE, ["--apply", "--yes", "--plan", fp])
        print(r.stdout.rstrip())
        log = fx.log()
        check("apply exits 0", r.returncode == 0, r.stderr[-400:])
        check("notes the torrent is already absent",
              "no matching torrents (already absent)" in r.stdout)
        check("no torrent delete was attempted",
              not any(c[0] == "qbt" and c[2] == "/api/v2/torrents/delete" for c in log), log)
        check("the rest of the removal still completed", "removed complete" in r.stdout)
        st, _ = get(fx.rd_url + "/api/v3/movie/7", key=RD_KEY)
        check("Radarr GET -> 404", st == 404, st)
        st, _ = get(fx.jf_url + "/Items/jf-1001", token=JF_TOKEN)
        check("Jellyfin item GET -> 404", st == 404, st)
        row = fx.row(7)
        check("assistant row removed", row["state"] == "removed", row)


def scenario_active_download_refused():
    print("\n== 8. an active download refuses with zero writes ==")
    queue = [{"id": 555, "movieId": 7, "title": "Broken.Flowers.2005.1080p.BluRay",
              "status": "downloading", "trackedDownloadState": "downloading",
              "downloadId": "b" * 40}]
    with Fixture(queue=queue) as fx:
        fp = fingerprint(fx.run(TITLE).stdout)
        fx.reset_log()
        r = fx.run(TITLE, ["--apply", "--yes", "--plan", fp])
        check("apply refuses (non-zero)", r.returncode != 0, r.returncode)
        check("names the active download", "active download for this title (555" in r.stderr,
              r.stderr[-300:])
        check("zero mutating calls", not writes(fx.log()), writes(fx.log()))
        check("queue row still present", any(q["id"] == 555 for q in fx.world.queue))
        check("library file and torrent still present",
              os.path.exists(fx.movie_file) and os.path.exists(fx.torrent_path))


def scenario_tty_confirmation():
    print("\n== 9. pty: /dev/tty confirmation is reachable and fail-closed ==")
    with Fixture() as fx:
        fx.reset_log()
        r = fx.run_pty(TITLE, ["--apply"], response=b"yes\n", timeout=60)
        check("interactive prompt is reachable on a real pty", CONFIRM_PROMPT in r.stdout,
              r.stdout[-500:])
        check("literal yes applies interactively",
              r.returncode == 0 and "removed complete" in r.stdout, r.stdout[-500:])
        st, _ = get(fx.rd_url + "/api/v3/movie/7", key=RD_KEY)
        check("interactive apply really removed the Radarr entry", st == 404, st)

    with Fixture() as fx:
        before = db_snapshot(fx.db)
        fx.reset_log()
        r = fx.run_pty(TITLE, ["--apply"], response=b"YES\n", timeout=60)
        check("non-literal pty answer refuses", r.returncode != 0, r.returncode)
        check("non-literal answer reports zero writes",
              "confirmation was not exactly 'yes'; zero writes" in r.stdout, r.stdout[-500:])
        check("non-literal answer performs zero mutating calls",
              not writes(fx.log()), writes(fx.log()))
        check("non-literal answer leaves DB and files unchanged",
              db_snapshot(fx.db) == before and os.path.exists(fx.movie_file)
              and os.path.exists(fx.torrent_path))

    with Fixture() as fx:
        before = db_snapshot(fx.db)
        fx.reset_log()
        bare = fx.run_pty(TITLE, ["--apply", "--yes"], timeout=60)
        check("bare --yes refuses even on a TTY", bare.returncode != 0, bare.returncode)
        check("bare --yes names the mandatory fingerprint",
              "--yes requires --plan <fingerprint>" in bare.stdout, bare.stdout[-500:])
        check("bare --yes performs zero mutating calls", not writes(fx.log()), writes(fx.log()))

        no_tty = fx.run(TITLE, ["--apply"])
        check("no /dev/tty refuses interactive apply", no_tty.returncode != 0,
              no_tty.returncode)
        check("no /dev/tty requires --yes and --plan",
              "requires BOTH --yes and --plan" in no_tty.stderr, no_tty.stderr[-500:])
        check("both TTY-gate refusals leave DB and files unchanged",
              not writes(fx.log()) and db_snapshot(fx.db) == before
              and os.path.exists(fx.movie_file) and os.path.exists(fx.torrent_path),
              writes(fx.log()))


def scenario_no_bare_rm():
    print("\n== 10. static: no bare rm, every deletion goes through an API ==")
    src = open(REMOVE).read()
    code = [ln for ln in src.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    bare = [ln for ln in code if re.search(r"(^|[\s;&|(`])rm(\s|$)", ln)]
    check("no shell rm command outside comments", not bare, bare)
    native = [ln for ln in code if re.search(r"os\.(remove|unlink)|shutil\.rmtree|rmtree", ln)]
    check("no Python file removal in the script", not native, native)
    check("the script deletes only through DELETE calls",
          '"DELETE"' in src and "subprocess" in src)


SCENARIOS = [
    scenario_whole_entry,
    scenario_file_only,
    scenario_plan_is_read_only,
    scenario_ambiguous_title,
    scenario_fingerprint_changed,
    scenario_partial_failure_then_resume,
    scenario_torrent_already_absent,
    scenario_active_download_refused,
    scenario_tty_confirmation,
    scenario_no_bare_rm,
]

for fn in SCENARIOS:
    fn()

shutil.rmtree(_MA_SCRATCH, ignore_errors=True)
print("\n%d checks" % checks)
print("%s" % ("ALL PASS" if not fails else "%d FAILURE(S)" % fails))
sys.exit(1 if fails else 0)
