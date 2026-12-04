#!/usr/bin/env python3
"""Offline tests for the media-rename block (D2b) — no VM, no network, no root.

phase5_apply.sh embeds the PascalCase post-processing renamer as a Python
heredoc (`/usr/local/sbin/media-rename`). This test extracts that block by a
content marker (so it survives reordering), runs it against a fake Radarr on
127.0.0.1 and temp movie folders, and pins the properties that make an
on-disk rename plus Radarr update safe:

- the PascalCase transform, and no output name containing a space;
- PLAN (the default) renames nothing, calls nothing mutating, writes no map;
- APPLY renames folder, video and sidecars and updates Radarr (movie path and
  moviefile path + relativePath) with a read-back; the map is 0600 in a 0700
  dir; hardlinks survive;
- a rejected moviefile PUT falls back to RescanMovie, which is accepted only
  with a correct read-back (a hasFile=false or wrong relativePath must FAIL and
  roll the disk back);
- a failed Radarr movie PUT rolls the disk back before any moviefile call;
- a failed Radarr path restore is loud (radarr=restore_failed) and still rolls
  the disk back;
- a collision keeps the lowest id clean and gives the other -<tmdbId>;
- hasFile=false films are never touched; a second apply is a no-op;
- a missing old file or an existing target refuses without touching anything;
- the Radarr API key never appears in any stdout, stderr, log, map or file.

The script hardcodes absolute paths as defaults. This test copies the block to
a temp file and rewrites ONLY those default literals to temp paths, asserting
each occurs exactly once. It rewrites constants, not logic.

Known bugs are pinned as XFAIL: the suite still passes while the bug exists,
and the entry FAILS once the bug is fixed so it gets promoted to a hard check.

Run:  python3 tests/test_media_rename.py
"""
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, HTTPServer

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "phase5_apply.sh")
MARKER = "D2b — post-processing PascalCase renamer. Stdlib only."
KEY = "SENTINEL-radarr-key-rn-4b71e0c9"

fails = 0
checks = 0
known = 0
TMPDIRS = []
TEXTS = []          # every artifact text a run left behind (for the key check)
KEY_ON_WIRE = []    # runs that really sent the key (guards the key check)

Run = namedtuple("Run", "rc out err calls")
MOVIE_RE = re.compile(r"^/api/v3/movie/(\d+)$")
MOVIEFILE_RE = re.compile(r"^/api/v3/moviefile/(\d+)$")
COMMAND_RE = re.compile(r"^/api/v3/command/(\d+)$")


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


def block():
    src = open(SRC, encoding="utf-8").read()
    for b in re.findall(r"<<'MEDRENAMEEOF'\n(.*?)\nMEDRENAMEEOF\n", src, re.S):
        if MARKER in b:
            return b
    sys.exit("no embedded block matches marker %r" % MARKER)


def rewrite(src, d):
    # Rewrites constants, not logic: each default literal must occur exactly once.
    subs = [
        ('LOG = "/var/log/media-research.log"',
         "LOG = %s" % json.dumps(os.path.join(d, "shared-media-research.log"))),
        ('"/var/lib/media-rename"', json.dumps(os.path.join(d, "state"))),
        ('"/var/log/media-rename.log"', json.dumps(os.path.join(d, "media-rename.log"))),
        ('"/data/config/radarr/config.xml"', json.dumps(os.path.join(d, "config.xml"))),
    ]
    for old, new in subs:
        assert src.count(old) == 1, "constant not found exactly once: %s" % old
        src = src.replace(old, new)
    return src


