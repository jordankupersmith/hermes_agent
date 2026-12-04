#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# media_assistant.py — SystemBuild Phase 6 media request assistant.
#
# A single-file, stdlib-only Python 3.14 daemon that:
#   1. Talks to Telegram (long-polling) on an allowlist of user ids.
#   2. Forwards every chat message to a local Hermes LLM (per-user session key)
#      and uses it to extract structured media requests (movie / tv / music).
#   3. Adds approved requests to Radarr / Sonarr / Lidarr and tracks them.
#   4. Auto-discovers requests made through Jellyseerr and tracks them too.
#   5. Runs a SQLite state machine that reports exactly three milestones per
#      request — found, downloading, ready — plus stalled / timeout notices,
#      each delivered exactly once per (request, state) and restart-safe.
#
# Design rules (from the Phase 6 spec of record, TODO.md):
#   * "downloading" is PROVEN, never assumed: two advancing qBittorrent samples
#     (t0, +45s, +90s) with downloaded bytes increasing AND dlspeed > 0.
#   * Exactly one message per (request, state); persisted so a restart never
#     replays notifications. No percentage spam.
#   * "ready" means playable on the TV — i.e. after normalization, not merely
#     after import. Otherwise the first play hits a 10-minute remux.
#   * Subtitle status (Bazarr es-LA) is part of "ready".
#
# Stdlib only. No pip dependencies. No secret is ever printed (redacted in logs).

import datetime
import http.cookiejar
import json
import os
import re
import shlex
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# --------------------------------------------------------------------------- #
# Configuration (defaults; overridden by /opt/media-assistant/.env)
# --------------------------------------------------------------------------- #

DB_PATH = os.environ.get("MEDIA_ASSISTANT_DB",
                         "/var/lib/media-assistant/requests.db")
ENV_FILE = os.environ.get("MEDIA_ASSISTANT_ENV", "/opt/media-assistant/.env")
NORMALIZER_LOG = os.environ.get("NORMALIZER_LOG",
                                "/run/media-assistant/media-normalize.log")

POLL_INTERVAL = 45            # seconds between state-machine sweeps
JELLYSEERR_POLL_INTERVAL = 60 # seconds between Jellyseerr discovery sweeps
TELEGRAM_TIMEOUT = 30         # long-poll timeout
STALL_SECONDS = 600           # 10 min without progress -> stalled
READY_GRACE_SECONDS = 900     # 15 min after import, ready even if not normalized
TIMEOUT_6H_SECONDS = 6 * 3600
TIMEOUT_48H_SECONDS = 48 * 3600

# Secrets we must never echo. Values are collected from the environment and
# every log line is scanned against them.
SECRET_KEY_HINTS = ("TOKEN", "API_KEY", "KEY", "PASS", "PASSWORD", "SECRET")

DB_LOCK = threading.Lock()
_STOP = threading.Event()

# D3 (2026-12-04): /remove is operator-shell only. mediabot has no privilege
# to run media_remove.sh and must never apply a deletion from chat. A follow-up
# "sí" after a printed plan can only produce a reminder to run the printed
# command; this small map holds that context for REMOVE_PENDING_TTL seconds and
# can never trigger any write or subprocess.
REMOVE_PENDING_TTL = 600
_REMOVE_PENDING = {}                    # chat_id -> (expires_at, title)
_REMOVE_PENDING_LOCK = threading.Lock()

# Populated by load_config(); values are also used for redaction.
CFG = {
    "TELEGRAM_BOT_TOKEN": "",
    "TELEGRAM_ALLOWED_IDS": "",
    "HERMES_URL": "http://127.0.0.1:8642/v1/chat/completions",
    "HERMES_API_KEY": "",
    "HERMES_MODEL": "beam-free",
    "HERMES_FALLBACK_MODEL": "glm-5.3-flash",
    "RADARR_URL": "http://127.0.0.1:7878",
    "RADARR_API_KEY": "",
    "SONARR_URL": "http://127.0.0.1:8989",
    "SONARR_API_KEY": "",
    "LIDARR_URL": "http://127.0.0.1:8686",
    "LIDARR_API_KEY": "",
    "BAZARR_URL": "http://127.0.0.1:6767",
    "BAZARR_API_KEY": "",
    "QBITTORRENT_URL": "http://127.0.0.1:8080",
    "QBITTORRENT_USER": "admin",
    "QBITTORRENT_PASS": "",
    "JELLYSEERR_URL": "http://127.0.0.1:5055",
    "JELLYSEERR_API_KEY": "",
}

# Set of literal secret values for redaction (filled in load_config).
REDACT = set()


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #

def redact(text):
    """Replace any known secret substring with '***' so logs never leak keys."""
    s = str(text)
    for secret in REDACT:
        if secret and len(secret) > 3 and secret in s:
            s = s.replace(secret, "***")
    return s


def log(level, msg, *args):
    ts = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    try:
        rendered = msg % args
    except Exception:
        rendered = " ".join([str(msg)] + [str(a) for a in args])
    print("[%s] %s %s" % (ts, level.upper(), redact(rendered)), flush=True)


def now_iso():
    return datetime.datetime.now().replace(microsecond=0).isoformat()


def parse_iso(s):
    try:
        return datetime.datetime.fromisoformat(s)
    except Exception:
        return None


def age_seconds(iso):
    dt = parse_iso(iso)
    if dt is None:
        return 0
    return (datetime.datetime.now() - dt).total_seconds()


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return "%.1f %s" % (n, unit)
        n /= 1024


# --------------------------------------------------------------------------- #
# Environment loading
# --------------------------------------------------------------------------- #

def load_config():
    """Read /opt/media-assistant/.env (KEY=VALUE, # comments) into CFG and os.environ."""
    path = Path(ENV_FILE)
    if path.is_file():
        try:
            with path.open("r", encoding="utf-8") as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip().strip('"').strip("'")
                    # File values only fill what is not already in the environment.
                    if k in CFG and not os.environ.get(k):
                        CFG[k] = v
                        os.environ[k] = v
            log("info", "loaded config from %s", ENV_FILE)
        except Exception as e:
            log("warn", "could not read %s: %r", ENV_FILE, e)
    else:
        log("warn", "env file %s not found; relying on process environment", ENV_FILE)

    # Process environment overrides the file.
    for k in CFG:
        if os.environ.get(k):
            CFG[k] = os.environ[k]

    # Build the redaction set from anything that looks like a secret.
    for k, v in CFG.items():
        if any(h in k.upper() for h in SECRET_KEY_HINTS) and v:
            REDACT.add(v)

    # Allowlist of Telegram user ids.
    ids = []
    for part in re.split(r"[,\s]+", CFG["TELEGRAM_ALLOWED_IDS"] or ""):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    CFG["_ALLOWED_IDS"] = ids
    CFG["_OWNER_ID"] = ids[0] if ids else None

    # Sanity log (no secrets printed).
    present = [k for k in CFG if CFG[k] and k not in ("TELEGRAM_ALLOWED_IDS",)]
    log("info", "config: %d keys with values; allowed Telegram ids=%s",
        len(present), CFG["_ALLOWED_IDS"])


