#!/usr/bin/env python3
"""Offline cross-phase E2E mock tests (SystemBuild Phase 7, subtask P7-2).

Exercises media_assistant.py (Phase 6 daemon) against ephemeral 127.0.0.1 mock
servers that stand in for Hermes, Radarr, Bazarr and qBittorrent. Telegram is
captured at tg_api and the normalizer is a local log file. Nothing leaves the
host, no container or VM is touched, and no credential is read.

Scenarios:
  * Telegram allowlist gate (allowed ids pass, disallowed id is dropped)
  * Hermes extraction: beam-free primary (HTTP 500) -> glm-5.3-flash fallback
  * Radarr add: HD-1080p profile posted; Custom Format scores untouched
  * State machine: requested -> found -> downloading -> preparing -> ready
    (download gate: two advancing samples with dlspeed > 0; a 0-speed add
    stalls after 10 min and never reaches downloading)
  * Anti-spam across daemon restart: last_notified_state persisted in SQLite,
    zero duplicate Telegram messages on restart
  * Split-host: every *_URL is read from the environment; no 192.168.122.10
  * Public repo: no .env / .key / .pem / .out / .log / host-key file tracked

Run:  python3 tests/test_phase7_e2e.py
"""
import contextlib
import datetime
import fnmatch
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import traceback
import types
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import media_assistant as ma  # noqa: E402

GIB = 1024 ** 3
MOVIE_PATH = "/data/media/movies/Dune (2021)/Dune.mkv"
MOVIE_DIR = "/data/media/movies/Dune (2021)"
TMDB_DUNE = 438631
RADARR_ID = 77
HD_1080P_ID = 4
TEST_KEY = "test-key-not-real"
URL_KEYS = ["HERMES_URL", "RADARR_URL", "SONARR_URL", "LIDARR_URL",
            "BAZARR_URL", "QBITTORRENT_URL", "JELLYSEERR_URL"]

REQ_MOVIE = {"action": "request", "media_type": "movie", "query": "Dune",
             "year": 2021, "season": None, "reply": None}

HD_PROFILE = {
    "id": HD_1080P_ID, "name": "HD-1080p", "upgradeAllowed": True, "cutoff": 7,
    "formatItems": [
        {"format": 11, "name": "BR-DISK", "score": -10000},
        {"format": 12, "name": "x265 (HD)", "score": 0},
        {"format": 13, "name": "Dual Audio", "score": 100},
    ],
}

fails = 0


def check(label, cond, detail=""):
    global fails
    if cond:
        print("  PASS  %s" % label)
    else:
        fails += 1
        print("  FAIL  %s %s" % (label, detail))


def reply(status, payload=None, headers=None):
    return lambda rec: (status, payload, headers or {})


def chat(content):
    return reply(200, {"choices": [{"message": {"content": content}}]})


def iso_ago(seconds):
    dt = datetime.datetime.now() - datetime.timedelta(seconds=seconds)
    return dt.replace(microsecond=0).isoformat()


def torrent(progress, dlspeed, name="Dune.2021.1080p.BluRay", size=GIB):
    return {"name": name, "hash": "a" * 40, "progress": progress,
            "size": size, "dlspeed": dlspeed}


class Clock:
    def __init__(self, t):
        self.t = t

    def time(self):
        return self.t