def load_pascal_module():
    d = tempfile.mkdtemp(prefix="mrn-mod-")
    TMPDIRS.append(d)
    path = os.path.join(d, "media_rename.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(rewrite(block(), d))
    spec = importlib.util.spec_from_file_location("media_rename_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def puts(calls):
    return [c for c in calls if c[0] == "PUT"]


def posts(calls):
    return [c for c in calls if c[0] == "POST"]


def put_to(calls, path):
    # the LAST PUT to a path: a restore comes after the forward rename
    bodies = [c[3] for c in calls if c[0] == "PUT" and c[1] == path]
    return bodies[-1] if bodies else None


class FakeRadarr(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self, method):
        srv = self.server
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8") if n else ""
        body = json.loads(raw) if raw else None
        srv.calls.append((method, self.path, self.headers.get("X-Api-Key"), body))
        if srv.fault:
            code = srv.fault(method, self.path, body)
            if code:
                return self._reply(code, {"message": "injected"})
        p = self.path
        if method == "GET":
            if p == "/api/v3/movie":
                return self._reply(200, [srv.movies[i] for i in sorted(srv.movies)])
            if p == "/api/v3/system/status":
                return self._reply(200, {"version": "5.20.2"})
            mm = MOVIE_RE.match(p)
            if mm and int(mm.group(1)) in srv.movies:
                return self._reply(200, srv.movies[int(mm.group(1))])
            mc = COMMAND_RE.match(p)
            if mc and int(mc.group(1)) in srv.commands:
                return self._reply(200, srv.commands[int(mc.group(1))])
            return self._reply(404, {"message": "no route"})
        if method == "PUT":
            mm = MOVIE_RE.match(p)
            if mm and int(mm.group(1)) in srv.movies:
                m = srv.movies[int(mm.group(1))]
                m["path"] = body["path"]
                return self._reply(200, m)
            mf = MOVIEFILE_RE.match(p)
            if mf:
                for m in srv.movies.values():
                    f = m.get("movieFile")
                    if f and f["id"] == int(mf.group(1)):
                        f["path"] = body["path"]
                        f["relativePath"] = body["relativePath"]
                        return self._reply(200, f)
            return self._reply(404, {"message": "no route"})
        if method == "POST" and p == "/api/v3/command":
            cid = 41 + len(srv.commands)
            srv.commands[cid] = {"id": cid, "status": "completed"}
            if body.get("name") == "RescanMovie" and srv.on_rescan:
                srv.on_rescan(srv, srv.movies[body["movieId"]])
            return self._reply(201, {"id": cid, "name": body.get("name")})
        return self._reply(404, {"message": "no route"})

    def do_GET(self):
        self._handle("GET")

    def do_PUT(self):
        self._handle("PUT")

    def do_POST(self):
        self._handle("POST")


def build_movie(lib, s):
    folder = os.path.join(lib, s["folder"])
    m = {"id": s["id"], "title": s["title"], "year": s["year"],
         "tmdbId": s["tmdb"], "path": folder,
         "hasFile": s.get("hasFile", True),
         "monitored": s.get("monitored", True)}
    if m["hasFile"]:
        m["movieFile"] = {
            "id": 100 + s["id"], "relativePath": s["bn"],
            "path": os.path.join(folder, s["bn"]),
            "quality": {"quality": {"id": 1, "name": s.get("quality", "Bluray-1080p")},
                        "revision": {"version": 1, "real": 0, "isRepack": False}}}
    return m


def make_files(lib, s):
    folder = os.path.join(lib, s["folder"])
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, s["bn"]), "w") as f:
        f.write("VIDEO %d" % s["id"])
    for sc in s.get("sidecars", []):
        with open(os.path.join(folder, sc), "w") as f:
            f.write("SUB")
    with open(os.path.join(folder, "folder.jpg"), "w") as f:
        f.write("IMG")


