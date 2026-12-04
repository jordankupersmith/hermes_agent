#!/usr/bin/env python3
"""Offline mock tests for media_assistant.py (SystemBuild Phase 6, Subtask 6.2).

No VM, no network, no real credentials. Every HTTP dependency (Hermes, Radarr,
Sonarr, Lidarr, Bazarr, qBittorrent, Jellyseerr) is pointed at one canned-JSON
server bound to 127.0.0.1 on an ephemeral port. Telegram is captured at tg_api,
so the exact sendMessage payloads are asserted. qBittorrent sampling runs on a
fake clock; DB timestamps are written relative to the real clock so the age
checks stay deterministic without sleeping.

Run:  python3 tests/test_media_assistant.py
"""
import contextlib
import datetime
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import media_assistant as ma  # noqa: E402

REAL_TG_API = ma.tg_api
REAL_ADD_TO_ARR = ma.add_to_arr
REAL_LOG = ma.log
REAL_SQLITE_CONNECT = sqlite3.connect

GIB = 1024 ** 3
MOVIE_PATH = "/data/media/movies/Dune (2021)/Dune.mkv"
TEST_KEY = "test-key-not-real"
TG_URL = "https://api.telegram.org/bot000000:TEST-TOKEN/sendMessage"

REQ_MOVIE = {"action": "request", "media_type": "movie", "query": "Dune",
             "year": 2021, "season": None, "reply": None}
JELLY_PENDING = [{"id": 7, "media": {"mediaType": "movie", "title": "Dune", "tmdbId": 438631}}]
JELLY_APPROVED = JELLY_PENDING + [
    {"id": 8, "media": {"mediaType": "tv", "title": "Severance", "tmdbId": 95396}}]


def reply(status, payload=None, headers=None):
    return lambda rec: (status, payload, headers or {})


def chat(content):
    return reply(200, {"choices": [{"message": {"content": content}}]})


def iso_ago(seconds):
    dt = datetime.datetime.now() - datetime.timedelta(seconds=seconds)
    return dt.replace(microsecond=0).isoformat()


def closed_port_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return "http://127.0.0.1:%d" % port


def torrent(progress, dlspeed, name="Dune.2021.1080p.BluRay", size=GIB):
    return {"name": name, "hash": "a" * 40, "progress": progress,
            "size": size, "dlspeed": dlspeed}


class Clock:
    def __init__(self, t):
        self.t = t

    def time(self):
        return self.t


class FakeServer:
    """Canned-JSON HTTP server on 127.0.0.1. routes: (METHOD, path) -> fn(rec)."""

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
                elif isinstance(payload, bytes):
                    body, ctype = payload, "application/octet-stream"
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


class _FailingConn:
    """Stands in for sqlite3.Connection and rejects statements containing `reject`."""

    def __init__(self, real, reject, log):
        self._real = real
        self._reject = reject
        self._log = log

    def execute(self, sql, params=()):
        self._log.append(sql)
        if any(r in sql for r in self._reject):
            raise sqlite3.OperationalError("simulated rejection: %s" % sql)
        return self._real.execute(sql, params)

    def executescript(self, sql):
        return self._real.executescript(sql)

    def commit(self):
        return self._real.commit()

    def close(self):
        return self._real.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ma-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tg = []
        self.logs = []
        # Each test starts with no pending /remove context (D3 reminder state).
        with ma._REMOVE_PENDING_LOCK:
            ma._REMOVE_PENDING.clear()
        self.clock = Clock(1_000_000)
        self.server = FakeServer().start()
        self.addCleanup(self.server.stop)

        self._patch(ma, "DB_PATH", os.path.join(self.tmp, "requests.db"))
        self._patch(ma, "NORMALIZER_LOG", os.path.join(self.tmp, "media-normalize.log"))
        self._patch(ma, "ENV_FILE", os.path.join(self.tmp, "absent.env"))
        self._patch(ma, "REDACT", set())
        self._patch(ma, "time", self.clock)
        self._patch(ma, "_qbt", None)
        self._patch(ma, "_RADARR_QP_CACHE", {"id": None, "ts": 0})
        self._patch(ma, "tg_api", self._record_tg)
        self._patch(ma, "log", self._record_log)
        self._patch(ma, "add_to_arr", lambda req: {})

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
        p = mock.patch.dict(ma.CFG, cfg)
        p.start()
        self.addCleanup(p.stop)

    def _patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def _record_tg(self, method, payload=None):
        self.tg.append((method, payload))
        return {"ok": True}

    def _record_log(self, level, msg, *args):
        self.logs.append((level, msg % args if args else msg))

    def texts(self):
        return [p["text"] for m, p in self.tg if m == "sendMessage"]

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

    def sweep(self, rid, torrents=(), norm=()):
        ma.process_request(ma.db_get(rid), list(torrents), list(norm))

    def restart(self):
        ma._qbt = None
        ma._RADARR_QP_CACHE.update(id=None, ts=0)

    def radarr_file(self, radarr_id=3, has_file=True):
        movie = {"id": radarr_id, "hasFile": has_file,
                 "movieFile": {"path": MOVIE_PATH} if has_file else None,
                 "path": "/data/media/movies/Dune (2021)"}
        self.server.routes[("GET", "/api/v3/movie/%d" % radarr_id)] = reply(200, movie)
        self.server.routes[("GET", "/api/v3/queue")] = reply(200, {"records": []})

    def bazarr_route(self, subs, path="/api/movies"):
        self.server.routes[("GET", path)] = reply(200, {"data": [{"subtitles": subs}]})

    def route_hermes(self, by_model):
        def route(rec):
            model = json.loads(rec["body"])["model"]
            return by_model.get(model, reply(500, {"error": "unexpected model"}))(rec)
        self.server.routes[("POST", "/v1/chat/completions")] = route

    def hermes_models(self):
        return [json.loads(c["body"])["model"] for c in self.server.calls
                if urllib.parse.urlsplit(c["path"]).path == "/v1/chat/completions"]


