#!/usr/bin/env python3
"""Offline tests for the media-research script (fix 93) — no VM, no network.

phase5_apply.sh embeds the daily missing-movie re-search as a Python heredoc
(`/usr/local/sbin/media-research`). This test extracts that block by a content
marker (so it survives reordering), points it at a fake Radarr on 127.0.0.1,
and pins the properties that make the nightly MoviesSearch safe to run:

- only `hasFile=false AND monitored=true` titles are searched (the two films
  removed on 2026-12-03 are unmonitored and must never reach the command);
- exactly one MoviesSearch per run, with the exact sorted ids;
- a Radarr error exits non-zero and does NOT advance the state;
- `landed` / `still` come from the PREVIOUS run's state;
- the Radarr API key never reaches stdout, stderr, the log or the state;
- the log and state are 0600 and the state dir is 0700.

The script hardcodes two absolute paths (RADARR_CFG and LOG). This test copies
the extracted block to a temp file and rewrites ONLY those two constant
assignments to temp paths (asserting each occurs exactly once). It rewrites
constants, not logic: the filter, the command, the state handling and the
redaction all run exactly as shipped.

Run:  python3 tests/test_media_research.py
"""
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "..", "phase5_apply.sh")
MARKER = "fix 93 — daily missing-movie re-search"
KEY = "SENTINEL-radarr-key-7f3a9c2e51d84b06"

fails = 0


def check(label, cond, detail=""):
    global fails
    if cond:
        print("  PASS  %s" % label)
    else:
        fails += 1
        print("  FAIL  %s %s" % (label, detail))


def block():
    src = open(SRC).read()
    for b in re.findall(r"<<'MEDRESEOF'\n(.*?)\nMEDRESEOF\n", src, re.S):
        if MARKER in b:
            return b
    sys.exit("no embedded block matches marker %r" % MARKER)


def rewrite_constants(src, cfg_path, log_path):
    # Rewrites constants, not logic: each assignment must occur exactly once.
    for old, new in [
            ('LOG = "/var/log/media-research.log"', "LOG = %r" % log_path),
            ('RADARR_CFG = "/data/config/radarr/config.xml"', "RADARR_CFG = %r" % cfg_path)]:
        assert src.count(old) == 1, "constant not found exactly once: %s" % old
        src = src.replace(old, new)
    return src