class Env:
    def __init__(self, specs, fault=None, on_rescan=None):
        self.d = tempfile.mkdtemp(prefix="mrn-")
        TMPDIRS.append(self.d)
        self.lib = os.path.join(self.d, "movies")
        self.state = os.path.join(self.d, "state")
        self.log = os.path.join(self.d, "media-rename.log")
        self.cfg = os.path.join(self.d, "config.xml")
        self.script = os.path.join(self.d, "media-rename.py")
        os.makedirs(self.lib)
        with open(self.cfg, "w") as f:
            f.write("<Config><ApiKey>%s</ApiKey></Config>" % KEY)
        with open(self.script, "w", encoding="utf-8") as f:
            f.write(rewrite(block(), self.d))
        movies = {}
        for s in specs:
            movies[s["id"]] = build_movie(self.lib, s)
            if s.get("on_disk", True):
                make_files(self.lib, s)
        srv = HTTPServer(("127.0.0.1", 0), FakeRadarr)
        srv.movies = movies
        srv.calls = []
        srv.commands = {}
        srv.fault = fault
        srv.on_rescan = on_rescan
        srv.lib = self.lib
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.srv = srv
        self.url = "http://127.0.0.1:%d" % srv.server_address[1]

    def path(self, *parts):
        return os.path.join(self.lib, *parts)

    def run(self, *args):
        self.srv.calls = []
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        env.update({"MEDIA_RENAME_STATE": self.state,
                    "MEDIA_RENAME_LOG": self.log,
                    "MEDIA_RENAME_RADARR_CFG": self.cfg,
                    "MEDIA_RENAME_RADARR_URL": self.url})
        r = subprocess.run([sys.executable, self.script, *args], capture_output=True,
                           text=True, env=env, cwd=self.d, timeout=120)
        run = Run(r.returncode, r.stdout, r.stderr, list(self.srv.calls))
        if any(c[2] == KEY for c in run.calls):
            KEY_ON_WIRE.append(1)
        TEXTS.append(self.artifacts(run))
        return run

    def artifacts(self, run):
        chunks = [run.out, run.err]
        for root, _, files in os.walk(self.d):
            for f in files:
                p = os.path.join(root, f)
                if p in (self.cfg, self.script):
                    continue
                chunks.append(open(p, "rb").read().decode("utf-8", "replace"))
        return "\n".join(chunks)

    def tree(self):
        out = []
        for root, dirs, files in os.walk(self.lib):
            for n in dirs:
                out.append(os.path.relpath(os.path.join(root, n), self.lib) + "/")
            for n in files:
                out.append(os.path.relpath(os.path.join(root, n), self.lib))
        return sorted(out)

    def map(self):
        p = os.path.join(self.state, "last-map.json")
        return json.load(open(p)) if os.path.exists(p) else None

    def map_text(self):
        p = os.path.join(self.state, "last-map.json")
        return open(p).read() if os.path.exists(p) else None

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def read_log(env):
    return open(env.log).read() if os.path.exists(env.log) else ""


def sidecars_old(env):
    return [env.path(BF["folder"], s) for s in BF["sidecars"]]


def bf_rolled_back(env):
    # the disk is back where it started: old folder, old video, old sidecars
    old_ok = os.path.isfile(env.path(BF["folder"], BF["bn"])) and \
        all(os.path.isfile(p) for p in sidecars_old(env))
    return old_ok and not os.path.exists(env.path(BF_NEW_FOLDER))


# ------------------------------------------------------------- fixtures --
BF = {"id": 7, "title": "Broken Flowers", "year": 2005, "tmdb": 308,
      "folder": "Broken Flowers (2005)",
      "bn": "Broken Flowers (2005) Bluray-1080p.mp4",
      "sidecars": ["Broken Flowers (2005) Bluray-1080p.es.srt",
                   "Broken Flowers (2005) Bluray-1080p.es-MX.hi.srt"]}
BF_NEW_FOLDER = "BrokenFlowers2005"
BF_NEW_BN = "BrokenFlowers2005.Bluray-1080p.mp4"

BOLA = {"id": 6, "title": "LA BOLA NEGRA", "year": 2026, "tmdb": 1422041,
        "folder": "LA BOLA NEGRA (2026)",
        "bn": "LA BOLA NEGRA (2026) WEBRip-1080p.mp4", "quality": "WEBRip-1080p",
        "sidecars": ["LA BOLA NEGRA (2026) WEBRip-1080p.es.hi.srt"]}