# --------------------------------------------------------------------------- #
class SchemaTests(Base):
    def test_schema_has_state_and_notification_columns(self):
        conn = ma.open_db()
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(media_requests)")}
        conn.close()
        for c in ("state", "last_notified_state", "announced_found",
                  "announced_downloading", "announced_stalled", "announced_preparing",
                  "announced_ready", "timeout_6h_sent", "timeout_48h_sent",
                  "dl_samples", "subtitle_status", "radarr_id", "sonarr_id", "lidarr_id"):
            self.assertIn(c, cols)

    def test_open_db_creates_parent_dir_and_is_idempotent(self):
        self._patch(ma, "DB_PATH", os.path.join(self.tmp, "nested", "dir", "r.db"))
        ma.open_db().close()
        ma.open_db().close()
        self.assertTrue(os.path.isfile(ma.DB_PATH))

    def test_wal_is_preferred(self):
        conn = ma.open_db()
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.close()
        self.assertEqual(mode, "wal")

    def test_falls_back_to_delete_when_wal_rejected(self):
        log = []
        with mock.patch.object(ma.sqlite3, "connect", lambda *a, **k: _FailingConn(
                REAL_SQLITE_CONNECT(*a, **k), ("journal_mode=WAL",), log)):
            ma.open_db().close()
        self.assertIn("PRAGMA journal_mode=DELETE", log)
        real = REAL_SQLITE_CONNECT(ma.DB_PATH)
        mode = real.execute("PRAGMA journal_mode").fetchone()[0]
        names = [r[0] for r in real.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        real.close()
        self.assertEqual(mode, "delete")
        self.assertIn("media_requests", names)

    def test_schema_created_even_when_both_journal_modes_rejected(self):
        log = []
        with mock.patch.object(ma.sqlite3, "connect", lambda *a, **k: _FailingConn(
                REAL_SQLITE_CONNECT(*a, **k), ("journal_mode=",), log)):
            ma.open_db().close()
        real = REAL_SQLITE_CONNECT(ma.DB_PATH)
        names = [r[0] for r in real.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        real.close()
        self.assertIn("media_requests", names)

    def test_insert_defaults(self):
        rid = ma.db_insert({"chat_id": 111, "user_id": 111, "media_type": "movie",
                            "query": "Dune", "title": "Dune", "year": 2021})
        row = ma.db_get(rid)
        self.assertEqual(row["state"], "requested")
        self.assertEqual(row["source"], "telegram")
        self.assertEqual(row["announced_found"], 0)
        self.assertIsNone(row["radarr_id"])


# --------------------------------------------------------------------------- #
class ConfigAllowlistTests(Base):
    def test_load_config_parses_allowlist_from_env_file(self):
        path = os.path.join(self.tmp, "media-assistant.env")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("# comment\nTELEGRAM_ALLOWED_IDS=111, 222 ,abc,333\n")
        self._patch(ma, "ENV_FILE", path)
        with mock.patch.dict(os.environ), contextlib.redirect_stdout(io.StringIO()):
            os.environ.pop("TELEGRAM_ALLOWED_IDS", None)
            ma.load_config()
        self.assertEqual(ma.CFG["_ALLOWED_IDS"], [111, 222, 333])
        self.assertEqual(ma.CFG["_OWNER_ID"], 111)

    def test_is_allowed_only_listed_ids(self):
        self.assertTrue(ma.is_allowed(111))
        self.assertFalse(ma.is_allowed(999))

    def test_unauthorized_user_is_dropped_silently(self):
        ma.handle_update({"message": {"from": {"id": 999}, "chat": {"id": 999},
                                      "text": "/movie Dune (2021)"}})
        ma.handle_update({"message": {"from": {"id": 999}, "chat": {"id": 999},
                                      "text": "quiero ver Dune"}})
        self.assertEqual(self.tg, [])
        self.assertEqual(self.server.calls, [])
        self.assertEqual(ma.db_all_for_chat(999), [])

    def test_authorized_movie_command_acks_and_tracks_request(self):
        ma.handle_update({"message": {"from": {"id": 111}, "chat": {"id": 111},
                                      "text": "/movie Dune (2021)"}})
        rows = ma.db_all_for_chat(111)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["title"], rows[0]["year"], rows[0]["media_type"]),
                         ("Dune", 2021, "movie"))
        self.assertEqual(rows[0]["last_notified_state"], "requested")
        self.assertEqual(self.tg, [("sendMessage", {
            "chat_id": 111, "text": "Buscando *Dune (2021)*\u2026",
            "parse_mode": "Markdown", "disable_web_page_preview": "true"})])

    def test_log_redacts_known_secrets(self):
        ma.REDACT.add(TEST_KEY)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            REAL_LOG("info", "key=%s", TEST_KEY)
        self.assertNotIn(TEST_KEY, buf.getvalue())
        self.assertIn("***", buf.getvalue())


# --------------------------------------------------------------------------- #
class TelegramTests(Base):
    def test_send_message_wire_payload(self):
        self._patch(ma, "tg_api", REAL_TG_API)
        sent = []

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"ok":true}'

        def fake_urlopen(req, timeout=None):
            sent.append((req.full_url, urllib.parse.parse_qs(req.data.decode())))
            return Resp()

        with mock.patch.object(urllib.request, "urlopen", fake_urlopen):
            ma.tg_send(111, "Buscando *Dune*\u2026")
        self.assertEqual(sent, [(TG_URL, {
            "chat_id": ["111"], "text": ["Buscando *Dune*\u2026"],
            "parse_mode": ["Markdown"], "disable_web_page_preview": ["true"]})])

    def test_long_text_is_truncated(self):
        ma.tg_send(111, "x" * 5000)
        self.assertEqual(len(self.texts()[0]), 3991)
        self.assertTrue(self.texts()[0].endswith("\u2026"))

    def test_empty_text_is_not_sent(self):
        ma.tg_send(111, "")
        self.assertEqual(self.tg, [])

    def test_no_token_means_no_network(self):
        self._patch(ma, "tg_api", REAL_TG_API)
        ma.CFG["TELEGRAM_BOT_TOKEN"] = ""
        with mock.patch.object(urllib.request, "urlopen",
                               side_effect=AssertionError("network used")):
            self.assertIsNone(REAL_TG_API("sendMessage", {"chat_id": 111, "text": "x"}))

    def test_network_failure_returns_none(self):
        self._patch(ma, "tg_api", REAL_TG_API)
        with mock.patch.object(urllib.request, "urlopen",
                               side_effect=urllib.error.URLError("refused")):
            self.assertIsNone(REAL_TG_API("sendMessage", {"chat_id": 111, "text": "x"}))

    def test_md_escape_protects_markdown(self):
        self.assertEqual(ma.md_escape("a_b*c[d"), "a\\_b\\*c\\[d")


# --------------------------------------------------------------------------- #
class HermesTests(Base):
    def test_primary_beam_free_used_and_fallback_not_called(self):
        self.route_hermes({"beam-free": chat(json.dumps(REQ_MOVIE))})
        out = ma.extract_request(111, "pelicula Dune 2021")
        self.assertEqual(out["action"], "request")
        self.assertEqual(out["media_type"], "movie")
        self.assertEqual(out["query"], "Dune")
        self.assertEqual(self.hermes_models(), ["beam-free"])
        call = self.hits("POST", "/v1/chat/completions")[-1]
        self.assertEqual(call["headers"].get("Authorization"), "Bearer " + TEST_KEY)
        self.assertEqual(call["headers"].get("X-Hermes-Session-Key"), "tg-111")
        self.assertFalse(json.loads(call["body"])["stream"])

    def test_http_error_on_primary_falls_back_to_glm(self):
        self.route_hermes({"glm-5.3-flash": chat(json.dumps(REQ_MOVIE))})
        out = ma.extract_request(111, "pelicula Dune 2021")
        self.assertEqual(out["query"], "Dune")
        self.assertEqual(self.hermes_models(), ["beam-free", "glm-5.3-flash"])

    def test_bad_json_on_primary_falls_back_to_glm_then_heuristic(self):
        # Spec: fallback on bad JSON as well as HTTP failure. Primary returns
        # unparseable text -> retry on glm-5.3-flash; if that also yields nothing,
        # fall through to the heuristic.
        self.route_hermes({"beam-free": chat("no estoy seguro, quizá sea una película")})
        out = ma.extract_request(111, "quiero la pelicula Dune 2021")
        self.assertEqual(out["action"], "request")
        self.assertEqual(out["media_type"], "movie")
        self.assertEqual(out["year"], 2021)
        self.assertEqual(self.hermes_models(), ["beam-free", "glm-5.3-flash"])

    def test_both_models_down_uses_heuristic_chat_reply(self):
        self.route_hermes({})
        out = ma.extract_request(111, "hola que tal")
        self.assertEqual(out["action"], "chat")
        self.assertIn("/movie", out["reply"])
        self.assertEqual(self.hermes_models(), ["beam-free", "glm-5.3-flash"])

    def test_fenced_json_is_parsed(self):
        fenced = ("```json\n{\"action\": \"chat\", \"media_type\": \"unknown\", "
                  "\"reply\": \"¡Hola!\"}\n```")
        self.route_hermes({"beam-free": chat(fenced)})
        out = ma.extract_request(111, "hola")
        self.assertEqual(out["reply"], "¡Hola!")

    def test_unreachable_hermes_does_not_raise(self):
        ma.CFG["HERMES_URL"] = closed_port_url() + "/v1/chat/completions"
        out = ma.extract_request(111, "hola que tal")
        self.assertEqual(out["action"], "chat")

    def test_natural_language_request_creates_tracked_request(self):
        self.route_hermes({"beam-free": chat(json.dumps(REQ_MOVIE))})
        ma.handle_natural(111, 111, "quiero ver Dune")
        rows = ma.db_all_for_chat(111)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Dune")
        self.assertEqual(self.texts(), ["Buscando *Dune*\u2026"])

    def test_chat_reply_is_echoed_to_chat(self):
        self.route_hermes({"beam-free": chat(json.dumps(
            {"action": "chat", "media_type": "unknown", "reply": "¡Hola! ¿Qué tal?"}))})
        ma.handle_natural(111, 111, "hola")
        self.assertEqual(self.texts(), ["¡Hola! ¿Qué tal?"])
        self.assertEqual(ma.db_all_for_chat(111), [])