# --------------------------------------------------------------------------- #
# SQLite state machine
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS media_requests (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id             INTEGER NOT NULL,
    user_id             INTEGER NOT NULL,
    media_type          TEXT NOT NULL,            -- movie|tv|music
    query               TEXT,                     -- original user query
    title               TEXT,                     -- resolved title
    year                INTEGER,                  -- nullable
    season              INTEGER,                  -- nullable (tv)
    external_id         TEXT,                     -- jellyseerr request id / null
    source              TEXT NOT NULL DEFAULT 'telegram',
    radarr_id           INTEGER,
    sonarr_id           INTEGER,
    lidarr_id           INTEGER,
    state               TEXT NOT NULL DEFAULT 'requested',  -- terminal: ready|expired|removed
    release_name        TEXT,
    media_path          TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    found_at            TEXT,
    downloading_at      TEXT,
    import_at           TEXT,
    last_progress_at    TEXT,
    dl_samples          TEXT,                     -- JSON [[ts, downloaded, dlspeed], ...]
    last_notified_state TEXT,
    announced_found     INTEGER DEFAULT 0,
    announced_downloading INTEGER DEFAULT 0,
    announced_stalled   INTEGER DEFAULT 0,
    announced_preparing INTEGER DEFAULT 0,
    announced_ready     INTEGER DEFAULT 0,
    timeout_6h_sent     INTEGER DEFAULT 0,
    timeout_48h_sent    INTEGER DEFAULT 0,
    subtitle_status     TEXT,
    removed_at          TEXT,                     -- set when state='removed' (B1 apply writes it)
    error               TEXT
);
CREATE INDEX IF NOT EXISTS idx_mr_state ON media_requests(state);
CREATE INDEX IF NOT EXISTS idx_mr_ext   ON media_requests(media_type, external_id);
"""


def _migrate_schema(conn):
    """Forward-only, idempotent column migrations for older databases.

    CREATE TABLE IF NOT EXISTS does not add columns to a table created by an
    earlier version, so the nullable ``removed_at`` column (written by B1's
    media_remove.sh apply) is added here if absent. media_remove.sh performs
    the same additive ALTER locally; both paths are safe to run repeatedly.
    """
    # r[1] is the column name; integer indexing works with sqlite3.Row AND with
    # plain tuples (the WAL-fallback test wraps the connection, so row_factory
    # is not propagated to the underlying cursor).
    cols = {r[1] for r in conn.execute("PRAGMA table_info(media_requests)")}
    if "removed_at" not in cols:
        conn.execute("ALTER TABLE media_requests ADD COLUMN removed_at TEXT")


def open_db():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    # WAL is preferred; some filesystems (overlay, certain NFS) reject it, so
    # fall back to DELETE journal mode rather than failing to start.
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except Exception:
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
        except Exception:
            pass
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    _migrate_schema(conn)
    conn.commit()
    return conn


def db_with():
    """Context manager yielding a fresh connection inside DB_LOCK."""
    class _C:
        def __enter__(self_inner):
            DB_LOCK.acquire()
            self_inner.conn = open_db()
            return self_inner.conn

        def __exit__(self_inner, *exc):
            try:
                self_inner.conn.commit()
            except Exception:
                pass
            try:
                self_inner.conn.close()
            except Exception:
                pass
            DB_LOCK.release()
    return _C()


def db_insert(row):
    with db_with() as c:
        c.execute(
            """INSERT INTO media_requests
               (chat_id, user_id, media_type, query, title, year, season,
                external_id, source, created_at, updated_at, state)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,'requested')""",
            (row["chat_id"], row["user_id"], row["media_type"], row.get("query"),
             row.get("title"), row.get("year"), row.get("season"),
             row.get("external_id"), row.get("source", "telegram"),
             now_iso(), now_iso()))
        return c.execute("SELECT last_insert_rowid()").fetchone()[0]


def db_update(req_id, **fields):
    if not fields:
        return
    cols = ", ".join("%s=?" % k for k in fields)
    # Order matters: SET fields, then updated_at, then the WHERE id value.
    vals = list(fields.values())
    vals.append(now_iso())
    vals.append(req_id)
    with db_with() as c:
        c.execute("UPDATE media_requests SET %s, updated_at=? WHERE id=?" % cols,
                  vals)


def db_get(req_id):
    with db_with() as c:
        row = c.execute("SELECT * FROM media_requests WHERE id=?",
                        (req_id,)).fetchone()
        return dict(row) if row else None


def db_active():
    """Requests not in a terminal state (ready / expired / removed).

    ``removed`` is a permanent, operator-driven terminal state written by
    media_remove.sh. It must be excluded here: otherwise a later sweep would
    re-process the row, flip it back to ``ready`` and re-announce it (B3 / D3).
    """
    with db_with() as c:
        rows = c.execute(
            "SELECT * FROM media_requests WHERE state NOT IN "
            "('ready','expired','removed') ORDER BY id").fetchall()
        return [dict(r) for r in rows]


def db_expired_movies():
    """Expired movie requests that can still be reconciled from Radarr.

    Expiry is a *notification* terminal state, not a fact: a film can be
    recovered out of band (manual search, re-grab) and never be announced.
    Only rows with a radarr_id can be checked, and only movies.
    """
    with db_with() as c:
        rows = c.execute(
            "SELECT * FROM media_requests WHERE state='expired' "
            "AND media_type='movie' AND radarr_id IS NOT NULL ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]


def db_all_for_chat(chat_id):
    with db_with() as c:
        rows = c.execute(
            "SELECT * FROM media_requests WHERE chat_id=? ORDER BY id DESC LIMIT 50",
            (chat_id,)).fetchall()
        return [dict(r) for r in rows]


def db_find_by_title(title):
    """Read-only lookup of rows loosely matching ``title`` (for /remove's
    optional state note). Never writes and never executes anything."""
    key = norm_title(title)
    if not key:
        return []
    with db_with() as c:
        rows = c.execute("SELECT * FROM media_requests ORDER BY id").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        hay = norm_title("%s %s" % (d.get("title") or "", d.get("query") or ""))
        if hay and key in hay:
            out.append(d)
    return out


def db_find_jellyseerr(media_type, external_id):
    with db_with() as c:
        row = c.execute(
            "SELECT * FROM media_requests WHERE media_type=? AND external_id=?",
            (media_type, str(external_id))).fetchone()
        return dict(row) if row else None


# --------------------------------------------------------------------------- #
# Generic HTTP helpers
# --------------------------------------------------------------------------- #

def http_json(url, method="GET", body=None, headers=None, timeout=60,
              data=None):
    """Return (status, parsed_json_or_text). Never raises."""
    hdrs = dict(headers or {})
    req_data = None
    if body is not None:
        req_data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    if data is not None:
        req_data = data
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    req = urllib.request.Request(url, data=req_data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw) if raw else None
            except Exception:
                return r.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        err_body = e.read()
        try:
            return e.code, json.loads(err_body.decode("utf-8", "replace"))
        except Exception:
            return e.code, err_body.decode("utf-8", "replace")[:500]
    except Exception as e:  # noqa: BLE001
        return None, "ERR:%r" % e


def arr_get(base, key, path):
    return http_json(base.rstrip("/") + path,
                     headers={"X-Api-Key": key}, timeout=60)


def arr_post(base, key, path, body):
    return http_json(base.rstrip("/") + path, method="POST", body=body,
                     headers={"X-Api-Key": key}, timeout=60)


# --------------------------------------------------------------------------- #
# qBittorrent client (cookie jar + Host header, CSRF-safe)
# --------------------------------------------------------------------------- #

class QBtClient:
    """Thin qBittorrent WebUI client.

    qBittorrent validates the Host header (HostHeaderValidation) and requires
    Referer/Origin to match for POSTs, so a plain request to 127.0.0.1:8080 is
    rejected even with the right password. We pin Host: localhost:8080 exactly
    like the bash wrappers do.
    """

    def __init__(self, base, user, password):
        self.base = base.rstrip("/")
        self.user = user
        self.password = password
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cj))
        self.authed = False

    @staticmethod
    def _headers(form=False):
        h = {"Host": "localhost:8080",
             "Referer": "http://localhost:8080/",
             "Origin": "http://localhost:8080/"}
        if form:
            h["Content-Type"] = "application/x-www-form-urlencoded"
        return h

    def login(self):
        data = urllib.parse.urlencode(
            {"username": self.user, "password": self.password,
             "referer": "http://localhost:8080/"}).encode()
        req = urllib.request.Request(
            self.base + "/api/v2/auth/login", data=data,
            headers=self._headers(form=True))
        try:
            with self.opener.open(req, timeout=30) as r:
                body = r.read().decode("utf-8", "replace").strip()
            self.authed = (body == "Ok.")
        except Exception as e:  # noqa: BLE001
            log("warn", "qBt login failed: %r", e)
            self.authed = False
        return self.authed

    def get_torrents(self):
        if not self.authed and not self.login():
            return None
        req = urllib.request.Request(
            self.base + "/api/v2/torrents/info", headers=self._headers())
        try:
            with self.opener.open(req, timeout=30) as r:
                return json.loads(r.read())
        except Exception as e:  # noqa: BLE001
            log("warn", "qBt torrents/info failed: %r", e)
            # Cookie may have expired; one retry after re-login.
            if self.login():
                try:
                    with self.opener.open(req, timeout=30) as r2:
                        return json.loads(r2.read())
                except Exception as e2:  # noqa: BLE001
                    log("warn", "qBt torrents/info retry failed: %r", e2)
            return None


_qbt = None


def qbt_client():
    global _qbt
    if _qbt is None:
        _qbt = QBtClient(CFG["QBITTORRENT_URL"], CFG["QBITTORRENT_USER"],
                         CFG["QBITTORRENT_PASS"])
    return _qbt


def norm_title(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def find_torrent(torrents, req):
    """Match a request to a qBittorrent torrent by normalized name.

    Prefers the resolved title, then the query, then (<title> <year>).
    """
    if not torrents:
        return None
    candidates = []
    for f in (req.get("title"), req.get("query")):
        if f:
            candidates.append(norm_title(f))
    if req.get("title") and req.get("year"):
        candidates.append(norm_title("%s %s" % (req["title"], req["year"])))
    for t in torrents:
        name = norm_title(t.get("name", ""))
        if not name:
            continue
        for c in candidates:
            if c and c in name:
                return t
    return None


# --------------------------------------------------------------------------- #
# Radarr / Sonarr / Lidarr — add + import detection
# --------------------------------------------------------------------------- #

_RADARR_QP_CACHE = {"id": None, "ts": 0}


def radarr_quality_profile_id():
    """Use the SINGLE distinct qualityProfileId the library's movies use.

    Radarr ships several default profiles, so 'the only profile' is never true
    on a fresh install. If the movies disagree (0 or >1 distinct ids) we refuse
    to guess id=1 and return None — the request is still tracked, just not
    auto-added.
    """
    now = time.time()
    if _RADARR_QP_CACHE["id"] is not None and now - _RADARR_QP_CACHE["ts"] < 600:
        return _RADARR_QP_CACHE["id"]
    st, movies = arr_get(CFG["RADARR_URL"], CFG["RADARR_API_KEY"], "/api/v3/movie")
    if st != 200 or not isinstance(movies, list):
        log("warn", "Radarr /api/v3/movie -> %s; cannot pick quality profile", st)
        return None
    ids = {}
    for m in movies:
        qp = m.get("qualityProfileId")
        if qp is not None:
            ids[str(qp)] = ids.get(str(qp), 0) + 1
    if len(ids) == 1:
        pid = int(next(iter(ids)))
        _RADARR_QP_CACHE.update(id=pid, ts=now)
        return pid
    if not ids:
        log("warn", "Radarr: no movies yet and no profile constraint — refusing "
                    "to guess qualityProfileId=1 (add a movie first)")
        return None
    log("warn", "Radarr library uses %d distinct quality profiles %s — refusing "
                "to guess; set one explicitly or unify the library",
        len(ids), ids)
    return None


def radarr_add(query, year, quality_profile_id):
    st, results = arr_get(
        CFG["RADARR_URL"], CFG["RADARR_API_KEY"],
        "/api/v3/movie/lookup?" + urllib.parse.urlencode({"term": query}))
    if st != 200 or not isinstance(results, list) or not results:
        log("warn", "Radarr lookup for %r -> %s (no result)", query, st)
        return None
    rec = results[0]
    title = rec.get("title")
    rec_year = rec.get("year")
    if quality_profile_id is None:
        log("warn", "Radarr: not adding %r — quality profile ambiguous", title)
        return None
    payload = {
        "tmdbId": rec.get("tmdbId"),
        "title": title,
        "year": rec_year,
        "qualityProfileId": quality_profile_id,
        "rootFolderPath": "/data/media/movies",
        "monitored": True,
        "minimumAvailability": rec.get("minimumAvailability", "released"),
        "addOptions": {"searchForMovie": True},
    }
    st2, out = arr_post(CFG["RADARR_URL"], CFG["RADARR_API_KEY"],
                        "/api/v3/movie", payload)
    if st2 not in (200, 201):
        log("warn", "Radarr POST /api/v3/movie %r -> %s", title, st2)
        return None
    rid = (out or {}).get("id")
    log("info", "Radarr added movie %r (radarrId=%s)", title, rid)
    return rid


def radarr_movie(radarr_id):
    st, m = arr_get(CFG["RADARR_URL"], CFG["RADARR_API_KEY"],
                    "/api/v3/movie/%d" % radarr_id)
    if st != 200 or not isinstance(m, dict):
        return None
    has_file = bool(m.get("hasFile"))
    path = None
    mf = m.get("movieFile") or {}
    if mf:
        path = mf.get("path")
    if not path:
        path = m.get("path")
    return {"has_file": has_file, "path": path}


def sonarr_add(query, year, season):
    st, results = arr_get(
        CFG["SONARR_URL"], CFG["SONARR_API_KEY"],
        "/api/v3/series/lookup?" + urllib.parse.urlencode({"term": query}))
    if st != 200 or not isinstance(results, list) or not results:
        log("warn", "Sonarr lookup for %r -> %s (no result)", query, st)
        return None
    rec = results[0]
    title = rec.get("title")
    seasons = rec.get("seasons") or []
    if not seasons:
        # Fall back to a single latest season if the lookup lacks the list.
        latest = season or 1
        seasons = [{"seasonNumber": latest, "monitored": True}]
    else:
        latest = max((s.get("seasonNumber") for s in seasons if s.get("seasonNumber")),
                     default=season or 1)
        want = season if season else latest
        for s in seasons:
            s["monitored"] = (s.get("seasonNumber") == want)
    payload = {
        "tvdbId": rec.get("tvdbId"),
        "title": title,
        "year": rec.get("year"),
        "qualityProfileId": rec.get("qualityProfileId"),
        "rootFolderPath": "/data/media/tv",
        "monitored": True,
        "seasons": seasons,
        "addOptions": {"searchForMissingEpisodes": True},
    }
    st2, out = arr_post(CFG["SONARR_URL"], CFG["SONARR_API_KEY"],
                        "/api/v3/series", payload)
    if st2 not in (200, 201):
        log("warn", "Sonarr POST /api/v3/series %r -> %s", title, st2)
        return None
    sid = (out or {}).get("id")
    log("info", "Sonarr added series %r (sonarrId=%s, season=%s)",
        title, sid, season or latest)
    return sid


def sonarr_imported(sonarr_id):
    st, eps = arr_get(CFG["SONARR_URL"], CFG["SONARR_API_KEY"],
                      "/api/v3/episode?seriesId=%d" % sonarr_id)
    if st != 200 or not isinstance(eps, list):
        return False
    for e in eps:
        ef = e.get("episodeFile") or {}
        if ef.get("id") or e.get("episodeFileId"):
            return True
    return False


def lidarr_add(query, year):
    st, results = arr_get(
        CFG["LIDARR_URL"], CFG["LIDARR_API_KEY"],
        "/api/v1/artist/lookup?" + urllib.parse.urlencode({"term": query}))
    if st != 200 or not isinstance(results, list) or not results:
        log("warn", "Lidarr lookup for %r -> %s (no result)", query, st)
        return None
    rec = results[0]
    name = rec.get("artistName") or rec.get("name")
    payload = {
        "foreignArtistId": rec.get("foreignArtistId") or rec.get("id"),
        "artistName": name,
        "rootFolderPath": "/data/media/music",
        "monitored": True,
        "qualityProfileId": rec.get("qualityProfileId"),
        "metadataProfileId": rec.get("metadataProfileId"),
        "addOptions": {"searchForArtist": True},
    }
    st2, out = arr_post(CFG["LIDARR_URL"], CFG["LIDARR_API_KEY"],
                        "/api/v1/artist", payload)
    if st2 not in (200, 201):
        log("warn", "Lidarr POST /api/v1/artist %r -> %s", name, st2)
        return None
    aid = (out or {}).get("id")
    log("info", "Lidarr added artist %r (lidarrId=%s)", name, aid)
    return aid


def lidarr_imported(lidarr_id):
    st, tracks = arr_get(CFG["LIDARR_URL"], CFG["LIDARR_API_KEY"],
                         "/api/v1/track?artistId=%d" % lidarr_id)
    if st != 200 or not isinstance(tracks, list):
        return False
    for t in tracks:
        tf = t.get("trackFile") or {}
        if tf.get("id") or t.get("trackFileId"):
            return True
    return False


# --------------------------------------------------------------------------- #
# Bazarr — es-LA subtitle presence
# --------------------------------------------------------------------------- #

def bazarr_subtitle_status(req):
    """Return 'sí' / 'pendiente' / 'n/a' for es-LA presence."""
    if req["media_type"] == "movie" and req.get("radarr_id"):
        st, data = arr_get(CFG["BAZARR_URL"], CFG["BAZARR_API_KEY"],
                           "/api/movies?radarrid[]=%d" % req["radarr_id"])
        rows_key = "subtitles"
    elif req["media_type"] == "tv" and req.get("sonarr_id"):
        st, data = arr_get(CFG["BAZARR_URL"], CFG["BAZARR_API_KEY"],
                           "/api/series?seriesid[]=%d" % req["sonarr_id"])
        rows_key = "subtitles"
    else:
        return "n/a"
    if st != 200 or not isinstance(data, (dict, list)):
        return "pendiente"
    movies = data.get("data", data) if isinstance(data, dict) else data
    if not isinstance(movies, list) or not movies:
        return "pendiente"
    subz = movies[0].get(rows_key) or []
    for s in subz:
        code3 = (s.get("code3") or "").upper()
        if code3 in ("ES-MX", "ES-419", "ES-US", "ES-LA"):
            return "sí"
    return "pendiente"


# --------------------------------------------------------------------------- #
# Normalizer log — "done:" / "ok(already normalized):" detection
# --------------------------------------------------------------------------- #

def read_normalizer_lines():
    try:
        p = Path(NORMALIZER_LOG)
        if not p.exists():
            return []
        lines = []
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                lines.append(ln.rstrip("\n"))
                if len(lines) > 4000:
                    lines.pop(0)
        return lines
    except Exception as e:  # noqa: BLE001
        log("warn", "cannot read normalizer log: %r", e)
        return []


def _norm_path(p):
    return os.path.normpath(p).lower().rstrip("/")


def is_normalized(media_path, lines):
    if not media_path:
        return False
    mp = _norm_path(media_path)
    for ln in lines:
        s = ln.strip()
        if s.startswith("done:"):
            p = s[len("done:"):].strip()
        elif s.startswith("ok(already normalized):"):
            p = s[len("ok(already normalized):"):].strip()
        else:
            continue
        if not p:
            continue
        np_ = _norm_path(p)
        if np_ and (np_ == mp or np_ in mp or mp in np_):
            return True
    return False


# --------------------------------------------------------------------------- #
# Hermes (local LLM) — per-user chat + NL request extraction
# --------------------------------------------------------------------------- #

# D3 (2026-12-04): the NL model may only *relay* the operator-shell removal
# commands. It must never claim a deletion happened or invent ids/paths/fingerprint.
# This guidance is appended to every system prompt that can produce Spanish text
# (request extraction + plain chat), so even a cheap model stays within bounds.
REMOVE_GUIDANCE = (
    " Regla IMPORTANTE sobre /remove: el bot NUNCA ejecuta eliminaciones ni puede "
    "confirmar que un título se borró. Ante una petición de borrar/quitar/eliminar "
    "un título, NO afirmes que se eliminó, NO inventes ids, rutas ni huellas "
    "(fingerprint). Responde solo con los comandos que el propietario debe ejecutar "
    "en su terminal: 'sudo bash media_remove.sh \"<titulo>\"' (plan, imprime la "
    "huella) y, con esa huella, 'sudo bash media_remove.sh \"<titulo>\" --apply "
    "--plan <fingerprint>'. El comando /remove <titulo> muestra exactamente esos "
    "comandos; el bot no aplica cambios."
)


EXTRACT_SYSTEM = (
    "Eres el clasificador de peticiones de un servidor doméstico Jellyfin/*arr. "
    "Responde SOLO con un objeto JSON (sin markdown, sin texto extra) con esta forma: "
    '{"action":"request"|"chat","media_type":"movie"|"tv"|"music"|"unknown",'
    '"query":"titulo","year":entero_o_null,"season":entero_o_null,'
    '"reply":"respuesta corta y amable en espanol si action es chat"}. '
    "Si el usuario quiere buscar/ver/anadir una pelicula, serie o cancion, "
    'usa action="request" y media_type correcto. Si no, action="chat" con reply util.'
    + REMOVE_GUIDANCE
)


CHAT_SYSTEM = (
    "Eres un asistente util doméstico, responde en espanol de forma breve."
    + REMOVE_GUIDANCE
)


def hermes_chat(user_id, system_prompt, user_text, model):
    """Call Hermes and return the raw content string, or None on failure."""
    body = {
        "model": model,
        "stream": False,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
    }
    headers = {
        "Authorization": "Bearer %s" % CFG["HERMES_API_KEY"],
        "X-Hermes-Session-Key": "tg-%s" % user_id,
        "Content-Type": "application/json",
    }
    st, resp = http_json(CFG["HERMES_URL"], method="POST", body=body,
                         headers=headers, timeout=120)
    if st != 200 or not isinstance(resp, dict):
        log("warn", "Hermes model=%s -> status %s", model, st)
        return None
    try:
        return resp["choices"][0]["message"]["content"]
    except Exception:
        return None


def extract_request(user_id, text):
    """Return a dict {action, media_type, query, year, season, reply}.

    Tries the primary model, then the fallback model, then a naive regex
    heuristic if both LLM calls fail. Never raises.
    """
    content = hermes_chat(user_id, EXTRACT_SYSTEM, text, CFG["HERMES_MODEL"])
    parsed = parse_json_object(content) if content else None
    if not (parsed and isinstance(parsed, dict)
            and parsed.get("action") in ("request", "chat")):
        # Primary returned nothing parseable -> try the fallback model
        # (spec: fallback on bad JSON as well as on HTTP failure).
        if content is not None:
            log("warn", "Primary model %s returned unparseable JSON; "
                        "retrying on fallback %s",
                CFG["HERMES_MODEL"], CFG["HERMES_FALLBACK_MODEL"])
        content = hermes_chat(user_id, EXTRACT_SYSTEM, text,
                              CFG["HERMES_FALLBACK_MODEL"])
        parsed = parse_json_object(content) if content else None
    if parsed and isinstance(parsed, dict) and parsed.get("action") in (
            "request", "chat"):
        return parsed
    # Heuristic fallback: a bare command-like phrase -> request.
    log("warn", "Hermes extraction failed; using heuristic for %r", text[:60])
    mtype, q, year, season = heuristic_classify(text)
    if mtype:
        return {"action": "request", "media_type": mtype, "query": q,
                "year": year, "season": season, "reply": None}
    return {"action": "chat", "media_type": "unknown", "query": None,
            "year": None, "season": None,
            "reply": "No te entendí. Prueba con /movie, /tv o /music."}


def parse_json_object(text):
    """Extract the first balanced JSON object from possibly fenced text."""
    if not text:
        return None
    s = text.strip()
    # Strip markdown code fences if present.
    m = re.search(r"```(?:json)?\s*(.*?)```", s, re.DOTALL)
    if m:
        s = m.group(1).strip()
    start = s.find("{")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(s)):
        if s[i] == "{":
            depth += 1
        elif s[i] == "}":
            depth -= 1
            if depth == 0:
                candidate = s[start:i + 1]
                try:
                    return json.loads(candidate)
                except Exception:
                    return None
    return None


def heuristic_classify(text):
    t = text.lower()
    mtype = None
    if any(w in t for w in ("pelicula", "película", "movie", "film")):
        mtype = "movie"
    elif any(w in t for w in ("serie", "series", "show", "tv")):
        mtype = "tv"
    elif any(w in t for w in ("cancion", "canción", "song", "album", "music")):
        mtype = "music"
    if not mtype:
        return None, None, None, None
    q, year, season = parse_query(text)
    return mtype, q, year, season


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #

def tg_api(method, payload=None):
    token = CFG["TELEGRAM_BOT_TOKEN"]
    if not token:
        return None
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    data = urllib.parse.urlencode(payload or {}).encode() \
        if payload else None
    headers = {"Content-Type": "application/x-www-form-urlencoded"} if data else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"{}")
    except Exception as e:  # noqa: BLE001
        log("warn", "Telegram %s failed: %r", method, e)
        return None


def md_escape(s):
    """Escape the few characters Markdown (legacy) treats as special."""
    return (str(s).replace("\\", "\\\\").replace("_", "\\_")
            .replace("*", "\\*").replace("`", "\\`").replace("[", "\\["))


def tg_send(chat_id, text):
    if not text:
        return
    if len(text) > 4000:
        text = text[:3990] + "\u2026"
    tg_api("sendMessage", {"chat_id": chat_id, "text": text,
                           "parse_mode": "Markdown",
                           "disable_web_page_preview": "true"})


def tg_send_plain(chat_id, text):
    """Send text WITHOUT Markdown so exact copy-paste commands stay literal.

    /remove relays shell commands to the owner's terminal. Their arguments
    (e.g. ``media_remove.sh``) contain '_' which Telegram's legacy Markdown
    would mangle, so the /remove plan reply and its "sí" reminder must not be
    parsed as Markdown (D3).
    """
    if not text:
        return
    if len(text) > 4000:
        text = text[:3990] + "..."
    tg_api("sendMessage", {"chat_id": chat_id, "text": text,
                           "disable_web_page_preview": "true"})


def tg_get_updates(offset, timeout):
    token = CFG["TELEGRAM_BOT_TOKEN"]
    if not token:
        return []
    url = ("https://api.telegram.org/bot%s/getUpdates?offset=%d&timeout=%d"
           % (token, offset, timeout))
    req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=timeout + 10) as r:
            data = json.loads(r.read() or b"{}")
        return data.get("result", []) if data.get("ok") else []
    except Exception as e:  # noqa: BLE001
        log("warn", "getUpdates failed: %r", e)
        return []


def is_allowed(user_id):
    return user_id in CFG["_ALLOWED_IDS"]


# --------------------------------------------------------------------------- #
# Request creation + *arr add
# --------------------------------------------------------------------------- #

def parse_query(text):
    """Split a free-text query into (clean_query, year, season)."""
    year = None
    season = None
    q = text.strip()
    m = re.search(r"(19|20)\d{2}", q)
    if m:
        year = int(m.group(0))
        q = (q[:m.start()] + " " + q[m.end():]).strip()
    m = re.search(r"(?:s|season\s*|temporada\s*)(\d{1,2})\b", q, re.IGNORECASE)
    if m:
        season = int(m.group(1))
        q = (q[:m.start()] + " " + q[m.end():]).strip()
    # Drop leftover empty parentheses left by "(year)" / "[year]" removal.
    q = re.sub(r"\(\s*\)|\[\s*\]", "", q).strip()
    q = re.sub(r"\s{2,}", " ", q).strip()
    return q, year, season


def add_to_arr(req):
    """Attempt to add a request to the relevant *arr app. Returns dict of ids."""
    ids = {}
    mt = req["media_type"]
    q = req.get("title") or req.get("query") or ""
    year = req.get("year")
    season = req.get("season")
    try:
        if mt == "movie":
            qp = radarr_quality_profile_id()
            rid = radarr_add(q, year, qp)
            if rid:
                ids["radarr_id"] = rid
        elif mt == "tv":
            sid = sonarr_add(q, year, season)
            if sid:
                ids["sonarr_id"] = sid
        elif mt == "music":
            aid = lidarr_add(q, year)
            if aid:
                ids["lidarr_id"] = aid
    except Exception as e:  # noqa: BLE001
        log("warn", "add_to_arr %s %r failed: %r", mt, q, e)
    return ids


def create_request(chat_id, user_id, media_type, query, source="telegram",
                   external_id=None):
    clean_q, year, season = parse_query(query)
    if media_type == "tv" and season is None:
        # default: latest season handled inside sonarr_add
        pass
    req_id = db_insert({
        "chat_id": chat_id, "user_id": user_id, "media_type": media_type,
        "query": clean_q, "title": clean_q, "year": year, "season": season,
        "external_id": external_id, "source": source,
    })
    req = db_get(req_id)

    # Send the "requested" milestone immediately.
    title_disp = md_escape(clean_q)
    yr = (" (%d)" % year) if year else ""
    tg_send(chat_id, "Buscando *%s%s*…" % (title_disp, yr))
    db_update(req_id, announced_found=0, last_notified_state="requested")

    # Kick off the *arr add in the background so the user gets an ack fast.
    def _add():
        ids = add_to_arr(req)
        if ids:
            db_update(req_id, **ids)
    threading.Thread(target=_add, daemon=True).start()
    return req_id


# --------------------------------------------------------------------------- #
# /remove — operator-shell relay (D3, 2026-12-04)
#
# mediabot has NO privilege to delete anything: media_remove.sh is root-only and
# is NEVER executed here. /remove only *prints* the exact commands the owner
# must run in their own shell. No subprocess, no sudo, no shell execution, and
# the daemon never claims a deletion happened or invents a fingerprint.
# --------------------------------------------------------------------------- #

REMOVE_REMINDER = (
    "No se ha eliminado nada. El propietario tiene que ejecutar en su terminal "
    "el comando del plan y, con la huella que imprima, el comando --apply --plan "
    "que te mostré antes. Un 'sí' aquí no aplica ningún cambio: el bot no puede "
    "borrar ni confirmar el borrado."
)


def _sh_display_title(title):
    """Escape a title for *display* inside a double-quoted shell argument.

    The command is only ever printed, never executed. Escaping keeps the text
    the owner copies well-formed and injection-free; normal titles are unchanged.
    """
    return (str(title).replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
            .replace("\n", " ")
            .replace("\r", " "))


def remove_plan_command(title):
    """Exact read-only plan command the owner runs first."""
    return 'sudo bash media_remove.sh "%s"' % _sh_display_title(title)


def remove_apply_command(title):
    """Exact apply command; <fingerprint> is the value the plan prints.

    The daemon cannot know the fingerprint (it never runs media_remove.sh), so
    it stays a literal placeholder — never an invented hash.
    """
    return ('sudo bash media_remove.sh "%s" --apply --plan <fingerprint>'
            % _sh_display_title(title))


def build_remove_reply(title, rows=None):
    """Compose the /remove reply: explanation + both exact commands.

    It never claims the title was removed and never invents ids, paths or a
    fingerprint. ``rows`` (optional) is a read-only list of matching
    media_requests rows whose real state/id may be mentioned.
    """
    lines = [
        "No puedo eliminar títulos desde el chat: el bot corre como mediabot, "
        "sin privilegios, y la eliminación solo la ejecuta el propietario en su "
        "terminal. Yo solo muestro los comandos exactos:",
        "",
        "1) Plan, solo lectura (imprime la huella/fingerprint):",
        remove_plan_command(title),
        "",
        "2) Aplicar, sustituyendo <fingerprint> por la huella que imprimió el paso 1:",
        remove_apply_command(title),
        "",
        "No se ha eliminado nada: esos comandos los ejecuta el propietario, no yo. "
        "No inventes ids, rutas ni la huella; cópiala del plan. Un 'sí' aquí no "
        "aplica nada.",
    ]
    if rows:
        lines.append("")
        lines.append("Estado actual en la base (solo lectura):")
        for r in rows[:10]:
            lines.append("  #%d %s — %s" % (
                r["id"], r["state"], r.get("title") or r.get("query") or "?"))
    return "\n".join(lines)


def is_affirmative(text):
    """True for a short confirmation like 'sí' (used only with a pending /remove)."""
    t = (text or "").strip().lower().strip("¡!¿?.,;: ")
    return t in (
        "sí", "si", "yes", "vale", "ok", "okay", "dale", "de acuerdo",
        "confirmo", "confirmar", "aplicar", "apply", "adelante", "hazlo",
        "correcto", "claro", "claro que sí", "por supuesto", "así es", "exacto",
    )


def note_remove_pending(chat_id, title):
    """Record that a /remove plan was shown, so a follow-up 'sí' can only remind."""
    with _REMOVE_PENDING_LOCK:
        _REMOVE_PENDING[chat_id] = (time.time() + REMOVE_PENDING_TTL, title)


def pending_remove(chat_id):
    """Return the pending title for chat_id, or None when absent/expired."""
    with _REMOVE_PENDING_LOCK:
        entry = _REMOVE_PENDING.get(chat_id)
        if not entry:
            return None
        expires_at, title = entry
        if time.time() >= expires_at:
            _REMOVE_PENDING.pop(chat_id, None)
            return None
        return title


# --------------------------------------------------------------------------- #
# Telegram command / message handling
# --------------------------------------------------------------------------- #

def handle_command(chat_id, user_id, text):
    parts = text.split(None, 1)
    cmd = parts[0].lower().lstrip("/")
    arg = parts[1].strip() if len(parts) > 1 else ""
    if cmd in ("start", "help"):
        tg_send(chat_id,
                "Hola. Puedes pedir películas, series o música:\n"
                "/movie Nombre (año)\n"
                "/tv Nombre (temporada N)\n"
                "/music Nombre\n"
                "/status — estado de tus peticiones\n"
                "/requests — lista reciente\n"
                "/remove Nombre — comandos para eliminar "
                "(los ejecuta el propietario)")
        return
    if cmd == "remove":
        if not arg:
            tg_send_plain(chat_id, "Uso: /remove Nombre")
            return
        # Read-only relay: never run media_remove.sh, never apply, never claim
        # a deletion. Only print the exact plan + apply commands (D3).
        rows = db_find_by_title(arg)
        tg_send_plain(chat_id, build_remove_reply(arg, rows))
        note_remove_pending(chat_id, arg)
        return
    if cmd == "movie":
        if not arg:
            tg_send(chat_id, "Uso: /movie Nombre (año)")
            return
        create_request(chat_id, user_id, "movie", arg)
        return
    if cmd == "tv":
        if not arg:
            tg_send(chat_id, "Uso: /tv Nombre (temporada N)")
            return
        create_request(chat_id, user_id, "tv", arg)
        return
    if cmd == "music":
        if not arg:
            tg_send(chat_id, "Uso: /music Nombre")
            return
        create_request(chat_id, user_id, "music", arg)
        return
    if cmd == "status":
        rows = db_all_for_chat(chat_id)
        if not rows:
            tg_send(chat_id, "No tienes peticiones todavía.")
            return
        lines = []
        for r in rows[:15]:
            lines.append("\u2022 %s — *%s*" % (r["state"], md_escape(
                r.get("title") or r.get("query") or "?")))
        tg_send(chat_id, "Tus peticiones:\n" + "\n".join(lines))
        return
    if cmd == "requests":
        rows = db_all_for_chat(chat_id)
        if not rows:
            tg_send(chat_id, "No tienes peticiones todavía.")
            return
        lines = []
        for r in rows[:25]:
            lines.append("#%d %s %s [%s]" % (
                r["id"], r["media_type"], md_escape(
                    r.get("title") or r.get("query") or "?"), r["state"]))
        tg_send(chat_id, "\n".join(lines))
        return
    # Unknown command -> treat as natural language.
    handle_natural(chat_id, user_id, text)


def handle_natural(chat_id, user_id, text):
    # D3: an affirmative after a /remove plan must NEVER apply anything. Within
    # the pending TTL it can only produce a reminder to run the printed command
    # in the owner's shell; it never reaches Hermes or the request state machine.
    if is_affirmative(text) and pending_remove(chat_id) is not None:
        tg_send_plain(chat_id, REMOVE_REMINDER)
        return
    parsed = extract_request(user_id, text)
    if parsed.get("action") == "request" and parsed.get("media_type") in (
            "movie", "tv", "music"):
        q = parsed.get("query") or text
        create_request(chat_id, user_id, parsed["media_type"], q)
        return
    # Plain chat: forward to Hermes and echo the reply. CHAT_SYSTEM carries the
    # D3 relay-only guidance so a cheap model never claims a deletion happened.
    reply = parsed.get("reply")
    if not reply:
        content = hermes_chat(user_id, CHAT_SYSTEM, text, CFG["HERMES_MODEL"])
        if content is None:
            content = hermes_chat(
                user_id, CHAT_SYSTEM, text, CFG["HERMES_FALLBACK_MODEL"])
        reply = content
    tg_send(chat_id, reply or "Lo siento, no pude responder.")


def handle_update(update):
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    user = msg.get("from") or {}
    user_id = user.get("id")
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    text = msg.get("text")
    if not text or user_id is None or chat_id is None:
        return
    if not is_allowed(user_id):
        # Silent drop for unauthorized users (spec requirement).
        log("debug", "dropped message from unauthorized user_id=%s", user_id)
        return
    if text.startswith("/"):
        handle_command(chat_id, user_id, text)
    else:
        handle_natural(chat_id, user_id, text)


def telegram_loop():
    offset = 0
    log("info", "telegram poll loop started")
    while not _STOP.is_set():
        try:
            updates = tg_get_updates(offset, TELEGRAM_TIMEOUT)
            for u in updates:
                uid = u.get("update_id")
                if uid is not None:
                    offset = max(offset, uid + 1)
                handle_update(u)
        except Exception as e:  # noqa: BLE001
            log("warn", "telegram loop error: %r", e)
        if _STOP.wait(1):
            break
    log("info", "telegram poll loop stopped")


# --------------------------------------------------------------------------- #
# Jellyseerr auto-discovery
# --------------------------------------------------------------------------- #

def jellyseerr_poll():
    log("info", "jellyseerr discovery started")
    while not _STOP.is_set():
        try:
            discover_jellyseerr()
        except Exception as e:  # noqa: BLE001
            log("warn", "jellyseerr poll error: %r", e)
        if _STOP.wait(JELLYSEERR_POLL_INTERVAL):
            break
    log("info", "jellyseerr discovery stopped")


def discover_jellyseerr():
    if not CFG["JELLYSEERR_URL"] or not CFG["JELLYSEERR_API_KEY"]:
        return
    owner = CFG["_OWNER_ID"]
    if owner is None:
        return
    for flt in ("pending", "approved"):
        st, data = arr_get(
            CFG["JELLYSEERR_URL"], CFG["JELLYSEERR_API_KEY"],
            "/api/v1/request?filter=%s&take=50" % flt)
        if st != 200 or not isinstance(data, dict):
            continue
        for req in data.get("results", data.get("data", [])):
            ext = req.get("id")
            media = req.get("media") or {}
            mtype = "movie" if media.get("mediaType") == "movie" else "tv"
            if db_find_jellyseerr(mtype, ext):
                continue
            title = media.get("title") or req.get("title")
            if not title:
                continue
            db_insert({
                "chat_id": owner, "user_id": owner, "media_type": mtype,
                "query": title, "title": title,
                "external_id": str(ext), "source": "jellyseerr",
            })
            log("info", "Jellyseerr request imported: %s %r (ext=%s)",
                mtype, title, ext)
            # Try to resolve the *arr id so import detection works.
            resolve_arr_id_for_jellyseerr(mtype, media, ext)


def resolve_arr_id_for_jellyseerr(mtype, media, ext):
    tmdb = media.get("tmdbId")
    if mtype == "movie" and tmdb:
        st, movies = arr_get(CFG["RADARR_URL"], CFG["RADARR_API_KEY"],
                             "/api/v3/movie?tmdbId=%s" % tmdb)
        if st == 200 and isinstance(movies, list) and movies:
            rid = movies[0].get("id")
            with db_with() as c:
                c.execute(
                    "UPDATE media_requests SET radarr_id=? WHERE media_type='movie'"
                    " AND external_id=?", (rid, str(ext)))
    elif mtype == "tv" and tmdb:
        st, series = arr_get(CFG["SONARR_URL"], CFG["SONARR_API_KEY"],
                             "/api/v3/series?tvdbId=%s" % tmdb)
        if st == 200 and isinstance(series, list) and series:
            sid = series[0].get("id")
            with db_with() as c:
                c.execute(
                    "UPDATE media_requests SET sonarr_id=? WHERE media_type='tv'"
                    " AND external_id=?", (sid, str(ext)))


# --------------------------------------------------------------------------- #
# State machine poll
# --------------------------------------------------------------------------- #

def process_request(req, torrents, norm_lines):
    req_id = req["id"]
    media_type = req["media_type"]
    state = req["state"]
    now = now_iso()

    # 'removed' is a permanent terminal state (B1 / D3). db_active() already
    # excludes it, but guard here too so a stray/direct call can never send a
    # Telegram message or flip the row back to an active state.
    if state == "removed":
        return

    # ---- FOUND detection (qBittorrent match is the primary signal) ----------
    torrent = find_torrent(torrents, req)
    found = torrent is not None

    # If qBt is unavailable but we have an *arr id, also check its queue.
    if not found and req.get("radarr_id"):
        st, q = arr_get(CFG["RADARR_URL"], CFG["RADARR_API_KEY"],
                        "/api/v3/queue?includeUnknownMovieItems=true")
        if st == 200 and isinstance(q, dict):
            for rec in q.get("records", []):
                if rec.get("movieId") == req["radarr_id"]:
                    found = True
                    break

    if found and state == "requested":
        db_update(req_id, state="found", found_at=now,
                  release_name=(torrent or {}).get("name"))
        if not req["announced_found"]:
            tg_send(req["chat_id"],
                    "Encontrada en qBittorrent: *%s*"
                    % md_escape((torrent or {}).get("name", "?")))
            db_update(req_id, announced_found=1, last_notified_state="found")
        req["state"] = "found"
        state = "found"

    # ---- DOWNLOADING detection (two advancing samples) --------------------
    if state in ("found", "downloading", "preparing"):
        if torrent is not None:
            downloaded = (torrent.get("progress") or 0) * (torrent.get("size") or 0)
            dlspeed = torrent.get("dlspeed") or 0
            try:
                samples = json.loads(req.get("dl_samples") or "[]")
            except Exception:
                samples = []
            samples.append([int(time.time()), downloaded, dlspeed])
            samples = samples[-2:]  # keep only the last two
            db_update(req_id, dl_samples=json.dumps(samples))

            progress = False
            if len(samples) == 2:
                t0, d0, s0 = samples[0]
                t1, d1, s1 = samples[1]
                # Two consecutive samples with increasing bytes AND dlspeed > 0.
                if (d1 - d0) > 0 and s1 > 0 and (t1 - t0) >= 1:
                    progress = True

            if progress:
                db_update(req_id, last_progress_at=now)
                if req["announced_stalled"]:
                    # Resumed after a stall: clear the flag, no new message.
                    db_update(req_id, announced_stalled=0)
                if state == "found" and not req["announced_downloading"]:
                    pct = (torrent.get("progress") or 0) * 100
                    size = human_size(torrent.get("size") or 0)
                    db_update(req_id, state="downloading", downloading_at=now)
                    tg_send(req["chat_id"],
                            "Descarga iniciada — %.0f%% (%s)" % (pct, size))
                    db_update(req_id, announced_downloading=1,
                              last_notified_state="downloading")
                    req["state"] = "downloading"
                    state = "downloading"

            # ---- STALLED detection (10 min no progress) -------------------
            # Only fire when no progress was observed THIS sweep, so a resumed
            # download does not wrongly trigger the stall notice.
            if state in ("found", "downloading") and not progress:
                last_prog = req.get("last_progress_at") or req.get("found_at")
                if last_prog and age_seconds(last_prog) > STALL_SECONDS \
                        and not req["announced_stalled"]:
                    tg_send(req["chat_id"],
                            "Descarga detenida/sin seeds — reintentando")
                    db_update(req_id, announced_stalled=1,
                              last_notified_state="stalled")

    # ---- IMPORT detection (per client) ------------------------------------
    imported = False
    media_path = None
    if media_type == "movie" and req.get("radarr_id"):
        info = radarr_movie(req["radarr_id"])
        if info:
            media_path = info.get("path")
            if media_path and not req.get("media_path"):
                db_update(req_id, media_path=media_path)
            imported = info.get("has_file")
    elif media_type == "tv" and req.get("sonarr_id"):
        imported = sonarr_imported(req["sonarr_id"])
    elif media_type == "music" and req.get("lidarr_id"):
        imported = lidarr_imported(req["lidarr_id"])

    if imported and not req.get("import_at"):
        db_update(req_id, import_at=now)

    # ---- PREPARING / READY (movies: wait for normalizer) ------------------
    if imported:
        if media_type == "movie":
            normalized = is_normalized(media_path or req.get("media_path"),
                                      norm_lines)
            # 15 min grace: ready even if the normalizer has not reported yet.
            grace = req.get("import_at") and \
                age_seconds(req.get("import_at")) > READY_GRACE_SECONDS
            if not normalized and not grace and state != "preparing":
                db_update(req_id, state="preparing")
                if not req["announced_preparing"]:
                    tg_send(req["chat_id"],
                            "Descargada — optimizando para la TV")
                    db_update(req_id, announced_preparing=1,
                              last_notified_state="preparing")
                req["state"] = "preparing"
                state = "preparing"
            if normalized or grace:
                # When ready only by the 15-min grace (normalizer hasn't
                # reported yet) the spec wants "lista (aún optimizando)".
                mark_ready(req, media_type, now,
                          optimizing=bool(grace and not normalized))
        else:
            # TV / music: ready as soon as it is imported (no normalizer step).
            mark_ready(req, media_type, now)
        return

    # ---- TIMEOUTS ---------------------------------------------------------
    # A request older than 48h is handled by the expiry path below; only nudge
    # with "Sin resultados aún" while it is still inside the 48h window.
    if state == "requested":
        if age_seconds(req["created_at"]) > TIMEOUT_6H_SECONDS \
                and age_seconds(req["created_at"]) < TIMEOUT_48H_SECONDS \
                and not req["timeout_6h_sent"]:
            tg_send(req["chat_id"], "Sin resultados aún para *%s*"
                    % md_escape(req.get("title") or req.get("query") or "?"))
            db_update(req_id, timeout_6h_sent=1)
    if state not in ("ready",) and \
            age_seconds(req["created_at"]) > TIMEOUT_48H_SECONDS \
            and not req["timeout_48h_sent"]:
        tg_send(req["chat_id"],
                "Resumen: *%s* no estuvo lista en 48 h. Se detiene el "
                "seguimiento." % md_escape(
                    req.get("title") or req.get("query") or "?"))
        db_update(req_id, timeout_48h_sent=1, state="expired",
                  last_notified_state="expired")


def mark_ready(req, media_type, now, optimizing=False):
    # A removed row is a permanent, operator-driven terminal state. It must
    # never be re-announced nor flipped back to 'ready', even if
    # announced_ready was somehow cleared. This guard comes BEFORE the
    # announced_ready short-circuit because that branch would otherwise run
    # db_update(state='ready') on a removed row (B3 / D3).
    if req.get("state") == "removed":
        return
    if req["announced_ready"]:
        # Already announced; just ensure terminal state is set.
        db_update(req["id"], state="ready")
        return
    sub = "n/a"
    try:
        sub = bazarr_subtitle_status(req)
    except Exception as e:  # noqa: BLE001
        log("warn", "bazarr subtitle check failed for req %s: %r", req["id"], e)
    db_update(req["id"], subtitle_status=sub)
    title_disp = md_escape(req.get("title") or req.get("query") or "?")
    suffix = " (aún optimizando)" if optimizing else ""
    if media_type in ("movie", "tv"):
        tg_send(req["chat_id"],
                "Lista para ver: *%s* — subtítulos es-LA: %s%s"
                % (title_disp, sub, suffix))
    else:
        tg_send(req["chat_id"], "Lista para escuchar: *%s*%s" % (title_disp, suffix))
    db_update(req["id"], state="ready", announced_ready=1,
              last_notified_state="ready")


def reconcile_expired_movies():
    """Re-check expired movie requests against Radarr's own truth.

    Expiry is a *notification* terminal state, not a fact: a film can be
    recovered out of band (manual search, re-grab) and never be announced
    because state_machine_loop only iterates db_active(). This pass restores
    the "Lista para ver" notice for films that Radarr now reports as having a
    file.

    Safety: only rows with a radarr_id are checkable, and only movies. A row
    whose Radarr movie has no file, or whose Radarr lookup fails, is left
    untouched. After a successful reconcile the row becomes 'ready' and drops
    out of db_expired_movies(), so this pass is idempotent and can never
    re-announce. A Radarr hiccup here can never break the state machine loop.
    """
    try:
        rows = db_expired_movies()
    except Exception as e:  # noqa: BLE001
        log("warn", "expired reconcile query failed: %r", e)
        return
    for req in rows:
        rid = req["id"]
        try:
            st, m = arr_get(CFG["RADARR_URL"], CFG["RADARR_API_KEY"],
                            "/api/v3/movie/%s" % req["radarr_id"])
        except Exception as e:  # noqa: BLE001
            log("warn", "expired reconcile radarr lookup failed for %s: %r", rid, e)
            continue
        if st != 200 or not isinstance(m, dict):
            continue
        if not m.get("hasFile"):
            continue
        mf = m.get("movieFile")
        if isinstance(mf, dict):
            # Prefer the absolute movieFile path; fall back to joining the
            # folder path with the relative path (some Radarr versions omit
            # the absolute 'path' field).
            media_path = mf.get("path")
            if not media_path and m.get("path") and mf.get("relativePath"):
                media_path = m["path"].rstrip("/") + "/" + mf["relativePath"]
        else:
            media_path = m.get("path")
        if not media_path:
            media_path = m.get("path")
        # Keep a previously recorded import time; otherwise use the movie
        # file's own date — Radarr reports 'dateCreated', but some builds only
        # populate 'dateAdded' — else the current time.
        import_at = req.get("import_at")
        if not import_at and isinstance(mf, dict):
            import_at = mf.get("dateCreated") or mf.get("dateAdded")
        if not import_at:
            import_at = now_iso()
        db_update(rid,
                  title=m.get("title") or req.get("title") or req.get("query"),
                  year=m.get("year") if m.get("year") is not None else req.get("year"),
                  media_path=media_path,
                  import_at=import_at,
                  state="ready")
        log("info", "reconciled expired request %s (%s) — Radarr hasFile",
            rid, req.get("title") or req.get("query"))
        # Re-read so announced_ready reflects the database, not the stale dict,
        # then let mark_ready announce (or, if already announced, just keep the
        # terminal state) — it will never send twice.
        fresh = db_get(rid)
        if fresh:
            mark_ready(fresh, "movie", now_iso())


def state_machine_loop():
    log("info", "state machine loop started")
    while not _STOP.is_set():
        try:
            torrents = None
            try:
                torrents = qbt_client().get_torrents()
            except Exception as e:  # noqa: BLE001
                log("warn", "qBt unavailable this sweep: %r", e)
            norm_lines = read_normalizer_lines()
            for req in db_active():
                try:
                    process_request(req, torrents, norm_lines)
                except Exception as e:  # noqa: BLE001
                    log("warn", "process_request %s failed: %r", req.get("id"), e)
            # Expired rows never appear in db_active(); reconcile any that were
            # recovered out of band (manual search / re-grab) so they still get
            # their "Lista para ver" notice. Guarded so a Radarr hiccup can
            # never kill the state-machine loop.
            try:
                reconcile_expired_movies()
            except Exception as e:  # noqa: BLE001
                log("warn", "expired reconcile failed: %r", e)
        except Exception as e:  # noqa: BLE001
            log("warn", "state machine sweep error: %r", e)
        if _STOP.wait(POLL_INTERVAL):
            break
    log("info", "state machine loop stopped")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def shutdown(signum, frame):
    log("info", "received signal %s; shutting down", signum)
    _STOP.set()


def main():
    load_config()
    # Ensure the DB exists and the schema is applied before any thread starts.
    try:
        open_db().close()
    except Exception as e:  # noqa: BLE001
        log("error", "could not initialise database: %r", e)
        sys.exit(1)

    if not CFG["TELEGRAM_BOT_TOKEN"]:
        log("warn", "TELEGRAM_BOT_TOKEN not set — Telegram disabled")
    if not CFG["HERMES_API_KEY"]:
        log("warn", "HERMES_API_KEY not set — NL extraction will fall back to "
                    "heuristics only")

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    threads = []
    if CFG["TELEGRAM_BOT_TOKEN"]:
        threads.append(threading.Thread(target=telegram_loop, daemon=True))
    threads.append(threading.Thread(target=state_machine_loop, daemon=True))
    if CFG["JELLYSEERR_URL"] and CFG["JELLYSEERR_API_KEY"]:
        threads.append(threading.Thread(target=jellyseerr_poll, daemon=True))

    for t in threads:
        t.start()
    log("info", "media_assistant started (%d worker thread(s))", len(threads))

    try:
        while not _STOP.is_set():
            _STOP.wait(1)
    except KeyboardInterrupt:
        _STOP.set()
    log("info", "media_assistant shutting down; waiting for threads")
    for t in threads:
        t.join(timeout=5)
    log("info", "media_assistant stopped")


if __name__ == "__main__":
    main()
