#!/usr/bin/env python3
"""Offline test for radarr_admin.sh --language (fix 91 — the language policy).

Why this exists: the language spec of a quality profile decides WHICH
releases Radarr accepts. The spec compares the RELEASE TITLE's language
against the pinned value, NOT the film's originalLanguage, so a profile
pinned to "English" (id 1) rejects every Spanish release — a Spanish film
("A Poet", 2025) had all 12 releases rejected with "English is wanted, but
found Spanish" and became permanently undownloadable.

Only "Original" (-2) is correct: it judges each release against the movie's
own originalLanguage, which is the household policy (media-normalize keeps
the original-language audio; Bazarr supplies the Spanish subtitles). "Any"
(-1) is NOT acceptable — it stops the language check entirely and lets a dub
win.

The suite pins the house rules that make the fix safe to run: plan by
default (nothing written without --apply), real idempotence (a second run
writes nothing), a 0600 backup BEFORE the first PUT, a read-back (Radarr
answers 202 before the change is visible), a loud failure on an unknown
language name, and — the reason this mode is implemented before pick() — a
library split across two profiles still works.
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "radarr_admin.sh")
src = open(SRC).read()
BLOCK = src.split("python3 - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]

fails = 0

PROFILE_NAMES = ["HD-1080p", "HD-720p", "SD", "Ultra-HD", "WEB-1080p", "Remux-1080p"]
LANGUAGES = [{"id": -1, "name": "Any"},
             {"id": -2, "name": "Original"},
             {"id": 1, "name": "English"},
             {"id": 3, "name": "Spanish"},
             {"id": 34, "name": "German"}]


def check(label, cond, detail=""):
    global fails
    print("  %s  %s %s" % ("PASS" if cond else "FAIL", label,
                           "" if cond else detail))
    if not cond:
        fails += 1


def mkprofile(pid, name, lang_id=1, lang_name="English"):
    """A Radarr quality profile with the field this fix is about: `language`."""
    return {
        "id": pid, "name": name, "upgradeAllowed": True, "cutoff": 7,
        "minFormatScore": 0, "cutoffFormatScore": 0,
        "language": {"id": lang_id, "name": lang_name},
        "items": [{"quality": {"id": 3, "name": "WEBDL-1080p"}, "items": [],
                   "allowed": True}],
        "formatItems": [],
    }


class State:
    def __init__(self, nprof=6, lang_id=1, lang_name="English",
                 movies=(1,), store=True):
        self.profs = [mkprofile(i + 1, PROFILE_NAMES[i], lang_id, lang_name)
                      for i in range(nprof)]
        self.movies = [{"qualityProfileId": p} for p in movies]
        self.store = store          # False: accept the PUT, store nothing
        self.puts = []              # (path-id, body) in order
        self.put_files_seen = []    # backup dir contents at each PUT
        self.backup_dir = None
        self.keys = []

    def prof(self, pid):
        return next((p for p in self.profs if str(p["id"]) == str(pid)), None)


def serve(state):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            state.keys.append(self.headers.get("X-Api-Key"))
            p = urllib.parse.urlparse(self.path).path
            if p == "/api/v3/system/status":
                self._send({"version": "5.19.0.1"})
            elif p == "/api/v3/qualityprofile":
                self._send(state.profs)
            elif p == "/api/v3/movie":
                self._send(state.movies)
            elif p == "/api/v3/language":
                self._send(LANGUAGES)
            elif p == "/api/v3/customformat":
                self._send([])
            else:
                self._send({}, 404)

        def do_PUT(self):
            state.keys.append(self.headers.get("X-Api-Key"))
            body = self._body()
            p = urllib.parse.urlparse(self.path).path
            if p.startswith("/api/v3/qualityprofile/"):
                pid = p.rsplit("/", 1)[1]
                state.puts.append((pid, body))
                if state.backup_dir:
                    state.put_files_seen.append(sorted(os.listdir(state.backup_dir)))
                if state.store:
                    for i, x in enumerate(state.profs):
                        if str(x["id"]) == pid:
                            state.profs[i] = body
                self._send(body, 202)
            else:
                self._send({}, 404)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def run(state, mode="language", apply=0, extra=None, backup_dir=None):
    srv = serve(state)
    base = "http://127.0.0.1:%d" % srv.server_address[1]
    bdir = backup_dir or tempfile.mkdtemp(prefix="rd-lang-backup-")
    state.backup_dir = bdir
    env = dict(os.environ, BASE=base, KEY="test-key", MODE=mode,
               APPLY="1" if apply else "0", LANGWANT="original",
               PROFILE="", RESTORE="", QUALITIES="", CUTOFF="",
               BACKUP_DIR=bdir)
    env.update(extra or {})
    r = subprocess.run([sys.executable, "-c", BLOCK], capture_output=True,
                       text=True, env=env)
    srv.shutdown()
    return r


print("== plan mode writes nothing and shows the plan ==")
st = State()
r = run(st, "language")
check("exits 0", r.returncode == 0, r.stderr[:300])
check("no PUT at all", not st.puts, repr(st.puts))
check("one plan line per profile (6)",
      r.stdout.count("language ") == 6, repr(r.stdout.count("language ")))
check("the plan names the current and the target language",
      "1/English -> -2/Original" in r.stdout, r.stdout[:600])
check("the plan covers every profile id",
      all(("id=%d" % i) in r.stdout for i in range(1, 7)), r.stdout[:600])
check("says how many will change", "6 of 6" in r.stdout, r.stdout[:600])
check("says nothing was written", "nothing written" in r.stdout, r.stdout[-300:])
check("the API key travels as X-Api-Key",
      st.keys and all(k == "test-key" for k in st.keys), repr(st.keys[:3]))

print("== apply sets every profile to Original (-2) ==")
st = State()
r = run(st, "language", apply=1)
print(r.stdout.rstrip()[-700:])
check("exits 0", r.returncode == 0, r.stderr[:300])
check("one PUT per profile", len(st.puts) == 6, repr(len(st.puts)))
check("every profile is on Original (-2)",
      all(p["language"]["id"] == -2 for p in st.profs),
      repr([p["language"] for p in st.profs]))
check("the language name travels with the id",
      all(p["language"]["name"] == "Original" for p in st.profs),
      repr([p["language"] for p in st.profs]))
check("every PUT targeted the right profile id",
      sorted(pid for pid, _ in st.puts) == ["1", "2", "3", "4", "5", "6"],
      repr([pid for pid, _ in st.puts]))
check("the rest of the profile survived the PUT",
      all(b.get("items") and b.get("cutoff") == 7 for _, b in st.puts),
      repr([sorted(b.keys()) for _, b in st.puts][:1]))
check("says what it verified", "verify: OK" in r.stdout, r.stdout[-300:])

print("== a second apply writes nothing (real idempotence) ==")
st = State()
run(st, "language", apply=1)
before = len(st.puts)
r = run(st, "language", apply=1)
check("exits 0", r.returncode == 0, r.stderr[:300])
check("no writes on the second run", len(st.puts) == before,
      "%d -> %d" % (before, len(st.puts)))
check("reports the profile(s) as already in the planned state",
      "already in the planned state" in r.stdout, r.stdout[-300:])
check("still verifies", "verify: OK" in r.stdout, r.stdout[-300:])

print("== 'any' maps to -1 (and is still an explicit choice) ==")
st = State()
r = run(st, "language", apply=1, extra={"LANGWANT": "any"})
check("exits 0", r.returncode == 0, r.stderr[:300])
check("every profile is on Any (-1)",
      all(p["language"]["id"] == -1 for p in st.profs),
      repr([p["language"] for p in st.profs]))
check("the plan said Any", "-1/Any" in r.stdout, r.stdout[:600])

print("== a named language is resolved from /api/v3/language ==")
st = State()
r = run(st, "language", apply=1, extra={"LANGWANT": "Spanish"})
check("exits 0", r.returncode == 0, r.stderr[:300])
check("the profile is on Spanish (id 3)",
      all(p["language"]["id"] == 3 and p["language"]["name"] == "Spanish"
          for p in st.profs), repr([p["language"] for p in st.profs]))

print("== an unknown language name fails loudly and names the options ==")
st = State()
r = run(st, "language", apply=1, extra={"LANGWANT": "Klingon"})
check("exits 2", r.returncode == 2, "rc=%s" % r.returncode)
check("names the language it wanted", "Klingon" in r.stderr, r.stderr[:300])
check("lists the languages Radarr offers",
      "English" in r.stderr and "Spanish" in r.stderr, r.stderr[:300])
check("wrote nothing", not st.puts, repr(st.puts))

print("== a library split across two profiles still works (no pick() refusal) ==")
st = State(movies=(1, 2))
r = run(st, "language", apply=1)
check("exits 0", r.returncode == 0, r.stderr[:300])
check("no 'choose one with --profile' refusal",
      "choose one with --profile" not in r.stderr, r.stderr[:300])
check("all six profiles are still on Original (-2)",
      all(p["language"]["id"] == -2 for p in st.profs),
      repr([p["language"] for p in st.profs]))
check("six PUTs", len(st.puts) == 6, repr(len(st.puts)))

print("== --profile narrows the target to one profile ==")
st = State()
r = run(st, "language", apply=1, extra={"PROFILE": "2"})
check("exits 0", r.returncode == 0, r.stderr[:300])
check("exactly one PUT", len(st.puts) == 1, repr(st.puts))
check("the right profile was written", st.puts[0][0] == "2", repr(st.puts))
check("only that profile changed",
      st.prof(2)["language"]["id"] == -2 and st.prof(1)["language"]["id"] == 1,
      repr([p["language"] for p in st.profs]))

print("== an unknown --profile fails loudly ==")
st = State()
r = run(st, "language", apply=1, extra={"PROFILE": "NoSuchProfile"})
check("exits 2", r.returncode == 2, "rc=%s" % r.returncode)
check("lists the profiles it does have",
      "HD-1080p" in r.stderr, r.stderr[:300])
check("wrote nothing", not st.puts)

print("== a 0600 backup exists BEFORE the first PUT ==")
st = State()
bdir = tempfile.mkdtemp(prefix="rd-lang-backup-")
r = run(st, "language", apply=1, backup_dir=bdir)
check("exits 0", r.returncode == 0, r.stderr[:300])
files = sorted(os.listdir(bdir))
check("one backup per changed profile", len(files) == 6, repr(files))
check("every backup is root-only (0600)",
      all(stat.S_IMODE(os.stat(os.path.join(bdir, f)).st_mode) == 0o600
          for f in files),
      repr([oct(stat.S_IMODE(os.stat(os.path.join(bdir, f)).st_mode))
            for f in files]))
check("a backup file already existed when the first PUT arrived",
      st.put_files_seen and len(st.put_files_seen[0]) >= 1,
      repr(st.put_files_seen[:1]))
check("the backup is the PRE-change profile (language English)",
      json.load(open(os.path.join(bdir, files[0])))["language"]["id"] == 1,
      repr(json.load(open(os.path.join(bdir, files[0])))["language"]))

print("== the read-back is not optional (202 is not proof) ==")
st = State(store=False)
r = run(st, "language", apply=1)
check("exits 3 when the language did not persist", r.returncode == 3,
      "rc=%s %s" % (r.returncode, r.stderr[:300]))
check("names the profiles that did not persist",
      "read-back" in r.stderr, r.stderr[:300])
check("the profiles are named in the failure",
      "HD-1080p" in r.stderr, r.stderr[:300])

print("== status is unchanged by the language mode ==")
st = State()
r = run(st, "status")
check("exits 0", r.returncode == 0, r.stderr[:300])
check("no writes", not st.puts, repr(st.puts))
check("still names the profile and its allowed qualities",
      "'HD-1080p'" in r.stdout and "WEBDL-1080p" in r.stdout, r.stdout[:300])

print("\n%d failure(s)" % fails)
sys.exit(1 if fails else 0)