# --------------------------------------------------------------------------- #
class RadarrTests(Base):
    def movies(self, profile_ids):
        self.server.routes[("GET", "/api/v3/movie")] = reply(
            200, [{"id": i + 1, "qualityProfileId": q} for i, q in enumerate(profile_ids)])

    def lookup(self):
        self.server.routes[("GET", "/api/v3/movie/lookup")] = reply(200, [
            {"title": "Dune", "year": 2021, "tmdbId": 438631,
             "minimumAvailability": "released"}])

    def test_single_distinct_profile_is_used_and_cached(self):
        self.movies([4, 4, 4])
        self.assertEqual(ma.radarr_quality_profile_id(), 4)
        self.assertEqual(ma.radarr_quality_profile_id(), 4)
        self.assertEqual(len(self.hits("GET", "/api/v3/movie")), 1)

    def test_movies_without_profile_id_are_ignored(self):
        self.movies([None, 4])
        self.assertEqual(ma.radarr_quality_profile_id(), 4)

    def test_multiple_profiles_refused_and_not_added(self):
        self.movies([4, 6])
        self.lookup()
        self.assertIsNone(ma.radarr_quality_profile_id())
        self.assertIsNone(ma.radarr_add("Dune", 2021, None))
        self.assertEqual(self.hits("POST", "/api/v3/movie"), [])

    def test_empty_library_never_guesses_profile_one(self):
        self.movies([])
        self.lookup()
        self.assertIsNone(ma.radarr_quality_profile_id())
        self.assertIsNone(ma.radarr_add("Dune", 2021, None))
        self.assertEqual(self.hits("POST", "/api/v3/movie"), [])

    def test_add_posts_resolved_profile_and_returns_radarr_id(self):
        self.movies([4, 4])
        self.lookup()
        self.server.routes[("POST", "/api/v3/movie")] = reply(201, {"id": 77})
        self.assertEqual(ma.radarr_add("Dune", 2021, 4), 77)
        post = self.hits("POST", "/api/v3/movie")[0]
        body = json.loads(post["body"])
        self.assertEqual(body["qualityProfileId"], 4)
        self.assertEqual(body["rootFolderPath"], "/data/media/movies")
        self.assertEqual(body["tmdbId"], 438631)
        self.assertEqual(post["headers"].get("X-Api-Key"), "radarr-test")

    def test_add_to_arr_movie_sets_radarr_id(self):
        self._patch(ma, "add_to_arr", REAL_ADD_TO_ARR)
        self.movies([4])
        self.lookup()
        self.server.routes[("POST", "/api/v3/movie")] = reply(201, {"id": 77})
        ids = ma.add_to_arr({"media_type": "movie", "title": "Dune", "query": "Dune",
                             "year": 2021, "season": None})
        self.assertEqual(ids, {"radarr_id": 77})

    def test_add_to_arr_ambiguous_profiles_returns_empty(self):
        self._patch(ma, "add_to_arr", REAL_ADD_TO_ARR)
        self.movies([4, 6])
        self.lookup()
        ids = ma.add_to_arr({"media_type": "movie", "title": "Dune", "query": "Dune",
                             "year": 2021, "season": None})
        self.assertEqual(ids, {})
        self.assertEqual(self.hits("POST", "/api/v3/movie"), [])

    def test_lookup_error_is_graceful(self):
        self._patch(ma, "add_to_arr", REAL_ADD_TO_ARR)
        self.movies([4])
        self.server.routes[("GET", "/api/v3/movie/lookup")] = reply(500, "boom")
        self.assertEqual(ma.add_to_arr({"media_type": "movie", "title": "Dune",
                                        "query": "Dune", "year": 2021, "season": None}), {})
        self.assertEqual(self.hits("POST", "/api/v3/movie"), [])

    def test_movies_endpoint_error_returns_none(self):
        self.server.routes[("GET", "/api/v3/movie")] = reply(500, "boom")
        self.assertIsNone(ma.radarr_quality_profile_id())


# --------------------------------------------------------------------------- #
class QBtTests(Base):
    def qbt_routes(self, torrents=None, login_ok=True):
        def login(rec):
            if not login_ok:
                return reply(200, "Fails.")(rec)
            return reply(200, "Ok.", {"Set-Cookie": "SID=sess-123; path=/"})(rec)

        def info(rec):
            if "SID=sess-123" not in (rec["headers"].get("Cookie") or ""):
                return reply(403, "Forbidden")(rec)
            return reply(200, torrents if torrents is not None else [])(rec)

        self.server.routes[("POST", "/api/v2/auth/login")] = login
        self.server.routes[("GET", "/api/v2/torrents/info")] = info

    def test_login_then_torrents_pins_host_header_and_keeps_cookie(self):
        self.qbt_routes(torrents=[{"name": "Dune.2021"}])
        client = ma.QBtClient(self.server.url, "admin", "qbt-test-pass")
        self.assertEqual(client.get_torrents(), [{"name": "Dune.2021"}])
        login = self.hits("POST", "/api/v2/auth/login")[0]
        info = self.hits("GET", "/api/v2/torrents/info")[-1]
        self.assertEqual(info["headers"].get("Host"), "localhost:8080")
        self.assertEqual(info["headers"].get("Referer"), "http://localhost:8080/")
        self.assertIn("SID=sess-123", info["headers"].get("Cookie"))
        self.assertEqual(login["headers"].get("Host"), "localhost:8080")
        self.assertIn("SID", [c.name for c in client.cj])
        form = urllib.parse.parse_qs(login["body"].decode())
        self.assertEqual(form["username"], ["admin"])
        self.assertEqual(form["password"], ["qbt-test-pass"])

    def test_expired_session_relogs_in_once(self):
        state = {"n": 0}

        def info(rec):
            state["n"] += 1
            if state["n"] == 1:
                return reply(403, "Forbidden")(rec)
            return reply(200, [{"name": "x"}])(rec)

        self.server.routes[("POST", "/api/v2/auth/login")] = reply(
            200, "Ok.", {"Set-Cookie": "SID=sess-123; path=/"})
        self.server.routes[("GET", "/api/v2/torrents/info")] = info
        client = ma.QBtClient(self.server.url, "admin", "qbt-test-pass")
        self.assertEqual(client.get_torrents(), [{"name": "x"}])
        self.assertEqual(len(self.hits("POST", "/api/v2/auth/login")), 2)

    def test_bad_password_returns_none(self):
        self.qbt_routes(login_ok=False)
        client = ma.QBtClient(self.server.url, "admin", "wrong")
        self.assertIsNone(client.get_torrents())
        self.assertFalse(client.authed)

    def test_unreachable_qbt_returns_none(self):
        client = ma.QBtClient(closed_port_url(), "admin", "x")
        self.assertIsNone(client.get_torrents())

    def test_factory_uses_configured_url(self):
        self.assertEqual(ma.qbt_client().base, self.server.url)