class FakeServer:
    """Canned-JSON HTTP server bound to 127.0.0.1. routes: (METHOD, path) -> fn(rec)."""

    def __init__(self):
        self.routes = {}
        self.calls = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, payload, extra):
                if payload is None:
                    body, ctype = b"", "text/plain"
                elif isinstance(payload, str):
                    body, ctype = payload.encode("utf-8"), "text/plain"
                else:
                    body, ctype = json.dumps(payload).encode("utf-8"), "application/json"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                for k, v in extra.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _serve(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                rec = {"method": self.command, "path": self.path,
                       "headers": self.headers, "body": body}
                owner.calls.append(rec)
                route = owner.routes.get(
                    (self.command, urllib.parse.urlsplit(self.path).path))
                if route is None:
                    status, payload, extra = 404, {"error": "no route"}, {}
                else:
                    status, payload, extra = route(rec)
                self._send(status, payload, extra)

            do_GET = _serve
            do_POST = _serve
            do_PUT = _serve
            do_PATCH = _serve
            do_DELETE = _serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever,
                                        kwargs={"poll_interval": 0.01}, daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


@contextlib.contextmanager
def synchronous_threads():
    """create_request() fires the *arr add in a thread; run it inline instead.

    Only media_assistant's own `threading` reference is swapped, so the mock
    HTTP server's worker threads are unaffected.
    """
    class Inline:
        def __init__(self, target=None, daemon=None, **kwargs):
            self._target = target

        def start(self):
            self._target()

    with mock.patch.object(ma, "threading", types.SimpleNamespace(Thread=Inline)):
        yield


class Harness:
    """One isolated daemon: temp DB + norm log, mock server, recorded Telegram."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="p7e2e-")
        self.tg = []
        self.clock = Clock(1_000_000)
        self.server = FakeServer().start()
        self.stack = contextlib.ExitStack()
        s = self.stack
        s.callback(shutil.rmtree, self.tmp, True)
        s.callback(self.server.stop)
        s.enter_context(mock.patch.object(ma, "DB_PATH", os.path.join(self.tmp, "requests.db")))
        s.enter_context(mock.patch.object(ma, "NORMALIZER_LOG",
                                          os.path.join(self.tmp, "media-normalize.log")))
        s.enter_context(mock.patch.object(ma, "ENV_FILE", os.path.join(self.tmp, "absent.env")))
        s.enter_context(mock.patch.object(ma, "REDACT", set()))
        s.enter_context(mock.patch.object(ma, "time", self.clock))
        s.enter_context(mock.patch.object(ma, "_qbt", None))
        s.enter_context(mock.patch.object(ma, "_RADARR_QP_CACHE", {"id": None, "ts": 0}))
        s.enter_context(mock.patch.object(ma, "tg_api", self._record_tg))
        s.enter_context(mock.patch.object(ma, "log", lambda *a, **k: None))
        base = self.server.url
        cfg = {
            "TELEGRAM_BOT_TOKEN": "000000:TEST-TOKEN",
            "HERMES_URL": base + "/v1/chat/completions",
            "HERMES_API_KEY": TEST_KEY,
            "HERMES_MODEL": "beam-free",
            "HERMES_FALLBACK_MODEL": "glm-5.3-flash",
            "RADARR_URL": base, "RADARR_API_KEY": "radarr-test",
            "SONARR_URL": base, "SONARR_API_KEY": "sonarr-test",
            "LIDARR_URL": base, "LIDARR_API_KEY": "lidarr-test",
            "BAZARR_URL": base, "BAZARR_API_KEY": "bazarr-test",
            "QBITTORRENT_URL": base, "QBITTORRENT_USER": "admin",
            "QBITTORRENT_PASS": "qbt-test-pass",
            "JELLYSEERR_URL": base, "JELLYSEERR_API_KEY": "jellyseerr-test",
            "_ALLOWED_IDS": [111], "_OWNER_ID": 111,
        }
        s.enter_context(mock.patch.dict(ma.CFG, cfg))

    def close(self):
        self.stack.close()

    def _record_tg(self, method, payload=None):
        if method == "sendMessage":
            self.tg.append(payload)
        return {"ok": True}

    def texts(self):
        return [p["text"] for p in self.tg]

    def hits(self, method, path):
        return [c for c in self.server.calls if c["method"] == method
                and urllib.parse.urlsplit(c["path"]).path == path]

    def make(self, state="requested", media_type="movie", title="Dune", **fields):
        rid = ma.db_insert({"chat_id": 111, "user_id": 111, "media_type": media_type,
                            "query": title, "title": title})
        updates = dict(fields)
        if state != "requested":
            updates["state"] = state
        if updates:
            ma.db_update(rid, **updates)
        return rid

    def sweep(self, rid, torrents=()):
        ma.process_request(ma.db_get(rid), list(torrents), ma.read_normalizer_lines())

    def sweep_all(self, torrents=()):
        for r in ma.db_active():
            ma.process_request(r, list(torrents), ma.read_normalizer_lines())

    def restart(self):
        """Fresh-daemon equivalent: drop in-memory caches, reopen SQLite from disk."""
        ma._qbt = None
        ma._RADARR_QP_CACHE.update(id=None, ts=0)
        ma.open_db().close()

    def write_norm_log(self, lines):
        with open(ma.NORMALIZER_LOG, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    def radarr_file(self, radarr_id=RADARR_ID, has_file=True):
        movie = {"id": radarr_id, "hasFile": has_file,
                 "movieFile": {"path": MOVIE_PATH} if has_file else None,
                 "path": MOVIE_DIR}
        self.server.routes[("GET", "/api/v3/movie/%d" % radarr_id)] = reply(200, movie)
        self.server.routes[("GET", "/api/v3/queue")] = reply(200, {"records": []})

    def radarr_queue(self, radarr_id=RADARR_ID):
        self.server.routes[("GET", "/api/v3/queue")] = reply(
            200, {"records": [{"movieId": radarr_id, "status": "downloading"}]})

    def bazarr_route(self, subs):
        self.server.routes[("GET", "/api/movies")] = reply(
            200, {"data": [{"subtitles": subs}]})

    def radarr_catalog(self):
        self.server.routes[("GET", "/api/v3/movie")] = reply(
            200, [{"id": 1, "qualityProfileId": HD_1080P_ID},
                  {"id": 2, "qualityProfileId": HD_1080P_ID}])
        self.server.routes[("GET", "/api/v3/movie/lookup")] = reply(200, [
            {"title": "Dune", "year": 2021, "tmdbId": TMDB_DUNE,
             "minimumAvailability": "released"}])
        self.server.routes[("POST", "/api/v3/movie")] = reply(201, {"id": RADARR_ID})
        self.server.routes[("GET", "/api/v3/qualityprofile")] = reply(200, [HD_PROFILE])

    def create(self, media_type, query, chat_id=111):
        with synchronous_threads():
            return ma.create_request(chat_id, chat_id, media_type, query)


def section(title):
    print("\n== %s ==" % title)


# --------------------------------------------------------------------------- #
def test_telegram_allowlist():
    """Telegram allowlist gate"""
    section("Telegram allowlist gate")
    h = Harness()
    try:
        path = os.path.join(h.tmp, "media-assistant.env")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# owner + household\nTELEGRAM_ALLOWED_IDS=111,222\n")
        with mock.patch.object(ma, "ENV_FILE", path), mock.patch.dict(os.environ):
            os.environ.pop("TELEGRAM_ALLOWED_IDS", None)
            ma.load_config()
        check("allowlist parsed from the env file", ma.CFG["_ALLOWED_IDS"] == [111, 222],
              repr(ma.CFG["_ALLOWED_IDS"]))

        h.radarr_catalog()
        with synchronous_threads():
            for uid in (111, 222):
                ma.handle_update({"message": {"from": {"id": uid}, "chat": {"id": uid},
                                              "text": "/movie Dune (2021)"}})
        check("allowed id 111 gets a tracked request", len(ma.db_all_for_chat(111)) == 1)
        check("allowed id 222 gets a tracked request", len(ma.db_all_for_chat(222)) == 1)
        check("allowed ids are acknowledged",
              {p["chat_id"] for p in h.tg} == {111, 222}, repr(h.tg))

        before_calls = len(h.server.calls)
        before_tg = len(h.tg)
        with synchronous_threads():
            ma.handle_update({"message": {"from": {"id": 999}, "chat": {"id": 999},
                                          "text": "/movie Dune (2021)"}})
            ma.handle_update({"message": {"from": {"id": 999}, "chat": {"id": 999},
                                          "text": "quiero ver Dune"}})
        check("disallowed id 999 creates no request", ma.db_all_for_chat(999) == [])
        check("disallowed id 999 gets no Telegram reply", len(h.tg) == before_tg)
        check("disallowed id 999 triggers no server traffic",
              len(h.server.calls) == before_calls)
    finally:
        h.close()


def test_hermes_fallback():
    """Hermes extraction: beam-free primary 500 -> glm-5.3-flash fallback"""
    section("Hermes extraction fallback")
    h = Harness()
    try:
        glm_ok = chat(json.dumps(REQ_MOVIE))
        beam_down = reply(500, "upstream error")

        def route(rec):
            model = json.loads(rec["body"])["model"]
            return (beam_down if model == "beam-free" else glm_ok)(rec)

        h.server.routes[("POST", "/v1/chat/completions")] = route
        check("primary model is beam-free", ma.CFG["HERMES_MODEL"] == "beam-free")
        check("fallback model is glm-5.3-flash",
              ma.CFG["HERMES_FALLBACK_MODEL"] == "glm-5.3-flash")
        out = ma.extract_request(111, "pelicula Dune 2021")
        check("extraction yields a movie request",
              out.get("action") == "request" and out.get("media_type") == "movie",
              repr(out))
        check("query and year survive the fallback",
              out.get("query") == "Dune" and out.get("year") == 2021, repr(out))
        models = [json.loads(c["body"])["model"] for c in h.server.calls
                  if c["method"] == "POST"]
        check("beam-free tried first, then glm-5.3-flash",
              models == ["beam-free", "glm-5.3-flash"], repr(models))
    finally:
        h.close()


def test_radarr_hd1080_custom_formats():
    """Radarr add: HD-1080p profile posted; Custom Format scores untouched"""
    section("Radarr add (HD-1080p, Custom Format scores intact)")
    h = Harness()
    try:
        h.radarr_catalog()
        rid = h.create("movie", "Dune (2021)")
        req = ma.db_get(rid)
        check("request records the Radarr id", req["radarr_id"] == RADARR_ID,
              repr(req["radarr_id"]))
        posts = h.hits("POST", "/api/v3/movie")
        check("exactly one Radarr add", len(posts) == 1, str(len(posts)))
        body = json.loads(posts[0]["body"]) if posts else {}
        check("add uses the HD-1080p profile id",
              body.get("qualityProfileId") == HD_1080P_ID, repr(body))
        check("add targets the movie root folder",
              body.get("rootFolderPath") == "/data/media/movies", repr(body))
        check("add carries the TMDB id", body.get("tmdbId") == TMDB_DUNE, repr(body))
        check("add searches on creation",
              (body.get("addOptions") or {}).get("searchForMovie") is True)
        check("add does not override custom formats",
              "formatItems" not in body and "customFormats" not in body, repr(body))
        mutating = [c["method"] + " " + c["path"] for c in h.server.calls
                    if c["method"] in ("PUT", "PATCH", "DELETE")
                    or "qualityprofile" in c["path"] or "customformat" in c["path"]]
        check("no profile or custom-format call reaches Radarr",
              mutating == [], repr(mutating))
        check("the posted profile id is the one Radarr names HD-1080p",
              HD_PROFILE["id"] == HD_1080P_ID and HD_PROFILE["name"] == "HD-1080p")
    finally:
        h.close()


def test_state_machine_full_chain():
    """State machine: requested -> found -> downloading -> preparing -> ready"""
    section("State machine: full lifecycle")
    h = Harness()
    try:
        h.radarr_catalog()
        rid = h.create("movie", "Dune (2021)")
        states = []

        def snap():
            states.append(ma.db_get(rid)["state"])

        h.clock.t = 1000
        h.sweep(rid, [])
        snap()
        check("starts requested", states[-1] == "requested", repr(states))

        h.radarr_queue()
        h.sweep(rid, [])
        snap()
        check("Radarr queue gaining the movie makes it found", states[-1] == "found",
              repr(states))
        check("found is announced once", ma.db_get(rid)["announced_found"] == 1)

        h.clock.t = 1045
        h.sweep(rid, [torrent(0.10, 500)])
        snap()
        check("one sample is not a download yet", states[-1] == "found", repr(states))

        h.clock.t = 1090
        h.sweep(rid, [torrent(0.15, 500)])
        snap()
        check("two advancing samples with dlspeed>0 -> downloading",
              states[-1] == "downloading", repr(states))

        h.radarr_file(RADARR_ID, has_file=True)
        h.sweep(rid, [])
        snap()
        r = ma.db_get(rid)
        check("Radarr import with normalizer pending -> preparing",
              states[-1] == "preparing", repr(states))
        check("media path recorded from Radarr", r["media_path"] == MOVIE_PATH,
              repr(r["media_path"]))

        h.sweep(rid, [])
        check("preparing is not re-announced", len(h.texts()) == 4, repr(h.texts()))

        h.write_norm_log(["start: " + MOVIE_PATH, "done: " + MOVIE_PATH])
        h.bazarr_route([{"code3": "es-mx"}])
        h.sweep(rid, [])
        snap()
        r = ma.db_get(rid)
        check("normalizer done + Bazarr sidecar -> ready", states[-1] == "ready",
              repr(states))
        check("Bazarr sidecar recorded as subtitle status s\u00ed",
              r["subtitle_status"] == "s\u00ed", repr(r["subtitle_status"]))
        check("ready is announced once", r["announced_ready"] == 1)

        texts = h.texts()
        check("exact message sequence",
              len(texts) == 5 and texts[0] == "Buscando *Dune (2021)*\u2026"
              and texts[1].startswith("Encontrada en qBittorrent:")
              and texts[2] == "Descarga iniciada \u2014 15% (1.0 GiB)"
              and texts[3] == "Descargada \u2014 optimizando para la TV"
              and texts[4] == "Lista para ver: *Dune* \u2014 subt\u00edtulos es-LA: s\u00ed",
              repr(texts))
        trail = [s for i, s in enumerate(states) if i == 0 or s != states[i - 1]]
        check("state trail is requested->found->downloading->preparing->ready",
              trail == ["requested", "found", "downloading", "preparing", "ready"],
              repr(states))
    finally:
        h.close()


def test_found_by_qbt_name_and_download_gate():
    """qBittorrent name match -> found; 0-speed add stalls, never downloads"""
    section("found via qBittorrent; 0-speed stall gate")
    h = Harness()
    try:
        rid = h.make()
        h.sweep(rid, [torrent(0.0, 0)])
        r = ma.db_get(rid)
        check("qBt name match -> found", r["state"] == "found", r["state"])
        check("found message names the torrent",
              h.texts() == ["Encontrada en qBittorrent: *Dune.2021.1080p.BluRay*"],
              repr(h.texts()))
    finally:
        h.close()

    h = Harness()
    try:
        rid = h.make(state="found", announced_found=1, found_at=iso_ago(660))
        h.clock.t = 1000
        h.sweep(rid, [torrent(0.0, 0)])
        h.clock.t = 1045
        h.sweep(rid, [torrent(0.0, 0)])
        r = ma.db_get(rid)
        check("0-speed add after 10 min is stalled, not downloading",
              r["state"] == "found" and r["announced_stalled"] == 1, repr(r["state"]))
        check("stall notice sent exactly once",
              h.texts() == ["Descarga detenida/sin seeds \u2014 reintentando"],
              repr(h.texts()))
        check("no 'Descarga iniciada' for a stalled add",
              not any("iniciada" in t for t in h.texts()), repr(h.texts()))
    finally:
        h.close()

    h = Harness()
    try:
        rid = h.make(state="found", announced_found=1, found_at=iso_ago(60))
        h.clock.t = 1000
        h.sweep(rid, [torrent(0.0, 0)])
        h.clock.t = 1045
        h.sweep(rid, [torrent(0.10, 0)])
        h.clock.t = 1090
        h.sweep(rid, [torrent(0.15, 0)])
        check("young 0-speed add stays found and silent",
              ma.db_get(rid)["state"] == "found" and h.tg == [], repr(h.texts()))
    finally:
        h.close()


def test_restart_no_duplicates():
    """Anti-spam: last_notified_state persisted; zero duplicates across restarts"""
    section("Anti-spam across daemon restart")
    h = Harness()
    try:
        rid = h.make(radarr_id=RADARR_ID)
        h.clock.t = 1000
        h.sweep(rid, [torrent(0.0, 0)])
        h.clock.t = 1045
        h.sweep(rid, [torrent(0.10, 500)])
        check("pre-restart: downloading announced",
              ma.db_get(rid)["state"] == "downloading", ma.db_get(rid)["state"])
        before = list(h.texts())
        check("pre-restart: found + downloading messages sent",
              before == ["Encontrada en qBittorrent: *Dune.2021.1080p.BluRay*",
                         "Descarga iniciada \u2014 10% (1.0 GiB)"], repr(before))

        h.restart()
        conn = sqlite3.connect(ma.DB_PATH)
        row = conn.execute("SELECT state, last_notified_state, announced_found, "
                           "announced_downloading FROM media_requests WHERE id=?",
                           (rid,)).fetchone()
        conn.close()
        check("last_notified_state persisted in SQLite",
              row is not None and row[1] == "downloading", repr(row))
        check("found/downloading flags persisted",
              row is not None and row[2] == 1 and row[3] == 1, repr(row))

        h.clock.t = 1135
        h.sweep_all([torrent(0.20, 500)])
        h.restart()
        h.clock.t = 1180
        h.sweep_all([torrent(0.25, 500)])
        h.sweep_all([torrent(0.25, 500)])
        check("replay after restart adds no messages", h.texts() == before,
              repr(h.texts()))

        h.radarr_file(RADARR_ID, has_file=True)
        h.restart()
        h.sweep_all([])
        h.restart()
        h.sweep_all([])
        h.sweep_all([])
        check("import after restart announces preparing once",
              h.texts().count("Descargada \u2014 optimizando para la TV") == 1,
              repr(h.texts()))

        h.write_norm_log(["done: " + MOVIE_PATH])
        h.bazarr_route([{"code3": "es-mx"}])
        h.restart()
        h.sweep_all([])
        r = ma.db_get(rid)
        check("ready after restart is flagged",
              r["state"] == "ready" and r["announced_ready"] == 1, repr(r["state"]))
        check("ready row leaves the active set",
              rid not in [x["id"] for x in ma.db_active()])
        h.restart()
        h.sweep_all([])
        texts = h.texts()
        check("zero duplicate Telegram messages across restarts",
              len(texts) == len(set(texts)), repr(texts))
        check("final message sequence (no repeats)",
              len(texts) == 4 and texts[0].startswith("Encontrada en qBittorrent:")
              and texts[1] == "Descarga iniciada \u2014 10% (1.0 GiB)"
              and texts[2] == "Descargada \u2014 optimizando para la TV"
              and texts[3].startswith("Lista para ver:"), repr(texts))
    finally:
        h.close()


def test_split_host_urls_from_env():
    """Split-host: every *_URL comes from the environment; no 192.168.122.10"""
    section("Split-host portability")
    h = Harness()
    try:
        env = {k: "http://media-host-%s.test:%d" % (k.split("_")[0].lower(), 9000 + i)
               for i, k in enumerate(URL_KEYS)}
        env["RADARR_URL"] = h.server.url
        with mock.patch.object(ma, "ENV_FILE", os.path.join(h.tmp, "absent.env")), \
                mock.patch.dict(os.environ, env):
            ma.load_config()
        for k in URL_KEYS:
            check("%s read from the environment" % k, ma.CFG[k] == env[k], ma.CFG[k])

        h.radarr_file(RADARR_ID, has_file=True)
        info = ma.radarr_movie(RADARR_ID)
        check("daemon calls the env-provided Radarr URL",
              bool(h.hits("GET", "/api/v3/movie/%d" % RADARR_ID)) and info is not None,
              repr(info))

        src = open(ma.__file__, encoding="utf-8").read()
        check("media_assistant.py has no 192.168.122.10",
              "192.168.122.10" not in src)
        ips = set(re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", src))
        check("only loopback IP literals in media_assistant.py",
              ips <= {"127.0.0.1"}, repr(sorted(ips)))
        check("every *_URL key is wired through CFG",
              all('"%s"' % k in src for k in URL_KEYS))
    finally:
        h.close()


def test_public_repo_no_secrets_tracked():
    """Public repo: no .env/.key/.pem/.out/.log/host-key file tracked"""
    section("Public-repo tracked-file hygiene")
    # root runs this suite but the repo is owned by jordan, so git would abort
    # with 'fatal: detected dubious ownership' — every git call therefore
    # carries -c safe.directory=<repo>.
    git_safe = ["git", "-c", "safe.directory=%s" % ROOT]
    out = subprocess.run(git_safe + ["ls-files", "-z"], cwd=ROOT,
                         capture_output=True, text=True)
    check("git ls-files succeeds", out.returncode == 0, out.stderr.strip())
    files = [f for f in out.stdout.split("\0") if f]
    check("repository has tracked files", len(files) > 0)
    banned = ["*.env", "*.key", "*.pem", "*.out", "*.log", "id_ed25519*",
              "known_hosts", "qbt_webui_password"]
    hits = [f for f in files
            if any(fnmatch.fnmatch(os.path.basename(f), p) for p in banned)]
    check("no banned secret-shaped file is tracked", hits == [], repr(hits))

    unignored = [name for name in ("x.env", "x.key", "x.pem", "x.out", "x.log",
                                   "id_ed25519", "known_hosts")
                 if subprocess.run(git_safe + ["check-ignore", "-q", name],
                                   cwd=ROOT).returncode != 0]
    check("gitignore covers the secret-shaped names", unignored == [], repr(unignored))


# --------------------------------------------------------------------------- #
SCENARIOS = [
    test_telegram_allowlist,
    test_hermes_fallback,
    test_radarr_hd1080_custom_formats,
    test_state_machine_full_chain,
    test_found_by_qbt_name_and_download_gate,
    test_restart_no_duplicates,
    test_split_host_urls_from_env,
    test_public_repo_no_secrets_tracked,
]

if __name__ == "__main__":
    for scenario in SCENARIOS:
        try:
            scenario()
        except Exception:  # noqa: BLE001
            check("%s raised" % scenario.__name__, False, traceback.format_exc())
    print("\nVERIFY_FAILS=%d" % fails)
    sys.exit(1 if fails else 0)