FERRIS = {"id": 2, "title": "Ferris Bueller's Day Off", "year": 1986, "tmdb": 9377,
          "folder": "Ferris Bueller's Day Off (1986)",
          "bn": "Ferris Bueller's Day Off (1986) Bluray-1080p.mkv",
          "hasFile": False, "monitored": False, "sidecars": []}
BREAK = {"id": 3, "title": "The Breakfast Club", "year": 1985, "tmdb": 2108,
         "folder": "The Breakfast Club (1985)",
         "bn": "The Breakfast Club (1985) Bluray-1080p.mkv",
         "hasFile": False, "monitored": False, "sidecars": []}
ROCKY4 = {"id": 4, "title": "Rocky II", "year": 1982, "tmdb": 1366,
          "folder": "Rocky II (1982)", "bn": "Rocky II (1982) Bluray-1080p.mkv"}
ROCKY9 = {"id": 9, "title": "Rocky II", "year": 1982, "tmdb": 9999,
          "folder": "Rocky II (1982) dup",
          "bn": "Rocky II (1982) dup Bluray-1080p.mkv"}
GHOST = {"id": 12, "title": "Ghost Film", "year": 2001, "tmdb": 12,
         "folder": "Ghost Film (2001)", "bn": "Ghost Film (2001) Bluray-1080p.mkv",
         "on_disk": False, "sidecars": []}
ALL_FIXTURES = [BF, BOLA, FERRIS, BREAK]


# ------------------------------------------------------- rescan behaviours --
def rejected_moviefile(code):
    def fault(m, p, b):
        if m == "PUT" and p.startswith("/api/v3/moviefile/"):
            return code
        return None
    return fault


def rescan_good(srv, m):
    mf = m["movieFile"]
    mf["path"] = os.path.join(srv.lib, BF_NEW_FOLDER, BF_NEW_BN)
    mf["relativePath"] = BF_NEW_BN


def rescan_nofile(srv, m):
    # the file looks right; only hasFile=false may fail the rescan
    mf = m["movieFile"]
    mf["path"] = os.path.join(srv.lib, BF_NEW_FOLDER, BF_NEW_BN)
    mf["relativePath"] = BF_NEW_BN
    m["hasFile"] = False


def rescan_wrong_rel(srv, m):
    mf = m["movieFile"]
    mf["path"] = os.path.join(srv.lib, BF["folder"], BF["bn"])
    mf["relativePath"] = BF["bn"]


def rescan_path_ok_rel_wrong(srv, m):
    mf = m["movieFile"]
    mf["path"] = os.path.join(srv.lib, BF_NEW_FOLDER, BF_NEW_BN)
    mf["relativePath"] = BF["bn"]


def fault_movie_put_new(m, p, b):
    if m == "PUT" and p.startswith("/api/v3/movie/") and isinstance(b, dict) \
            and str(b.get("path", "")).endswith("/" + BF_NEW_FOLDER):
        return 500
    return None


def fault_mf_and_restore(m, p, b):
    if m != "PUT" or not isinstance(b, dict):
        return None
    if p.startswith("/api/v3/moviefile/"):
        return 404
    if p.startswith("/api/v3/movie/") and str(b.get("path", "")).endswith("/" + BF["folder"]):
        return 500
    return None


# ------------------------------------------------------------------ tests --
print("== PascalCase transform (loaded from the shipped block) ==")
mod = load_pascal_module()
CASES = [("LA BOLA NEGRA", "2026", "LABOLANEGRA2026"),
         ("Rocky II", "1982", "RockyII1982"),
         ("Se7en", "1995", "Se7en1995"),
         ("\u00c1ngeles", "2020", "\u00c1ngeles2020"),
         ("El Ni\u00f1o", "2016", "ElNi\u00f1o2016"),
         ("Die Hard 4.0", "2007", "DieHard402007")]
for title, year, want in CASES:
    got = mod.pascal(title, year)
    check("pascal(%r, %s) == %r" % (title, year, want), got == want, repr(got))
    check("pascal(%r) output has no space" % title, " " not in got, repr(got))