# --------------------------------------------------------------------------- #
class BazarrTests(Base):
    def test_movie_lookup_uses_radarrid_array_param(self):
        self.bazarr_route([{"code3": "es-mx"}])
        self.assertEqual(ma.bazarr_subtitle_status({"media_type": "movie", "radarr_id": 3}),
                         "sí")
        self.assertEqual(self.hits("GET", "/api/movies")[-1]["path"],
                         "/api/movies?radarrid[]=3")

    def test_series_lookup_uses_seriesid_array_param(self):
        self.bazarr_route([{"code3": "ES-419"}], path="/api/series")
        self.assertEqual(ma.bazarr_subtitle_status({"media_type": "tv", "sonarr_id": 5}),
                         "sí")
        self.assertEqual(self.hits("GET", "/api/series")[-1]["path"],
                         "/api/series?seriesid[]=5")

    def test_spanish_without_latam_code_is_pendiente(self):
        self.bazarr_route([{"code3": "spa"}])
        self.assertEqual(ma.bazarr_subtitle_status({"media_type": "movie", "radarr_id": 3}),
                         "pendiente")

    def test_empty_subtitles_is_pendiente(self):
        self.bazarr_route([])
        self.assertEqual(ma.bazarr_subtitle_status({"media_type": "movie", "radarr_id": 3}),
                         "pendiente")

    def test_no_arr_id_is_na_without_http(self):
        self.assertEqual(ma.bazarr_subtitle_status({"media_type": "movie"}), "n/a")
        self.assertEqual(self.server.calls, [])

    def test_music_is_na(self):
        self.assertEqual(ma.bazarr_subtitle_status({"media_type": "music", "lidarr_id": 8}),
                         "n/a")
        self.assertEqual(self.server.calls, [])

    def test_bazarr_error_is_pendiente(self):
        self.server.routes[("GET", "/api/movies")] = reply(500, "boom")
        self.assertEqual(ma.bazarr_subtitle_status({"media_type": "movie", "radarr_id": 3}),
                         "pendiente")


# --------------------------------------------------------------------------- #
class JellyseerrTests(Base):
    def setUp(self):
        super().setUp()

        def requests(rec):
            flt = urllib.parse.parse_qs(urllib.parse.urlsplit(rec["path"]).query)
            pick = JELLY_PENDING if flt.get("filter") == ["pending"] else JELLY_APPROVED
            return reply(200, {"results": pick})(rec)

        self.server.routes[("GET", "/api/v1/request")] = requests
        self.server.routes[("GET", "/api/v3/movie")] = reply(200, [{"id": 42}])
        self.server.routes[("GET", "/api/v3/series")] = reply(200, [{"id": 5}])

    def test_discovery_dedups_across_pending_and_approved(self):
        ma.discover_jellyseerr()
        rows = ma.db_all_for_chat(111)
        self.assertEqual(sorted(r["external_id"] for r in rows), ["7", "8"])
        self.assertTrue(all(r["source"] == "jellyseerr" for r in rows))
        movie = ma.db_find_jellyseerr("movie", 7)
        tv = ma.db_find_jellyseerr("tv", 8)
        self.assertEqual(movie["radarr_id"], 42)
        self.assertEqual(tv["sonarr_id"], 5)
        ma.discover_jellyseerr()
        self.assertEqual(len(ma.db_all_for_chat(111)), 2)

    def test_dedup_is_per_media_type(self):
        self.make(media_type="tv", title="Otra", external_id="7")
        ma.discover_jellyseerr()
        same_id = [r for r in ma.db_all_for_chat(111) if r["external_id"] == "7"]
        self.assertEqual(sorted(r["media_type"] for r in same_id), ["movie", "tv"])

    def test_no_owner_means_no_discovery(self):
        ma.CFG["_OWNER_ID"] = None
        ma.discover_jellyseerr()
        self.assertEqual(self.server.calls, [])

    def test_missing_api_key_means_no_discovery(self):
        ma.CFG["JELLYSEERR_API_KEY"] = ""
        ma.discover_jellyseerr()
        self.assertEqual(self.server.calls, [])

    def test_jellyseerr_error_is_graceful(self):
        self.server.routes[("GET", "/api/v1/request")] = reply(500, "boom")
        ma.discover_jellyseerr()
        self.assertEqual(ma.db_all_for_chat(111), [])


