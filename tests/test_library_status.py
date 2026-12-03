#!/usr/bin/env python3
"""Offline tests for library_status.sh — no VM, no containers, no network.

The script embeds Python blocks inside bash heredocs. This test extracts each
block by a content marker (so it survives reordering), feeds it fixtures, and
checks both the printed evidence and the final verdict.

Why fixtures and not the live stack: every verdict branch must be provable
without a download in flight. The branch that matters most is STUCK (Radarr
queued a release, the download client never took it) — that is the state that
cost a live debugging session on 2026-11-19.

Run:  python3 tests/test_library_status.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "..", "library_status.sh")

fails = 0


def check(label, cond, detail=""):
    global fails
    if cond:
        print("  PASS  %s" % label)
    else:
        fails += 1
        print("  FAIL  %s %s" % (label, detail))


def blocks():
    src = open(SRC).read()
    return re.findall(r"<<'PY'\n(.*?)\nPY", src, re.S)


def block(marker):
    for b in blocks():
        if marker in b:
            return b
    sys.exit("no embedded block matches marker %r" % marker)


def run(block_text, args, env_extra=None, stdin_text=None):
    d = tempfile.mkdtemp()
    script = os.path.join(d, "block.py")
    open(script, "w").write(block_text)
    env = dict(os.environ)
    env.update(env_extra or {})
    return subprocess.run([sys.executable, script] + args, input=stdin_text,
                          capture_output=True, text=True, env=env)


def write_json(d, name, obj):
    p = os.path.join(d, name)
    json.dump(obj, open(p, "w"))
    return p


# ---------------------------------------------------------------- fixtures --
MOVIE = {
    "id": 3, "title": "The Breakfast Club", "year": 1985, "monitored": True,
    "status": "released", "hasFile": False, "sizeOnDisk": 0,
    "path": "/data/media/movies/The Breakfast Club (1985)",
    "quality": {"quality": {"name": "Bluray-1080p"}},
    "movieFile": None,
}
MOVIE_FILE = dict(MOVIE, hasFile=True, sizeOnDisk=15_000_000_000,
                  movieFile={"relativePath": "The Breakfast Club (1985) Bluray-1080p.mkv",
                             "size": 15_000_000_000})
QUEUE_STUCK = {"records": [{
    "id": 55, "movieId": 3, "status": "downloadClientUnavailable",
    "trackedDownloadState": "-", "size": 7_170_000_000,
    "sizeleft": 7_170_000_000, "timeleft": "00:29:08", "errorMessage": None}]}
QUEUE_DL = {"records": [{
    "id": 56, "movieId": 3, "status": "downloading",
    "trackedDownloadState": "downloading", "size": 15_000_000_000,
    "sizeleft": 6_000_000_000, "timeleft": "00:21:33", "errorMessage": None}]}
TORRENT = [{"name": "The.Breakfast.Club.1985.1080p.BluRay", "state": "downloading",
            "progress": 0.6, "size": 15_000_000_000, "category": "radarr",
            "save_path": "/data/torrents/movies", "eta": 1293}]
TORRENT_OLD = [dict(TORRENT[0], save_path="/data/torrents")]
VM_FILE = {"base": "http://192.168.122.10:8096",
           "files": [{"path": "/data/media/movies/The Breakfast Club (1985)/"
                              "The Breakfast Club (1985) Bluray-1080p.mkv",
                      "size": 15_000_000_000, "mtime": "2026-11-19 22:10"},
                     {"path": "/data/media/movies/The Breakfast Club (1985)/"
                              "The Breakfast Club (1985) Bluray-1080p.en.srt",
                      "size": 120_000, "mtime": "2026-11-19 22:10"}],
           "items": []}
VM_ITEM = {"name": "The Breakfast Club", "year": 1985,
           "path": "/data/media/movies/The Breakfast Club (1985)/"
                   "The Breakfast Club (1985) Bluray-1080p.mkv",
           "runtime_min": 97, "sources": 1}
CLIENT = {"id": 1, "name": "qBittorrent", "implementation": "QBittorrent",
          "enable": True,
          "fields": [{"name": "host", "value": "192.168.122.10"},
                     {"name": "port", "value": 8080},
                     {"name": "useSsl", "value": False},
                     {"name": "urlBase", "value": None},
                     {"name": "username", "value": "admin"},
                     {"name": "password", "value": "********"},
                     {"name": "movieCategory", "value": "radarr"}]}

# fix 92 — the live bug of 2026-12-02: "A Poet" was downloaded as "Un Poeta",
# so the title matcher found nothing and the verdict cried STUCK while the
# torrent was 100% done. The fake hash below is a made-up 40-char hex string
# (nothing real is printed or stored anywhere).
POET = {"id": 5, "title": "A Poet", "year": 2025, "monitored": True,
        "status": "released", "hasFile": False, "sizeOnDisk": 0,
        "path": "/data/media/movies/A Poet (2025)",
        "quality": {"quality": {"name": "Bluray-1080p"}},
        "movieFile": None}
POET_HASH = "0123456789abcdef0123456789abcdef01234567"
POET_QUEUE = {"records": [{
    "id": 91, "movieId": 5, "status": "downloading",
    "trackedDownloadState": "downloading", "downloadId": POET_HASH,
    "title": "Un poeta (2025) 1080p BRRip 5.1 x264 -YTS",
    "size": 8_000_000_000, "sizeleft": 8_000_000_000,
    "timeleft": "06:14:13:56", "errorMessage": None}]}
POET_TORRENT = [{"name": "Un Poeta (2025) [1080p] [BluRay] [5.1] [YTS.GG - YTS.BZ]",
                 "hash": POET_HASH, "state": "downloading", "progress": 0.0,
                 "size": 8_000_000_000, "category": "radarr",
                 "save_path": "/data/torrents", "eta": 8640000}]

# ------------------------------------------------------------------- tests --
print("== radarr block ==")
d = tempfile.mkdtemp()
m = write_json(d, "movies.json", [MOVIE])
q = write_json(d, "queue.json", QUEUE_STUCK)
mids = os.path.join(d, "mids.txt")
r = run(block("movies = json.load"), [m, q, mids], {"TERM_IN": "breakfast club"})
check("prints the movie", "The Breakfast Club (1985)" in r.stdout, r.stderr[-300:])
check("prints hasFile", "hasFile   : False" in r.stdout)
check("prints queue status", "downloadClientUnavailable" in r.stdout)
check("ids file gets a trailing newline", open(mids).read() == "3\n",
      repr(open(mids).read()))

print("\n== verdict: STUCK ==")
d = tempfile.mkdtemp()
r = run(block("has_file = bool"),
        [write_json(d, "m.json", [MOVIE]),
         write_json(d, "q.json", QUEUE_STUCK),
         write_json(d, "t.json", []),
         write_json(d, "v.json", {"files": [], "items": []})],
        {"TERM_IN": "breakfast club"})
check("says STUCK", "STUCK" in r.stdout, r.stdout + r.stderr[-200:])
check("names the client status", "downloadClientUnavailable" in r.stdout)
check("names the ban/password paths",
      "--fix-qbt-auth" in r.stdout and "--fix-client-password" in r.stdout)

print("\n== verdict: right after a write flag ==")
d = tempfile.mkdtemp()
r = run(block("has_file = bool"),
        [write_json(d, "m.json", [MOVIE]),
         write_json(d, "q.json", QUEUE_STUCK),
         write_json(d, "t.json", []),
         write_json(d, "v.json", {"files": [], "items": []})],
        {"TERM_IN": "breakfast club", "LS_ACTION": "--retry"})
check("never prints STUCK from the pre-action snapshot",
      "STUCK" not in r.stdout, r.stdout)
check("says ACTION TAKEN", "ACTION TAKEN" in r.stdout)
check("names the action", "--retry" in r.stdout)
check("says to re-run", "re-run the plain" in r.stdout)

print("\n== verdict: client now valid, row still parked ==")
d = tempfile.mkdtemp()
r = run(block("has_file = bool"),
        [write_json(d, "m.json", [MOVIE]),
         write_json(d, "q.json", QUEUE_STUCK),
         write_json(d, "t.json", []),
         write_json(d, "v.json", {"files": [], "items": []})],
        {"TERM_IN": "breakfast club", "LS_CLIENTS_OK": "1"})
check("still says STUCK", "STUCK" in r.stdout)
check("does not repeat the password advice",
      "--fix-client-password" not in r.stdout, r.stdout)
check("points at --retry", "--retry" in r.stdout)

print("\n== qBt path policy block ==")
PREFS_OFF = {"save_path": "/data/torrents",
             "use_category_paths_in_manual_mode": False}
CATS = {"radarr": {"name": "radarr", "savePath": "/data/torrents/movies"}}
d = tempfile.mkdtemp()
r = run(block("use_category_paths_in_manual_mode"),
        [write_json(d, "p.json", PREFS_OFF),
         write_json(d, "c.json", CATS),
         write_json(d, "t.json", TORRENT_OLD)])
check("prints the setting", "category paths in manual mode: False" in r.stdout)
check("prints the category path", "/data/torrents/movies" in r.stdout)
check("says the category path is ignored",
      "category savePath is ignored" in r.stdout, r.stdout)
check("names the fix", "--fix-category-paths" in r.stdout)

d = tempfile.mkdtemp()
r = run(block("use_category_paths_in_manual_mode"),
        [write_json(d, "p.json", dict(PREFS_OFF,
                                      use_category_paths_in_manual_mode=True)),
         write_json(d, "c.json", CATS),
         write_json(d, "t.json", TORRENT)])
check("no warning when the path matches", "NOTE:" not in r.stdout, r.stdout)

d = tempfile.mkdtemp()
r = run(block("use_category_paths_in_manual_mode"),
        [write_json(d, "p.json", dict(PREFS_OFF,
                                      use_category_paths_in_manual_mode=True)),
         write_json(d, "c.json", CATS),
         write_json(d, "t.json", TORRENT_OLD)])
check("flags a torrent outside its category path",
      "not its category path" in r.stdout, r.stdout)

print("\n== verdict: downloading ==")
d = tempfile.mkdtemp()
r = run(block("has_file = bool"),
        [write_json(d, "m.json", [MOVIE]),
         write_json(d, "q.json", QUEUE_DL),
         write_json(d, "t.json", TORRENT),
         write_json(d, "v.json", {"files": [], "items": []})],
        {"TERM_IN": "breakfast club"})
check("says NOT YET", "NOT YET" in r.stdout)
check("shows percent", "60.0%" in r.stdout)

print("\n== verdict: YES / PARTLY ==")
d = tempfile.mkdtemp()
r = run(block("has_file = bool"),
        [write_json(d, "m.json", [MOVIE_FILE]),
         write_json(d, "q.json", {"records": []}),
         write_json(d, "t.json", []),
         write_json(d, "v.json", dict(VM_FILE, items=[VM_ITEM]))],
        {"TERM_IN": "breakfast club"})
check("says YES", "YES" in r.stdout)
check("names the Jellyfin item", "Jellyfin sees it" in r.stdout)
d = tempfile.mkdtemp()
r = run(block("has_file = bool"),
        [write_json(d, "m.json", [MOVIE_FILE]),
         write_json(d, "q.json", {"records": []}),
         write_json(d, "t.json", []),
         write_json(d, "v.json", VM_FILE)],
        {"TERM_IN": "breakfast club"})
check("says PARTLY", "PARTLY" in r.stdout)
check("suggests the scan", "jellyfin_admin.sh --scan" in r.stdout)

print("\n== verdict: NO / UNKNOWN ==")
d = tempfile.mkdtemp()
r = run(block("has_file = bool"),
        [write_json(d, "m.json", [MOVIE]),
         write_json(d, "q.json", {"records": []}),
         write_json(d, "t.json", []),
         write_json(d, "v.json", {"files": [], "items": []})],
        {"TERM_IN": "breakfast club"})
check("says NO", "NO —" in r.stdout, r.stdout)
d = tempfile.mkdtemp()
r = run(block("has_file = bool"),
        [write_json(d, "m.json", []),
         write_json(d, "q.json", {"records": []}),
         write_json(d, "t.json", []),
         write_json(d, "v.json", {"files": [], "items": []})],
        {"TERM_IN": "breakfast club"})
check("says Radarr does not know it", "does not know this title" in r.stdout)

print("\n== download-client block ==")
d = tempfile.mkdtemp()
ids = os.path.join(d, "client_ids.txt")
r = run(block("impl.lower()"), [write_json(d, "c.json", [CLIENT]), ids])
check("prints host", "host=192.168.122.10" in r.stdout, r.stderr[-300:])
check("warns about the IP", "compose name 'gluetun'" in r.stdout)
check("never prints the password", "********" not in r.stdout)
check("ids file gets a trailing newline", open(ids).read() == "1\n",
      repr(open(ids).read()))

print("\n== password injection ==")
d = tempfile.mkdtemp()
pw = os.path.join(d, "secret")
open(pw, "w").write("TEMP-PW")
out = os.path.join(d, "fixed.json")
r = run(block('f["value"] = pw'), [write_json(d, "c.json", CLIENT), pw, out])
fixed = json.load(open(out))
check("sets the password", [f["value"] for f in fixed["fields"]
                            if f["name"] == "password"] == ["TEMP-PW"])
check("leaves the host alone", [f["value"] for f in fixed["fields"]
                                if f["name"] == "host"] == ["192.168.122.10"])
check("does not echo the secret", "TEMP-PW" not in r.stdout + r.stderr)

print("\n== retry: only parked rows ==")
d = tempfile.mkdtemp()
qq = write_json(d, "q.json", {"records": [
    {"id": 55, "movieId": 3, "status": "downloadClientUnavailable"},
    {"id": 56, "movieId": 3, "status": "downloading"},
    {"id": 57, "movieId": 9, "status": "downloadClientUnavailable"}]})
r = run(block("downloadClientUnavailable"), [qq, "3"])
check("selects the parked row", r.stdout.strip() == "55", repr(r.stdout))
r = run(block("downloadClientUnavailable"), [qq, "9"])
check("selects the other movie's row", r.stdout.strip() == "57", repr(r.stdout))

print("\n== fix 92: the torrent is found by identity, not by title ==")
d = tempfile.mkdtemp()
mids = os.path.join(d, "mids.txt")
open(mids, "w").write("5\n")
r = run(block("match the torrent by IDENTITY"),
        [write_json(d, "t.json", POET_TORRENT),
         write_json(d, "q.json", POET_QUEUE),
         mids],
        {"TERM_IN": "A Poet"})
check("finds the torrent under its release name",
      "Un Poeta (2025) [1080p] [BluRay] [5.1] [YTS.GG - YTS.BZ]" in r.stdout,
      r.stdout + r.stderr[-300:])
check("says how it matched", "matched by" in r.stdout, r.stdout)
check("matched by the queue downloadId", "queue downloadId" in r.stdout, r.stdout)
check("does not claim there is no torrent",
      "no torrent matching" not in r.stdout, r.stdout)
check("keeps the torrent evidence", "state=downloading" in r.stdout, r.stdout)
check("keeps the save path", "save_path=" in r.stdout, r.stdout)

print("\n== fix 92: a short/upper-case downloadId still matches the full hash ==")
d = tempfile.mkdtemp()
mids = os.path.join(d, "mids.txt")
open(mids, "w").write("5\n")
shortq = json.loads(json.dumps(POET_QUEUE))
shortq["records"][0]["downloadId"] = POET_HASH[:20].upper()
r = run(block("match the torrent by IDENTITY"),
        [write_json(d, "t.json", POET_TORRENT),
         write_json(d, "q.json", shortq),
         mids],
        {"TERM_IN": "A Poet"})
check("matches the prefix of the infohash",
      "matched by" in r.stdout, r.stdout + r.stderr[-300:])
check("finds the torrent", "Un Poeta (2025) [1080p]" in r.stdout, r.stdout)

print("\n== fix 92: the release name also matches when the hash does not ==")
d = tempfile.mkdtemp()
mids = os.path.join(d, "mids.txt")
open(mids, "w").write("5\n")
# the queue row's downloadId is a DIFFERENT hash (the client may have re-hashed
# or the row may predate the add), but the indexer release name is the torrent
# name with a longer group suffix — the containment direction.
relq = json.loads(json.dumps(POET_QUEUE))
relq["records"][0]["downloadId"] = "fedcba9876543210fedcba9876543210fedcba98"
relq["records"][0]["title"] = "Un Poeta (2025) [1080p] [BluRay] [5.1] [YTS.GG]"
r = run(block("match the torrent by IDENTITY"),
        [write_json(d, "t.json", POET_TORRENT),
         write_json(d, "q.json", relq),
         mids],
        {"TERM_IN": "A Poet"})
check("finds the torrent by the queue release name",
      "Un Poeta (2025) [1080p] [BluRay] [5.1] [YTS.GG - YTS.BZ]" in r.stdout,
      r.stdout + r.stderr[-300:])
check("says it matched by the release name",
      "queue release name" in r.stdout, r.stdout)
check("does not claim there is no torrent",
      "no torrent matching" not in r.stdout, r.stdout)

print("\n== fix 92: verdict on the live 'A Poet' case is NOT YET ==")
d = tempfile.mkdtemp()
r = run(block("has_file = bool"),
        [write_json(d, "m.json", [POET]),
         write_json(d, "q.json", POET_QUEUE),
         write_json(d, "t.json", POET_TORRENT),
         write_json(d, "v.json", {"files": [], "items": []})],
        {"TERM_IN": "A Poet"})
check("says NOT YET", "NOT YET" in r.stdout, r.stdout + r.stderr[-200:])
check("never says STUCK", "STUCK" not in r.stdout, r.stdout)
check("still names the queue status", "downloading" in r.stdout, r.stdout)

print("\n== fix 92: a downloading row is trusted even with no torrent match ==")
d = tempfile.mkdtemp()
r = run(block("has_file = bool"),
        [write_json(d, "m.json", [POET]),
         write_json(d, "q.json", POET_QUEUE),
         write_json(d, "t.json", []),
         write_json(d, "v.json", {"files": [], "items": []})],
        {"TERM_IN": "A Poet"})
check("says NOT YET", "NOT YET" in r.stdout, r.stdout + r.stderr[-200:])
check("never says STUCK", "STUCK" not in r.stdout, r.stdout)
check("explains the missing torrent",
      "no matching qBittorrent torrent by name or by queue downloadId" in r.stdout,
      r.stdout)

print("\n== fix 92: a real client error is still STUCK ==")
d = tempfile.mkdtemp()
bad = json.loads(json.dumps(POET_QUEUE))
bad["records"][0]["status"] = "downloadClientUnavailable"
bad["records"][0]["errorMessage"] = "DownloadClientNotAvailable"
r = run(block("has_file = bool"),
        [write_json(d, "m.json", [POET]),
         write_json(d, "q.json", bad),
         write_json(d, "t.json", []),
         write_json(d, "v.json", {"files": [], "items": []})],
        {"TERM_IN": "A Poet"})
check("says STUCK", "STUCK" in r.stdout, r.stdout + r.stderr[-200:])
check("never says NOT YET", "NOT YET" not in r.stdout, r.stdout)
check("names the client status", "downloadClientUnavailable" in r.stdout, r.stdout)

print("\n== fix 92: an empty queue is still STUCK ==")
d = tempfile.mkdtemp()
r = run(block("has_file = bool"),
        [write_json(d, "m.json", [POET]),
         write_json(d, "q.json", {"records": []}),
         write_json(d, "t.json", []),
         write_json(d, "v.json", {"files": [], "items": []})],
        {"TERM_IN": "A Poet"})
check("says STUCK", "STUCK" in r.stdout, r.stdout + r.stderr[-200:])
check("keeps the NO guidance", "NO —" in r.stdout, r.stdout)

print("\n== fix 92: the qBt section says the queue has a row it could not match ==")
d = tempfile.mkdtemp()
mids = os.path.join(d, "mids.txt")
open(mids, "w").write("5\n")
r = run(block("match the torrent by IDENTITY"),
        [write_json(d, "t.json", []),
         write_json(d, "q.json", POET_QUEUE),
         mids],
        {"TERM_IN": "A Poet"})
check("still prints the no-torrent line",
      "no torrent matching" in r.stdout, r.stdout)
check("points at the queue row",
      "queue has a row for movieId 5" in r.stdout, r.stdout)

print("\n%s" % ("ALL PASS" if not fails else "%d FAILURE(S)" % fails))
sys.exit(1 if fails else 0)