print("\n== Revision semantics: version 1 = normal, version 2+ = Proper ==")
# revision.version 1 is the Radarr default for a NORMAL release; it must NOT
# produce a .Proper suffix. Only version > 1 (a real re-release) adds .Proper.
mf_normal = {"quality": {"quality": {"name": "Bluray-1080p"},
                         "revision": {"version": 1, "real": 0, "isRepack": False}}}
mf_proper = {"quality": {"quality": {"name": "Bluray-1080p"},
                         "revision": {"version": 2, "real": 0, "isRepack": False}}}
mf_v3 = {"quality": {"quality": {"name": "WEBRip-1080p"},
                     "revision": {"version": 3, "real": 0, "isRepack": False}}}
got_normal = mod.target_file_name("BrokenFlowers2005", mf_normal, "mp4")
got_proper = mod.target_file_name("BrokenFlowers2005", mf_proper, "mp4")
got_v3 = mod.target_file_name("SomeFilm2020", mf_v3, "mkv")
check("revision 1 (normal) -> no Proper suffix",
      got_normal == "BrokenFlowers2005.Bluray-1080p.mp4", repr(got_normal))
check("revision 2 (Proper) -> .Proper with dot separator",
      got_proper == "BrokenFlowers2005.Bluray-1080p.Proper.mp4", repr(got_proper))
check("revision 3 -> .Proper suffix",
      got_v3 == "SomeFilm2020.WEBRip-1080p.Proper.mkv", repr(got_v3))
check("normal release has no space in any component",
      " " not in got_normal, repr(got_normal))
check("Proper release has no space in any component",
      " " not in got_proper, repr(got_proper))

print("\n== PLAN is the default: no rename, GET only, no map ==")
env = Env(ALL_FIXTURES)
before = env.tree()
r = env.run()
check("plan exits 0", r.rc == 0, r.err)
check("plan sends only GET requests", bool(r.calls) and all(c[0] == "GET" for c in r.calls),
      r.calls)
check("plan leaves the disk tree byte-for-byte listing unchanged", env.tree() == before)
check("plan writes no map and creates no state dir", not os.path.exists(env.state))
check("plan logs the BF old->new pair",
      "action=plan id=7 old=%s new=%s" % (env.path(BF["folder"], BF["bn"]),
                                          env.path(BF_NEW_FOLDER, BF_NEW_BN)) in r.out,
      r.out)
check("plan counts two renames and skips nothing", "renamed=2 skipped=0 failed=0" in r.out,
      r.out)
r2 = env.run("--movie", "6")
check("--movie 6 limits the plan to movie 6",
      "action=plan id=6" in r2.out and not re.search(r"\bid=7\b", r2.out), r2.out)
check("--movie plan is still GET-only", all(c[0] == "GET" for c in r2.calls), r2.calls)
env.close()

print("\n== APPLY renames folder, video and sidecars; Radarr follows ==")
env = Env(ALL_FIXTURES)
old_video = env.path(BF["folder"], BF["bn"])
torrent_dir = os.path.join(env.d, "torrents")
os.makedirs(torrent_dir)
torrent = os.path.join(torrent_dir, "Broken.Flowers.2005.mp4")
os.link(old_video, torrent)
ino = os.stat(old_video).st_ino
r = env.run("--apply")
new_f = env.path(BF_NEW_FOLDER)
new_video = os.path.join(new_f, BF_NEW_BN)
check("apply exits 0", r.rc == 0, r.err)
check("old Broken Flowers folder is gone", not os.path.exists(env.path(BF["folder"])))
check("new folder holds the renamed video", os.path.isfile(new_video))
check("both BF sidecars renamed beside the video",
      os.path.isfile(os.path.join(new_f, "BrokenFlowers2005.Bluray-1080p.es.srt"))
      and os.path.isfile(os.path.join(new_f, "BrokenFlowers2005.Bluray-1080p.es-MX.hi.srt")))