# --------------------------------------------------------------------------- #
class NormalizerTests(Base):
    def write_log(self, lines):
        with open(ma.NORMALIZER_LOG, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    def test_missing_log_reads_as_empty(self):
        self.assertEqual(ma.read_normalizer_lines(), [])

    def test_done_and_already_normalized_lines_mark_path(self):
        self.write_log(["start: " + MOVIE_PATH, "done: " + MOVIE_PATH,
                        "ok(already normalized): /data/media/movies/Arrival (2016)/Arrival.mkv"])
        lines = ma.read_normalizer_lines()
        self.assertTrue(ma.is_normalized(MOVIE_PATH, lines))
        self.assertTrue(ma.is_normalized("/data/media/movies/Arrival (2016)/Arrival.mkv", lines))
        self.assertFalse(ma.is_normalized("/data/media/movies/Blade Runner (1982)/x.mkv", lines))

    def test_start_line_alone_is_not_normalized(self):
        self.write_log(["start: " + MOVIE_PATH])
        self.assertFalse(ma.is_normalized(MOVIE_PATH, ma.read_normalizer_lines()))

    def test_empty_path_and_missing_media_path_are_false(self):
        lines = ["done:", "ok(already normalized):"]
        self.assertFalse(ma.is_normalized(MOVIE_PATH, lines))
        self.assertFalse(ma.is_normalized(None, ["done: " + MOVIE_PATH]))

    def test_path_match_ignores_case_and_trailing_slash(self):
        self.assertTrue(ma.is_normalized(MOVIE_PATH, ["done: /DATA/media/movies/dune (2021)/Dune.MKV/"]))

    def test_folder_level_done_line_matches_file_inside(self):
        self.assertTrue(ma.is_normalized(MOVIE_PATH, ["done: /data/media/movies/Dune (2021)"]))


# --------------------------------------------------------------------------- #
class StateMachineTests(Base):
    def test_requested_to_found_announces_once_with_exact_payload(self):
        rid = self.make()
        self.sweep(rid, [torrent(0.0, 0)])
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "found")
        self.assertEqual(r["release_name"], "Dune.2021.1080p.BluRay")
        self.assertEqual(r["announced_found"], 1)
        self.assertEqual(r["last_notified_state"], "found")
        self.assertEqual(self.tg, [("sendMessage", {
            "chat_id": 111, "text": "Encontrada en qBittorrent: *Dune.2021.1080p.BluRay*",
            "parse_mode": "Markdown", "disable_web_page_preview": "true"})])

    def test_unrelated_torrent_keeps_requested(self):
        rid = self.make()
        self.sweep(rid, [torrent(0.5, 500, name="Arrival.2016.1080p")])
        self.assertEqual(ma.db_get(rid)["state"], "requested")
        self.assertEqual(self.tg, [])

    def test_found_not_resent_on_repeat_sweeps(self):
        rid = self.make()
        self.sweep(rid, [torrent(0.0, 0)])
        self.sweep(rid, [torrent(0.0, 0)])
        self.assertEqual(len(self.texts()), 1)

    def test_persisted_found_flag_prevents_resend_after_restart(self):
        rid = self.make(announced_found=1)
        self.sweep(rid, [torrent(0.0, 0)])
        self.assertEqual(ma.db_get(rid)["state"], "found")
        self.assertEqual(self.tg, [])

    def test_found_to_downloading_requires_two_advancing_samples(self):
        rid = self.make(state="found", announced_found=1, found_at=iso_ago(60))
        self.clock.t = 1000
        self.sweep(rid, [torrent(0.10, 500)])
        self.assertEqual(ma.db_get(rid)["state"], "found")
        self.assertEqual(self.tg, [])
        self.clock.t = 1045
        self.sweep(rid, [torrent(0.15, 500)])
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "downloading")
        self.assertEqual(r["announced_downloading"], 1)
        self.assertEqual(r["last_notified_state"], "downloading")
        self.assertEqual(self.texts(), ["Descarga iniciada — 15% (1.0 GiB)"])

    def test_gate_rejects_unproven_downloads(self):
        cases = {
            "single sample": [(1000, 0.10, 500)],
            "bytes flat": [(1000, 0.10, 500), (1045, 0.10, 500)],
            "speed zero": [(1000, 0.10, 500), (1045, 0.15, 0)],
        }
        for label, samples in cases.items():
            with self.subTest(label):
                rid = self.make(state="found", announced_found=1, found_at=iso_ago(60))
                for t, p, s in samples:
                    self.clock.t = t
                    self.sweep(rid, [torrent(p, s)])
                self.assertEqual(ma.db_get(rid)["state"], "found")
        self.assertEqual(self.tg, [])

    def test_downloading_announced_once_while_progressing(self):
        rid = self.make(state="found", announced_found=1, found_at=iso_ago(60))
        for t, p in ((1000, 0.10), (1045, 0.15), (1090, 0.20), (1135, 0.25)):
            self.clock.t = t
            self.sweep(rid, [torrent(p, 500)])
        self.assertEqual(self.texts(), ["Descarga iniciada — 15% (1.0 GiB)"])

    def test_stall_fires_once_then_resume_is_silent(self):
        d = 0.2 * GIB
        rid = self.make(state="downloading", announced_found=1, announced_downloading=1,
                        found_at=iso_ago(3600), last_progress_at=iso_ago(660),
                        dl_samples=json.dumps([[1000, d, 0]]))
        self.clock.t = 1045
        self.sweep(rid, [torrent(0.2, 0)])
        self.assertEqual(self.texts(), ["Descarga detenida/sin seeds — reintentando"])
        r = ma.db_get(rid)
        self.assertEqual(r["announced_stalled"], 1)
        self.assertEqual(r["last_notified_state"], "stalled")
        self.assertEqual(r["state"], "downloading")
        self.clock.t = 1090
        self.sweep(rid, [torrent(0.2, 0)])
        self.assertEqual(len(self.texts()), 1)
        self.clock.t = 1135
        self.sweep(rid, [torrent(0.25, 300)])
        self.assertEqual(len(self.texts()), 1)
        r = ma.db_get(rid)
        self.assertEqual(r["announced_stalled"], 0)
        self.assertEqual(r["state"], "downloading")

    def test_preparing_after_import_then_ready_on_normalizer_done(self):
        rid = self.make(state="downloading", radarr_id=3, announced_found=1,
                        announced_downloading=1, found_at=iso_ago(3600))
        self.radarr_file(has_file=True)
        self.sweep(rid, [])
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "preparing")
        self.assertEqual(r["media_path"], MOVIE_PATH)
        self.assertIsNotNone(r["import_at"])
        self.assertEqual(r["last_notified_state"], "preparing")
        self.assertEqual(self.texts(), ["Descargada — optimizando para la TV"])
        self.sweep(rid, [])
        self.assertEqual(len(self.texts()), 1)
        self.bazarr_route([{"code3": "es-mx"}])
        self.sweep(rid, [], ["done: " + MOVIE_PATH])
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "ready")
        self.assertEqual(r["subtitle_status"], "sí")
        self.assertEqual(r["announced_ready"], 1)
        self.assertEqual(r["last_notified_state"], "ready")
        self.assertEqual(self.texts()[-1], "Lista para ver: *Dune* — subtítulos es-LA: sí")
        self.assertEqual(len(self.texts()), 2)
        self.assertEqual(self.hits("GET", "/api/movies")[-1]["path"],
                         "/api/movies?radarrid[]=3")

    def test_ready_grace_after_15_minutes_says_still_optimizing(self):
        rid = self.make(state="preparing", radarr_id=3, announced_preparing=1,
                        import_at=iso_ago(16 * 60), media_path=MOVIE_PATH)
        self.radarr_file(has_file=True)
        self.bazarr_route([])
        self.sweep(rid, [])
        self.assertEqual(ma.db_get(rid)["state"], "ready")
        self.assertEqual(self.texts(), [
            "Lista para ver: *Dune* — subtítulos es-LA: pendiente (aún optimizando)"])

    def test_before_15_minutes_stays_preparing_silently(self):
        rid = self.make(state="preparing", radarr_id=3, announced_preparing=1,
                        import_at=iso_ago(5 * 60), media_path=MOVIE_PATH)
        self.radarr_file(has_file=True)
        self.sweep(rid, [])
        self.assertEqual(ma.db_get(rid)["state"], "preparing")
        self.assertEqual(self.tg, [])

    def test_tv_ready_on_import_without_normalizer(self):
        rid = self.make(state="downloading", media_type="tv", title="Severance",
                        sonarr_id=5, announced_found=1, announced_downloading=1)
        self.server.routes[("GET", "/api/v3/episode")] = reply(
            200, [{"episodeFile": {"id": 9}}])
        self.bazarr_route([], path="/api/series")
        self.sweep(rid, [])
        self.assertEqual(ma.db_get(rid)["state"], "ready")
        self.assertEqual(self.texts(), [
            "Lista para ver: *Severance* — subtítulos es-LA: pendiente"])

    def test_music_ready_on_import(self):
        rid = self.make(state="downloading", media_type="music", title="Dune",
                        lidarr_id=8, announced_found=1, announced_downloading=1)
        self.server.routes[("GET", "/api/v1/track")] = reply(200, [{"trackFile": {"id": 1}}])
        self.sweep(rid, [])
        self.assertEqual(ma.db_get(rid)["state"], "ready")
        self.assertEqual(self.texts(), ["Lista para escuchar: *Dune*"])

    def test_six_hour_nudge_sent_once(self):
        rid = self.make(created_at=iso_ago(7 * 3600))
        self.sweep(rid, [])
        self.assertEqual(self.texts(), ["Sin resultados aún para *Dune*"])
        self.assertEqual(ma.db_get(rid)["timeout_6h_sent"], 1)
        self.sweep(rid, [])
        self.assertEqual(len(self.texts()), 1)

    def test_no_nudge_before_six_hours(self):
        rid = self.make(created_at=iso_ago(5 * 3600))
        self.sweep(rid, [])
        self.assertEqual(self.tg, [])

    def test_forty_eight_hour_summary_once_then_expired_and_inactive(self):
        rid = self.make(created_at=iso_ago(49 * 3600))
        self.sweep(rid, [])
        self.assertEqual(self.texts(), [
            "Resumen: *Dune* no estuvo lista en 48 h. Se detiene el seguimiento."])
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "expired")
        self.assertEqual(r["timeout_48h_sent"], 1)
        self.assertEqual(r["last_notified_state"], "expired")
        self.assertNotIn(rid, [x["id"] for x in ma.db_active()])

    def test_forty_eight_hour_summary_applies_to_found_request(self):
        rid = self.make(state="found", created_at=iso_ago(49 * 3600), announced_found=1)
        self.sweep(rid, [])
        self.assertEqual(ma.db_get(rid)["state"], "expired")
        self.assertEqual(len(self.texts()), 1)

    def test_ready_request_never_gets_timeout_summary(self):
        rid = self.make(state="ready", created_at=iso_ago(49 * 3600), announced_ready=1)
        self.sweep(rid, [])
        self.assertEqual(self.tg, [])
        self.assertEqual(ma.db_get(rid)["state"], "ready")

    def test_full_lifecycle_message_sequence(self):
        rid = ma.create_request(111, 111, "movie", "Dune (2021)")
        self.clock.t = 1000
        self.sweep(rid, [torrent(0.0, 0)])
        self.clock.t = 1045
        self.sweep(rid, [torrent(0.10, 500)])
        ma.db_update(rid, last_progress_at=iso_ago(660))
        self.clock.t = 1090
        self.sweep(rid, [torrent(0.10, 0)])
        self.clock.t = 1135
        self.sweep(rid, [torrent(0.20, 300)])
        self.radarr_file(has_file=True)
        ma.db_update(rid, radarr_id=3)
        self.sweep(rid, [])
        self.bazarr_route([{"code3": "es-mx"}])
        self.sweep(rid, [], ["done: " + MOVIE_PATH])
        self.assertEqual(ma.db_get(rid)["state"], "ready")
        self.assertEqual(self.texts(), [
            "Buscando *Dune (2021)*\u2026",
            "Encontrada en qBittorrent: *Dune.2021.1080p.BluRay*",
            "Descarga iniciada — 10% (1.0 GiB)",
            "Descarga detenida/sin seeds — reintentando",
            "Descargada — optimizando para la TV",
            "Lista para ver: *Dune* — subtítulos es-LA: sí",
        ])