class FakeRadarr(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _reply(self, code, obj=None):
        body = json.dumps(obj if obj is not None else {"message": "x"}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        srv = self.server
        srv.calls.append(("GET", self.path, self.headers.get("X-Api-Key"), None))
        if self.path != "/api/v3/movie":
            return self._reply(404)
        if srv.get_status != 200:
            return self._reply(srv.get_status)
        self._reply(200, srv.movies)

    def do_POST(self):
        srv = self.server
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8") or "null")
        srv.calls.append(("POST", self.path, self.headers.get("X-Api-Key"), body))
        if self.path != "/api/v3/command":
            return self._reply(404)
        if srv.post_status != 200:
            return self._reply(srv.post_status)
        self._reply(200, {"id": srv.command_id, "name": body.get("name")})


def start_radarr(movies, get_status=200, post_status=200, command_id=42):
    srv = HTTPServer(("127.0.0.1", 0), FakeRadarr)
    srv.movies = movies
    srv.get_status = get_status
    srv.post_status = post_status
    srv.command_id = command_id
    srv.calls = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % srv.server_address[1]


def unreachable_url():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return "http://127.0.0.1:%d" % port


def scenario(movies=None, get_status=200, post_status=200, prev=None,
             cfg="key", url=None):
    """Run the shipped block once against a fake Radarr; return the evidence."""
    d = tempfile.mkdtemp(prefix="mr-")
    cfg_path = os.path.join(d, "config.xml")
    if cfg == "key":
        open(cfg_path, "w").write("<Config><ApiKey>%s</ApiKey></Config>" % KEY)
    elif cfg is not None:
        open(cfg_path, "w").write(cfg)
    state = os.path.join(d, "state", "state.json")
    if prev is not None:
        os.makedirs(os.path.dirname(state))
        open(state, "w").write(json.dumps(prev))
    log = os.path.join(d, "media-research.log")
    script = os.path.join(d, "media-research.py")
    open(script, "w").write(rewrite_constants(block(), cfg_path, log))
    srv = None
    if url is None:
        srv, url = start_radarr(movies or [], get_status, post_status)
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    env["RADARR_URL"] = url
    env["MEDIA_RESEARCH_STATE"] = state
    r = subprocess.run([sys.executable, script], capture_output=True,
                       text=True, env=env, timeout=60)
    calls = []
    if srv is not None:
        calls = list(srv.calls)
        srv.shutdown()
        srv.server_close()
    return {"dir": d, "rc": r.returncode, "out": r.stdout, "err": r.stderr,
            "state_path": state, "log_path": log, "calls": calls}


def read_or_none(p):
    return open(p).read() if os.path.exists(p) else None


def artifacts_text(res):
    # every file the run left behind, plus the captured streams, EXCEPT the
    # fake config.xml (which holds the key by design and is not an output)
    chunks = [res["out"], res["err"]]
    for root, _, files in os.walk(res["dir"]):
        for f in files:
            p = os.path.join(root, f)
            if p.endswith("config.xml"):
                continue
            chunks.append(open(p, "rb").read().decode("utf-8", "replace"))
    return "\n".join(chunks)


def mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


# ---------------------------------------------------------------- fixtures --
# Real ids of the two films removed on 2026-12-03: unmonitored, no file.
FERRIS = {"id": 2, "title": "Ferris Bueller's Day Off", "monitored": False,
          "hasFile": False}
BREAKFAST = {"id": 3, "title": "The Breakfast Club", "monitored": False,
             "hasFile": False}
POET = {"id": 5, "title": "A Poet", "monitored": True, "hasFile": False}
HAS_FILE = {"id": 7, "title": "Already Here", "monitored": True, "hasFile": True}
BOLA = {"id": 11, "title": "LA BOLA NEGRA", "monitored": True, "hasFile": False}
# listed out of order on purpose: the ids sent must be sorted, not list order
MOVIES = [BOLA, HAS_FILE, BREAKFAST, POET, FERRIS]

scenarios_for_redaction = []

# ------------------------------------------------------------------ tests --
print("== filter and single command ==")
s = scenario(MOVIES)
scenarios_for_redaction.append(s)
check("exits 0 on a good run", s["rc"] == 0, s["err"])
posts = [c for c in s["calls"] if c[0] == "POST"]
check("exactly one command per run", len(posts) == 1, s["calls"])
check("command is MoviesSearch (never MissingMoviesSearch)",
      posts and posts[0][3].get("name") == "MoviesSearch",
      posts[0][3] if posts else None)
check("sends the exact sorted ids of missing monitored titles",
      posts and posts[0][3].get("movieIds") == [5, 11],
      posts[0][3] if posts else None)
check("an unmonitored missing film is never included (Breakfast Club)",
      posts and 3 not in posts[0][3].get("movieIds", []))
check("an unmonitored missing film is never included (Ferris Bueller)",
      posts and 2 not in posts[0][3].get("movieIds", []))
check("a movie with a file is excluded",
      posts and 7 not in posts[0][3].get("movieIds", []))
check("the log line reports missing=2 and the named ids",
      "missing=2" in s["out"] and "ids=5:A Poet,11:LA BOLA NEGRA" in s["out"],
      s["out"])
check("the log line reports the command id",
      "command=42" in s["out"], s["out"])
check("every request carried the API key header",
      s["calls"] and all(c[2] == KEY for c in s["calls"]))

print("\n== zero missing: no command at all ==")
s = scenario([HAS_FILE, FERRIS])
scenarios_for_redaction.append(s)
check("exits 0", s["rc"] == 0, s["err"])
check("posts no command", not [c for c in s["calls"] if c[0] == "POST"],
      s["calls"])
check("logs missing=0 and command=-", "missing=0" in s["out"]
      and "command=-" in s["out"], s["out"])

print("\n== landed and still come from the previous state ==")
prev = {"3": "Lands Overnight", "8": "Also Lands", "5": "A Poet"}
LANDED_NOW = dict(BREAKFAST, id=3, title="Lands Overnight", hasFile=True,
                  monitored=True)
ALSO_LANDED = {"id": 8, "title": "Also Lands", "monitored": True, "hasFile": True}
s = scenario([LANDED_NOW, ALSO_LANDED, POET, BOLA], prev=prev)
scenarios_for_redaction.append(s)
check("exits 0", s["rc"] == 0, s["err"])
check("two titles that landed since the last run count as landed=2",
      "landed=2" in s["out"], s["out"])
check("the one still missing counts as still=1",
      "still=1" in s["out"], s["out"])
check("the new missing title is searched with the still one",
      "missing=2" in s["out"] and "ids=5:A Poet,11:LA BOLA NEGRA" in s["out"],
      s["out"])
st = json.loads(open(s["state_path"]).read())
check("state advances to the ids just searched", sorted(st) == ["11", "5"],
      st)

print("\n== first run (no previous state) ==")
s = scenario([POET])
scenarios_for_redaction.append(s)
check("reports landed=0 still=0", "landed=0 still=0" in s["out"], s["out"])

print("\n== Radarr errors: non-zero exit, state NOT advanced ==")
PREV_BEFORE = {"5": "A Poet"}
s = scenario([POET], get_status=500, prev=PREV_BEFORE)
scenarios_for_redaction.append(s)
check("GET 500 exits non-zero", s["rc"] != 0, s["rc"])
check("GET 500 posts no command", not [c for c in s["calls"] if c[0] == "POST"])
check("GET 500 leaves the state byte-identical",
      read_or_none(s["state_path"]) == json.dumps(PREV_BEFORE),
      read_or_none(s["state_path"]))
check("GET 500 says why (URL path and status only)",
      "GET /api/v3/movie -> HTTP 500" in s["err"], s["err"])

s = scenario([POET], post_status=500, prev=PREV_BEFORE)
scenarios_for_redaction.append(s)
check("POST 500 exits non-zero", s["rc"] != 0, s["rc"])
check("POST 500 leaves the state byte-identical",
      read_or_none(s["state_path"]) == json.dumps(PREV_BEFORE),
      read_or_none(s["state_path"]))
check("POST 500 writes no success line to the log",
      "media-research at=" not in (read_or_none(s["log_path"]) or ""),
      read_or_none(s["log_path"]))

s = scenario(prev=PREV_BEFORE, url=unreachable_url())
scenarios_for_redaction.append(s)
check("unreachable Radarr exits non-zero", s["rc"] != 0, s["rc"])
check("unreachable Radarr leaves the state byte-identical",
      read_or_none(s["state_path"]) == json.dumps(PREV_BEFORE))
check("unreachable Radarr is reported as unreachable",
      "unreachable" in s["err"], s["err"])

print("\n== missing or empty ApiKey: non-zero exit, no request ==")
for label, cfg in [("config.xml absent", None),
                   ("ApiKey element empty", "<Config><ApiKey>   </ApiKey></Config>"),
                   ("ApiKey element absent", "<Config><Port>7878</Port></Config>"),
                   ("config.xml malformed", "<Config><ApiKey>")]:
    s = scenario([POET], cfg=cfg)
    scenarios_for_redaction.append(s)
    check("%s: exits non-zero" % label, s["rc"] != 0, s["rc"])
    check("%s: sends no request" % label, s["calls"] == [], s["calls"])
    check("%s: says no usable ApiKey" % label,
          "no usable <ApiKey>" in s["err"], s["err"])

print("\n== the API key never appears in any artifact ==")
for i, s in enumerate(scenarios_for_redaction):
    text = artifacts_text(s)
    check("scenario %d: key absent from stdout/stderr/log/state/files" % i,
          KEY not in text)
check("the key was really used on the wire (not a vacuous pass)",
      any(c[2] == KEY for c in scenario([POET])["calls"]))

print("\n== permissions: log 0600, state 0600, state dir 0700 ==")
s = scenario([POET], prev={"5": "A Poet"})
check("log file is 0600", mode(s["log_path"]) == 0o600,
      oct(mode(s["log_path"])))
check("state file is 0600", mode(s["state_path"]) == 0o600,
      oct(mode(s["state_path"])))
check("state dir is 0700", mode(os.path.dirname(s["state_path"])) == 0o700,
      oct(mode(os.path.dirname(s["state_path"]))))
s = scenario([POET], post_status=500)
check("log file is 0600 on the error path too",
      mode(s["log_path"]) == 0o600, oct(mode(s["log_path"])))

print("\n%s" % ("ALL PASS" if not fails else "%d FAILURE(S)" % fails))
sys.exit(1 if fails else 0)