check("folder.jpg moves with the folder", os.path.isfile(os.path.join(new_f, "folder.jpg")))
check("hardlink survives the rename (same inode, nlink 2)",
      os.stat(new_video).st_ino == ino and os.stat(torrent).st_nlink == 2)
bola_f = env.path("LABOLANEGRA2026")
check("LA BOLA NEGRA folder, video and sidecar are PascalCase",
      os.path.isfile(os.path.join(bola_f, "LABOLANEGRA2026.WEBRip-1080p.mp4"))
      and os.path.isfile(os.path.join(bola_f, "LABOLANEGRA2026.WEBRip-1080p.es.hi.srt")))
renamed_paths = [p for p in env.tree() if p.startswith(("BrokenFlowers2005", "LABOLANEGRA2026"))]
check("no renamed path contains a space", renamed_paths and all(" " not in p for p in renamed_paths),
      renamed_paths)
calls_put = puts(r.calls)
check("exactly four PUTs: two movies, two moviefiles",
      sorted(c[1] for c in calls_put) == sorted(["/api/v3/movie/7", "/api/v3/movie/6",
                                                  "/api/v3/moviefile/107",
                                                  "/api/v3/moviefile/106"]),
      [c[1] for c in calls_put])
mv = put_to(r.calls, "/api/v3/movie/7")
check("PUT movie/7 carries the new folder path", mv and mv.get("path") == new_f, mv)
mf = put_to(r.calls, "/api/v3/moviefile/107")
check("PUT moviefile/107 carries new path and relativePath",
      mf and mf.get("path") == new_video and mf.get("relativePath") == BF_NEW_BN, mf)
check("happy path never posts a RescanMovie", not posts(r.calls), posts(r.calls))
check("Radarr read-back: movie 7 and its moviefile point at the new names",
      env.srv.movies[7]["path"] == new_f
      and env.srv.movies[7]["movieFile"]["path"] == new_video
      and env.srv.movies[7]["movieFile"]["relativePath"] == BF_NEW_BN)
check("movies with hasFile=false are never touched (no PUT, file kept)",
      not any(re.match(r"/api/v3/movie(file)?/(2|3)$", c[1]) for c in calls_put)
      and os.path.isfile(env.path(FERRIS["folder"], FERRIS["bn"])))
check("the log names neither unmonitored film", not re.search(r"\bid=(2|3)\b", r.out), r.out)
check("apply logs radarr=ok for movie 7", "action=rename id=7" in r.out and "radarr=ok" in r.out,
      r.out)
m1 = env.map()
check("map holds an ok entry for 7 and 6", m1 and m1["7"]["status"] == "ok"
      and m1["6"]["status"] == "ok", m1)
check("map records the new video path", m1 and m1["7"]["new_file"] == new_video, m1)
check("map file is 0600", mode(os.path.join(env.state, "last-map.json")) == 0o600)
check("state dir is 0700", mode(env.state) == 0o700, oct(mode(env.state)))
check("log file is 0600", mode(env.log) == 0o600, oct(mode(env.log)))
tree_after = env.tree()
map_after = env.map_text()

r2 = env.run("--apply")
check("second apply exits 0", r2.rc == 0, r2.err)
check("second apply reports already-renamed for both films",
      r2.out.count("reason=already-renamed") == 2, r2.out)
check("second apply sends only GET requests", all(c[0] == "GET" for c in r2.calls), r2.calls)
check("second apply changes nothing on disk or in the map",
      env.tree() == tree_after and env.map_text() == map_after)
check("second apply counts 0 renamed, 2 skipped", "renamed=0 skipped=2 failed=0" in r2.out,
      r2.out)
env.close()