# --------------------------------------------------------------------------- #
class RestartTests(Base):
    def test_state_reloads_from_disk_after_restart(self):
        rid = self.make(state="downloading", announced_found=1, announced_downloading=1,
                        dl_samples=json.dumps([[1000, 1.0, 500]]))
        self.restart()
        self.assertTrue(os.path.isfile(ma.DB_PATH))
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "downloading")
        self.assertEqual(r["announced_downloading"], 1)
        self.assertEqual(r["dl_samples"], json.dumps([[1000, 1.0, 500]]))
        self.assertEqual([x["id"] for x in ma.db_active()], [rid])

    def test_restart_does_not_replay_downloading_message(self):
        rid = self.make(state="downloading", announced_found=1, announced_downloading=1,
                        found_at=iso_ago(60), dl_samples=json.dumps([[1000, 0.1 * GIB, 500]]))
        self.restart()
        self.clock.t = 1045
        for r in ma.db_active():
            ma.process_request(r, [torrent(0.2, 500)], [])
        self.assertEqual(self.tg, [])
        self.assertEqual(ma.db_get(rid)["state"], "downloading")

    def test_stall_not_announced_on_sweep_that_proves_progress(self):
        # Known bug: the stall check reads the stale req dict and ignores the
        # progress verdict of the same sweep, so a resumed download with an old
        # last_progress_at announces "detenida" while bytes are advancing.
        # Remove the decorator once process_request gates stall on `not progress`.
        rid = self.make(state="downloading", announced_found=1, announced_downloading=1,
                        last_progress_at=iso_ago(3600), dl_samples=json.dumps([[1000, 0.1 * GIB, 500]]))
        self.clock.t = 1045
        self.sweep(rid, [torrent(0.2, 500)])
        self.assertEqual(self.tg, [])

    def test_restart_keeps_stall_flag_silent(self):
        rid = self.make(state="downloading", announced_found=1, announced_downloading=1,
                        announced_stalled=1, last_progress_at=iso_ago(3600),
                        dl_samples=json.dumps([[1000, GIB, 0]]))
        self.restart()
        self.clock.t = 1045
        for r in ma.db_active():
            ma.process_request(r, [torrent(1.0, 0)], [])
        self.assertEqual(self.tg, [])

    def test_terminal_rows_are_not_replayed_after_restart(self):
        active = self.make(state="found", announced_found=1)
        self.make(state="ready", announced_ready=1)
        self.make(state="expired", timeout_48h_sent=1)
        self.restart()
        self.assertEqual([r["id"] for r in ma.db_active()], [active])
        for r in ma.db_active():
            ma.process_request(r, [], [])
        self.assertEqual(self.tg, [])


# --------------------------------------------------------------------------- #
class HttpErrorTests(Base):
    def test_connection_refused_returns_err_tuple(self):
        status, body = ma.http_json(closed_port_url() + "/x")
        self.assertIsNone(status)
        self.assertTrue(str(body).startswith("ERR:"))

    def test_http_error_is_returned_not_raised(self):
        self.server.routes[("GET", "/boom")] = reply(500, "boom")
        status, body = ma.http_json(self.server.url + "/boom")
        self.assertEqual(status, 500)
        self.assertIsInstance(body, str)

    def test_http_error_text_body_is_preserved(self):
        # Known bug: http_json reads e.read() twice on HTTPError, so a non-JSON
        # error body comes back as ''. Remove the decorator once fixed.
        self.server.routes[("GET", "/boom")] = reply(500, "boom")
        self.assertEqual(ma.http_json(self.server.url + "/boom"), (500, "boom"))

    def test_non_json_success_body_returned_as_text(self):
        self.server.routes[("GET", "/txt")] = reply(200, "hello")
        self.assertEqual(ma.http_json(self.server.url + "/txt"), (200, "hello"))

    def test_arr_failures_return_safe_defaults(self):
        self.server.routes[("GET", "/api/v3/movie/3")] = reply(500, "boom")
        self.server.routes[("GET", "/api/v3/episode")] = reply(500, "boom")
        self.server.routes[("GET", "/api/v1/track")] = reply(500, "boom")
        self.assertIsNone(ma.radarr_movie(3))
        self.assertFalse(ma.sonarr_imported(5))
        self.assertFalse(ma.lidarr_imported(8))

    def test_state_machine_survives_arr_outage(self):
        rid = self.make(state="downloading", radarr_id=3, announced_found=1,
                        announced_downloading=1, found_at=iso_ago(60))
        self.sweep(rid, [torrent(0.10, 500)])
        self.assertEqual(ma.db_get(rid)["state"], "downloading")
        self.assertEqual(self.tg, [])

    def test_add_to_arr_lookup_failure_returns_empty(self):
        self._patch(ma, "add_to_arr", REAL_ADD_TO_ARR)
        self.assertEqual(ma.add_to_arr({"media_type": "tv", "title": "Severance",
                                        "query": "Severance", "year": None, "season": None}), {})
        self.assertEqual(ma.add_to_arr({"media_type": "music", "title": "Dune",
                                        "query": "Dune", "year": None, "season": None}), {})


# --------------------------------------------------------------------------- #
class ExpiredReconcileTests(Base):
    """fix 92 part B: expired movie rows are reconciled from Radarr's truth.

    An expired row is invisible to db_active(), so a film recovered out of band
    (manual search / re-grab) never gets its "Lista para ver" notice. This pass
    re-checks expired movies against Radarr and announces them exactly once.
    """

    def radarr_movie_file(self, radarr_id, has_file, folder=None, relative_path=None,
                          date_created=None, date_added=None, title=None, year=None):
        folder = folder or "/data/media/movies/A Poet (2021)"
        rel = relative_path or "A Poet (2021).mkv"
        movie = {"id": radarr_id, "hasFile": has_file,
                 "title": title or "A Poet", "year": year if year is not None else 2021,
                 "path": folder}
        if has_file:
            mf = {"relativePath": rel}
            # Radarr's absolute path when present; otherwise joined below.
            mf["path"] = folder.rstrip("/") + "/" + rel
            if date_created:
                mf["dateCreated"] = date_created
            if date_added:
                mf["dateAdded"] = date_added
            movie["movieFile"] = mf
        self.server.routes[("GET", "/api/v3/movie/%d" % radarr_id)] = reply(200, movie)
        self.server.routes[("GET", "/api/v3/queue")] = reply(200, {"records": []})

    def test_expired_movie_with_file_is_reconciled_and_announced_once(self):
        rid = self.make(state="expired", media_type="movie", title="A Poet",
                        radarr_id=5, announced_ready=0)
        self.radarr_movie_file(5, True, date_created=iso_ago(120))
        self.bazarr_route([{"code3": "es-mx"}])
        ma.reconcile_expired_movies()
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "ready")
        self.assertEqual(r["announced_ready"], 1)
        self.assertIsNotNone(r["media_path"])
        self.assertIn("A Poet (2021)/A Poet (2021).mkv", r["media_path"])
        self.assertEqual(len(self.texts()), 1)
        self.assertIn("Lista para ver", self.texts()[0])
        self.assertEqual(self.hits("GET", "/api/movies")[-1]["path"],
                         "/api/movies?radarrid[]=5")

    def test_second_reconcile_pass_sends_nothing(self):
        rid = self.make(state="expired", media_type="movie", title="A Poet",
                        radarr_id=5, announced_ready=0)
        self.radarr_movie_file(5, True, date_created=iso_ago(120))
        self.bazarr_route([{"code3": "es-mx"}])
        ma.reconcile_expired_movies()
        self.assertEqual(len(self.texts()), 1)
        ma.reconcile_expired_movies()
        self.assertEqual(len(self.texts()), 1, "must not re-announce")
        self.assertEqual(ma.db_get(rid)["state"], "ready")

    def test_expired_movie_without_file_stays_expired(self):
        rid = self.make(state="expired", media_type="movie", title="La bola negra",
                        radarr_id=6, announced_ready=0)
        self.radarr_movie_file(6, False)
        ma.reconcile_expired_movies()
        self.assertEqual(ma.db_get(rid)["state"], "expired")
        self.assertEqual(ma.db_get(rid)["announced_ready"], 0)
        self.assertEqual(self.tg, [])

    def test_expired_row_without_radarr_id_is_never_queried(self):
        rid = self.make(state="expired", media_type="movie", title="A Poet",
                        radarr_id=None, announced_ready=0)
        # Even if Radarr would report a file, the row must be skipped silently.
        self.radarr_movie_file(99, True)
        ma.reconcile_expired_movies()
        self.assertEqual(ma.db_get(rid)["state"], "expired")
        self.assertEqual(self.tg, [])
        self.assertEqual(self.hits("GET", "/api/v3/movie/99"), [])

    # -- import_at fallback chain (fix 92B follow-up) ----------------------- #
    # Radarr does not always populate movieFile.dateCreated; when it does not,
    # the real import instant lives in movieFile.dateAdded. Using "now" instead
    # would fake the ready gate's 15-minute grace window away.

    def test_reconcile_uses_date_added_when_date_created_is_absent(self):
        added = "2026-12-02T21:42:00Z"
        rid = self.make(state="expired", media_type="movie", title="A Poet",
                        radarr_id=7, announced_ready=0)
        self.radarr_movie_file(7, True, date_added=added)
        self.bazarr_route([{"code3": "es-mx"}])
        ma.reconcile_expired_movies()
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "ready")
        self.assertEqual(r["import_at"], added,
                         "dateAdded must be used verbatim, not the reconcile time")

    def test_reconcile_prefers_date_created_over_date_added(self):
        created = "2026-12-02T21:42:00Z"
        rid = self.make(state="expired", media_type="movie", title="A Poet",
                        radarr_id=8, announced_ready=0)
        self.radarr_movie_file(8, True, date_created=created,
                               date_added="2026-12-03T18:55:00Z")
        self.bazarr_route([{"code3": "es-mx"}])
        ma.reconcile_expired_movies()
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "ready")
        self.assertEqual(r["import_at"], created)

    def test_reconcile_without_any_movie_file_date_still_reconciles(self):
        rid = self.make(state="expired", media_type="movie", title="A Poet",
                        radarr_id=9, announced_ready=0)
        self.radarr_movie_file(9, True)
        self.bazarr_route([{"code3": "es-mx"}])
        ma.reconcile_expired_movies()
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "ready")
        self.assertIsNotNone(r["import_at"])
        age = ma.age_seconds(r["import_at"])
        self.assertGreaterEqual(age, 0)
        self.assertLess(age, 300, "fallback must be the current time")

    def test_reconcile_keeps_an_existing_import_at(self):
        kept = "2026-11-01T10:00:00Z"
        rid = self.make(state="expired", media_type="movie", title="A Poet",
                        radarr_id=10, announced_ready=0, import_at=kept)
        self.radarr_movie_file(10, True, date_created="2026-12-02T21:42:00Z",
                               date_added="2026-12-03T18:55:00Z")
        self.bazarr_route([{"code3": "es-mx"}])
        ma.reconcile_expired_movies()
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "ready")
        self.assertEqual(r["import_at"], kept,
                         "a previously recorded import time must win")