print("\n== moviefile PUT rejected -> RescanMovie completes with a correct read-back ==")
for code in (404, 405):
    env = Env([BF], fault=rejected_moviefile(code), on_rescan=rescan_good)
    r = env.run("--movie", "7", "--apply")
    cmd = posts(r.calls)
    check("moviefile PUT %d: apply exits 0" % code, r.rc == 0, r.err)
    check("moviefile PUT %d: RescanMovie posted for movie 7" % code,
          cmd and cmd[0][3] == {"name": "RescanMovie", "movieId": 7}, cmd)
    check("moviefile PUT %d: the command was polled" % code,
          any(c[0] == "GET" and c[1].startswith("/api/v3/command/") for c in r.calls))
    check("moviefile PUT %d: logs radarr=rescanned" % code, "radarr=rescanned" in r.out, r.out)
    check("moviefile PUT %d: disk renamed" % code,
          os.path.isfile(env.path(BF_NEW_FOLDER, BF_NEW_BN)) and not
          os.path.exists(env.path(BF["folder"])))
    check("moviefile PUT %d: map entry ok" % code,
          (env.map() or {}).get("7", {}).get("status") == "ok", env.map())
    env.close()

print("\n== RescanMovie completes but hasFile=false -> FAIL, disk and path rolled back ==")
env = Env([BF], fault=rejected_moviefile(405), on_rescan=rescan_nofile)
r = env.run("--movie", "7", "--apply")
check("hasFile=false after rescan: exits non-zero", r.rc != 0, r.rc)
check("hasFile=false after rescan: disk rolled back to the old folder", bf_rolled_back(env),
      env.tree())
check("hasFile=false after rescan: Radarr movie path restored to the old folder",
      env.srv.movies[7]["path"] == env.path(BF["folder"]), env.srv.movies[7]["path"])
check("hasFile=false after rescan: restore PUT carried the old path",
      (put_to(r.calls, "/api/v3/movie/7") or {}).get("path") == env.path(BF["folder"]))
check("hasFile=false after rescan: logs rolled_back=1 radarr=restored",
      "rolled_back=1 radarr=restored" in r.out, r.out)
check("hasFile=false after rescan: no ok entry in the map",
      (env.map() or {}).get("7", {}).get("status") != "ok", env.map())
env.close()

print("\n== RescanMovie completes with a wrong relativePath and path -> FAIL, rolled back ==")
env = Env([BF], fault=rejected_moviefile(405), on_rescan=rescan_wrong_rel)
r = env.run("--movie", "7", "--apply")
check("wrong relativePath: exits non-zero", r.rc != 0, r.rc)
check("wrong relativePath: disk rolled back", bf_rolled_back(env), env.tree())
check("wrong relativePath: Radarr movie path restored",
      env.srv.movies[7]["path"] == env.path(BF["folder"]), env.srv.movies[7]["path"])
env.close()

print("\n== RescanMovie completes with a correct path but wrong relativePath -> FAIL, rolled back ==")
env = Env([BF], fault=rejected_moviefile(405), on_rescan=rescan_path_ok_rel_wrong)
r = env.run("--movie", "7", "--apply")
check("correct path, wrong relativePath: exits non-zero", r.rc != 0, r.rc)
check("correct path, wrong relativePath: disk rolled back", bf_rolled_back(env), env.tree())
check("correct path, wrong relativePath: Radarr movie path restored",
      env.srv.movies[7]["path"] == env.path(BF["folder"]), env.srv.movies[7]["path"])
check("correct path, wrong relativePath: no ok entry in the map",
      (env.map() or {}).get("7", {}).get("status") != "ok", env.map())
env.close()

print("\n== Radarr movie PUT fails -> disk rolled back, no moviefile call ==")
env = Env([BF], fault=fault_movie_put_new)
r = env.run("--movie", "7", "--apply")
check("movie PUT 500: exits non-zero", r.rc != 0, r.rc)
check("movie PUT 500: disk rolled back", bf_rolled_back(env), env.tree())
check("movie PUT 500: no moviefile PUT and no RescanMovie",
      not any(c[1].startswith("/api/v3/moviefile/") for c in r.calls) and not posts(r.calls),
      r.calls)
check("movie PUT 500: Radarr path restored to the old folder",
      env.srv.movies[7]["path"] == env.path(BF["folder"]), env.srv.movies[7]["path"])