# --------------------------------------------------------------------------- #
class RemoveLifecycleTests(Base):
    """B3 part 1: 'removed' is a permanent, operator-driven terminal state.

    It must be excluded from db_active(), must no-op in mark_ready(), and must
    never produce a Telegram message on any later sweep.
    """

    def _legacy_db(self):
        """A DB created by a pre-B3 daemon (full schema minus removed_at)."""
        path = os.path.join(self.tmp, "legacy.db")
        legacy = "\n".join(ln for ln in ma.SCHEMA.splitlines()
                           if "removed_at" not in ln)
        con = sqlite3.connect(path)
        con.executescript(legacy)
        con.execute(
            "INSERT INTO media_requests (chat_id, user_id, media_type, state, "
            "title, created_at, updated_at) VALUES "
            "(111,111,'movie','removed','Dune',"
            "'2026-01-01T00:00:00','2026-01-01T00:00:00')")
        con.commit()
        con.close()
        return path

    def _removed_row(self, announced_ready=1, with_removed_at=True):
        rid = self.make(title="Dune", radarr_id=3)
        fields = {"state": "removed", "announced_ready": announced_ready,
                  "last_notified_state": "removed"}
        if with_removed_at:
            fields["removed_at"] = iso_ago(60)
        ma.db_update(rid, **fields)
        return rid

    def test_removed_rows_excluded_from_db_active(self):
        removed = self._removed_row()
        active = self.make(title="Arrival")
        ids = [r["id"] for r in ma.db_active()]
        self.assertNotIn(removed, ids)
        self.assertIn(active, ids)
        self.assertEqual(ma.db_get(removed)["state"], "removed")

    def test_schema_migration_adds_removed_at_idempotently(self):
        old_db = self._legacy_db()
        con = sqlite3.connect(old_db)
        before = {r[1] for r in con.execute("PRAGMA table_info(media_requests)")}
        con.close()
        self.assertNotIn("removed_at", before)

        self._patch(ma, "DB_PATH", old_db)
        c1 = ma.open_db()             # migration must add the column
        cols1 = {r["name"] for r in c1.execute("PRAGMA table_info(media_requests)")}
        c1.close()
        self.assertIn("removed_at", cols1)

        c2 = ma.open_db()             # re-open is idempotent, data preserved
        cols2 = {r["name"] for r in c2.execute("PRAGMA table_info(media_requests)")}
        row = c2.execute("SELECT state, removed_at FROM media_requests").fetchone()
        c2.close()
        self.assertEqual(cols1, cols2)
        self.assertEqual(row["state"], "removed")
        self.assertIsNone(row["removed_at"])

    def test_mark_ready_noop_on_removed_row(self):
        # B1's apply sets announced_ready=1; the short-circuit must NOT flip a
        # removed row back to 'ready', and no Telegram message may be sent.
        rid = self._removed_row(announced_ready=1)
        self.radarr_file(radarr_id=3, has_file=True)
        self.bazarr_route([{"code3": "es-mx"}])
        ma.mark_ready(ma.db_get(rid), "movie", ma.now_iso())
        self.assertEqual(self.tg, [])
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "removed")
        self.assertEqual(r["announced_ready"], 1)
        self.assertIsNone(r["subtitle_status"])   # no status write happened

    def test_mark_ready_noop_even_with_announced_ready_cleared(self):
        # The explicit state guard (not just announced_ready) protects a removed
        # row whose announced_ready was somehow cleared.
        rid = self._removed_row(announced_ready=0)
        self.radarr_file(radarr_id=3, has_file=True)
        self.bazarr_route([{"code3": "es-mx"}])
        ma.mark_ready(ma.db_get(rid), "movie", ma.now_iso())
        self.assertEqual(self.tg, [])
        r = ma.db_get(rid)
        self.assertEqual(r["state"], "removed")
        self.assertEqual(r["announced_ready"], 0)
        self.assertIsNone(r["subtitle_status"])

    def test_removed_row_never_announces_on_sweeps(self):
        rid = self._removed_row()
        # A Radarr file + a matching torrent + a "done:" normalizer line would
        # normally drive a row to "Lista para ver". A removed row must stay dark.
        self.radarr_file(radarr_id=3, has_file=True)
        self.bazarr_route([{"code3": "es-mx"}])
        norm = ["done: " + MOVIE_PATH]
        torrents = [torrent(0.5, 500)]

        # 1) the state-machine sweep only iterates db_active(); removed is absent
        for req in ma.db_active():
            ma.process_request(req, torrents, norm)
        self.assertEqual(self.tg, [])
        # 2) a stray/direct call is guarded too
        ma.process_request(ma.db_get(rid), torrents, norm)
        self.assertEqual(self.tg, [])
        # 3) the expired reconciler only sees state='expired', never 'removed'
        ma.reconcile_expired_movies()
        self.assertEqual(self.tg, [])
        self.assertEqual(ma.db_get(rid)["state"], "removed")


# --------------------------------------------------------------------------- #
class RemoveCommandTests(Base):
    """B3 part 2: /remove only relays operator-shell commands (D3)."""

    def setUp(self):
        super().setUp()
        with ma._REMOVE_PENDING_LOCK:
            ma._REMOVE_PENDING.clear()

    def send(self, text):
        ma.handle_update({"message": {"from": {"id": 111},
                                      "chat": {"id": 111}, "text": text}})

    def test_remove_reply_contains_exact_commands_and_never_claims_deletion(self):
        self.send("/remove Dune")
        self.assertEqual(len(self.tg), 1)
        method, payload = self.tg[0]
        self.assertEqual(method, "sendMessage")
        # Plain text: no Markdown to mangle the exact copy-paste commands.
        self.assertNotIn("parse_mode", payload)
        text = payload["text"]
        self.assertIn('sudo bash media_remove.sh "Dune"', text)
        self.assertIn('sudo bash media_remove.sh "Dune" --apply --plan <fingerprint>', text)
        self.assertIn("<fingerprint>", text)
        self.assertIn("No se ha eliminado nada", text)
        for claim in ("eliminado correctamente", "eliminación completada",
                      "borrado con éxito", "borrado completo", "se eliminó",
                      "se borró", "ya está eliminada", "removed complete",
                      "eliminación realizada"):
            self.assertNotIn(claim, text)
        # No fabricated 64-char fingerprint anywhere in the reply.
        self.assertIsNone(re.search(r"[0-9a-f]{64}", text))
        # /remove is read-only: it created no media_requests row.
        self.assertEqual(ma.db_all_for_chat(111), [])

    def test_remove_with_known_row_mentions_state_read_only(self):
        rid = self.make(title="Dune", state="downloading", radarr_id=3)
        self.send("/remove Dune")
        text = self.tg[0][1]["text"]
        self.assertIn("downloading", text)
        self.assertIn("#%d" % rid, text)
        self.assertEqual(ma.db_get(rid)["state"], "downloading")

    def test_si_after_remove_does_not_delete(self):
        rid = self.make(title="Dune", state="downloading", radarr_id=3)
        self.send("/remove Dune")
        tg_before = len(self.tg)
        state_before = ma.db_get(rid)["state"]

        self.send("sí")
        self.assertEqual(len(self.tg), tg_before + 1)
        reply = self.tg[-1][1]["text"]
        self.assertIn("propietario", reply)          # owner must run the command
        self.assertIn("no aplica", reply.lower())
        self.assertIn("No se ha eliminado nada", reply)
        for claim in ("eliminado correctamente", "borrado con éxito",
                      "removed complete", "se eliminó"):
            self.assertNotIn(claim, reply)
        # No mutation of the row, no new row, and no HTTP at all (no deletion,
        # no subprocess, no *arr, no Hermes call for the affirmative).
        self.assertEqual(ma.db_get(rid)["state"], state_before)
        self.assertNotEqual(ma.db_get(rid)["state"], "removed")
        self.assertEqual(len(ma.db_all_for_chat(111)), 1)
        self.assertEqual(self.server.calls, [])

        # A second "sí" can still only produce that reminder (never a deletion).
        self.send("sí")
        self.assertEqual(len(self.tg), tg_before + 2)
        self.assertEqual(self.tg[-1][1]["text"], reply)
        self.assertEqual(self.server.calls, [])

    def test_pending_remove_expires_after_ten_minutes(self):
        self.send("/remove Dune")
        self.assertEqual(ma.pending_remove(111), "Dune")
        self.clock.t += ma.REMOVE_PENDING_TTL + 1
        self.assertIsNone(ma.pending_remove(111))
        self.route_hermes({"beam-free": chat(json.dumps(
            {"action": "chat", "media_type": "unknown", "reply": "Entendido"}))})
        self.send("sí")
        # After expiry the reminder is no longer produced (falls through to
        # chat), but still nothing is deleted.
        self.assertNotEqual(self.tg[-1][1]["text"], ma.REMOVE_REMINDER)

    def test_help_lists_remove(self):
        self.send("/help")
        self.assertIn("/remove", self.tg[0][1]["text"])

    def test_daemon_has_no_shell_or_subprocess_capability(self):
        # The printed "sudo bash media_remove.sh ..." strings are display-only;
        # what matters is that the daemon has NO way to execute them. Checking
        # the import (the only stdlib route to subprocess) plus the os-level
        # exec/system/popen primitives is sufficient; "subprocess." alone also
        # matches harmless prose in comments, so use precise call patterns.
        with open(os.path.join(ROOT, "media_assistant.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("import subprocess", src)
        self.assertNotIn("subprocess.run", src)
        self.assertNotIn("subprocess.Popen", src)
        self.assertNotIn("subprocess.call", src)
        self.assertNotIn("os.system", src)
        self.assertNotIn("os.popen", src)
        self.assertNotIn("Popen(", src)
        self.assertNotIn("os.exec", src)


# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    fails = len(result.failures) + len(result.errors)
    print("VERIFY_FAILS=%d" % fails)
    sys.exit(1 if fails else 0)