check("movie PUT 500: logs rolled_back=1 radarr=restored",
      "rolled_back=1 radarr=restored" in r.out, r.out)
check("movie PUT 500: no successful map entry",
      (env.map() or {}).get("7", {}).get("status") != "ok", env.map())
check("movie PUT 500: summary counts one failure", "failed=1" in r.out, r.out)
env.close()

print("\n== moviefile PUT fails AND Radarr path restore fails -> loud restore_failed ==")
env = Env([BF], fault=fault_mf_and_restore)
r = env.run("--movie", "7", "--apply")
check("restore failed: exits non-zero", r.rc != 0, r.rc)
check("restore failed: log says radarr=restore_failed",
      "radarr=restore_failed" in read_log(env), read_log(env))
check("restore failed: disk is still rolled back", bf_rolled_back(env), env.tree())
check("restore failed: map records rolled_back with restore_failed",
      (env.map() or {}).get("7", {}).get("status") == "rolled_back"
      and (env.map() or {}).get("7", {}).get("radarr_restore") == "restore_failed",
      env.map())
check("restore failed: Radarr still points at the new folder (operator must fix)",
      env.srv.movies[7]["path"].endswith("/" + BF_NEW_FOLDER), env.srv.movies[7]["path"])
env.close()

print("\n== collision: lowest id keeps the clean name, the other gets -<tmdbId> ==")
env = Env([ROCKY4, ROCKY9])
r = env.run("--apply")
check("collision apply exits 0", r.rc == 0, r.err)
check("lowest id 4 keeps RockyII1982",
      os.path.isfile(env.path("RockyII1982", "RockyII1982.Bluray-1080p.mkv")))
check("id 9 gets RockyII1982-9999",
      os.path.isfile(env.path("RockyII1982-9999", "RockyII1982-9999.Bluray-1080p.mkv")))
check("Radarr paths match the disk for both",
      env.srv.movies[4]["path"] == env.path("RockyII1982")
      and env.srv.movies[9]["path"] == env.path("RockyII1982-9999"),
      [env.srv.movies[4]["path"], env.srv.movies[9]["path"]])
env.close()

print("\n== missing old file: skipped; existing target: refused, nothing touched ==")
env = Env([GHOST])
r = env.run("--apply")
check("missing old file: exits 0", r.rc == 0, r.err)
check("missing old file: no PUT or POST", not r.calls or all(c[0] == "GET" for c in r.calls),
      r.calls)
check("missing old file: counted as skipped", "renamed=0 skipped=1 failed=0" in r.out, r.out)
env.close()

env = Env([BF])
target = env.path(BF_NEW_FOLDER)
os.makedirs(target)
with open(os.path.join(target, "keep.txt"), "w") as f:
    f.write("someone else's")
r = env.run("--movie", "7", "--apply")
check("existing target: exits non-zero", r.rc != 0, r.rc)
check("existing target: old folder and video untouched",
      os.path.isfile(env.path(BF["folder"], BF["bn"])) and all(os.path.isfile(p) for p in sidecars_old(env)))
check("existing target: pre-existing target untouched", os.listdir(target) == ["keep.txt"],
      os.listdir(target))
check("existing target: no PUT or POST", not puts(r.calls) and not posts(r.calls), r.calls)
check("existing target: log says target already exists", "target already exists" in read_log(env),
      read_log(env))
env.close()

print("\n== the API key never appears in any artifact ==")
leaked = [i for i, t in enumerate(TEXTS) if KEY in t]
check("no stdout, stderr, log, map, state or file leaks the key (%d runs scanned)" % len(TEXTS),
      not leaked, leaked)
check("the key was really sent on the wire (not a vacuous pass)", bool(KEY_ON_WIRE))

for d in TMPDIRS:
    shutil.rmtree(d, ignore_errors=True)

print("\n%d checks, %d known bug(s) pinned as XFAIL" % (checks, known))
print("%s" % ("ALL PASS" if not fails else "%d FAILURE(S)" % fails))
sys.exit(1 if fails else 0)
