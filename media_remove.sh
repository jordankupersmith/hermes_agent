#!/usr/bin/env bash
#
# Remove one movie through the services that own its state. PLAN is the default:
# resolve and print the Radarr/qBittorrent/Jellyfin/assistant identities, then a
# fingerprint and an apply command. No service or database mutation happens
# without --apply.
#
#   sudo bash media_remove.sh "Project Hail Mary"
#   sudo bash media_remove.sh "Project Hail Mary" --apply
#   sudo bash media_remove.sh "Project Hail Mary" --id 1 --file-only
#   sudo bash media_remove.sh "Project Hail Mary" --apply --yes --plan <sha256>
#
# Default (D6): delete the whole Radarr entry, its files, and an import
# exclusion. --file-only deletes only Radarr's movieFile and unmonitors the
# entry. Matching torrents are stopped, then removed WITH their files through
# qbt_admin.sh; Jellyfin removes its own item through jellyfin_admin.sh.
#
# SAFETY RULE: NEVER use a bare `rm` of a library file. Every deletion goes
# through the Radarr, qBittorrent, or Jellyfin API. Ambiguous titles, active
# downloads, unresolved facts, and changed non-interactive fingerprints are
# refused before the first write. Secrets come only from the existing helpers'
# locations (/opt/media-assistant/.env, $QB_PASS, and
# /etc/media-vm/qbt_webui_password) and are never printed.
#
# The assistant's 'removed' terminal-state migration and db_active() exclusion
# are owned by the media_assistant.py change (subtask B3). This script updates
# the row last and adds removed_at when necessary so that change can be applied
# independently.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
TITLE=""
MOVIE_ID=""
APPLY=0
YES=0
FILE_ONLY=0
PLAN_FP=""

usage() {
    cat <<'USAGE'
usage: sudo bash media_remove.sh "<title>" [--id <n>] [--file-only]
       sudo bash media_remove.sh "<title>" [--id <n>] [--file-only] --apply
       sudo bash media_remove.sh "<title>" [--id <n>] [--file-only] \
           --apply --yes --plan <sha256>

  (no --apply)  resolve exactly one movie and print the plan; write nothing.
  --id <n>      disambiguate a title match by Radarr movie id.
  --file-only   keep Radarr's movie entry, delete its movieFile, and unmonitor.
                Default: delete the whole entry with files + import exclusion.
  --apply       execute in queue -> torrent -> Radarr -> Jellyfin -> DB order.
                Interactive runs without --yes require the literal answer yes.
  --yes         non-interactive confirmation; --plan is then also mandatory.
  --plan <hash> require the re-resolved plan to have exactly this fingerprint.
  -h, --help    show this help.

No library file is ever removed directly; all deletions use owner APIs.
USAGE
}

while [ $# -gt 0 ]; do
    case "$1" in
        --id)
            [ $# -ge 2 ] && [ -n "${2:-}" ] || { echo "--id needs a value" >&2; exit 2; }
            MOVIE_ID="$2"; shift ;;
        --apply) APPLY=1 ;;
        --yes) YES=1 ;;
        --file-only) FILE_ONLY=1 ;;
        --plan)
            [ $# -ge 2 ] && [ -n "${2:-}" ] || { echo "--plan needs a value" >&2; exit 2; }
            PLAN_FP="$2"; shift ;;
        -h|--help) usage; exit 0 ;;
        --*) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
        *)
            [ -z "$TITLE" ] || { echo "only one title is allowed" >&2; exit 2; }
            TITLE="$1" ;;
    esac
    shift
done

[ -n "$TITLE" ] || { usage >&2; exit 2; }
[ "$(id -u)" -eq 0 ] || { echo "must run as root: sudo bash $0" >&2; exit 1; }

TITLE="$TITLE" MOVIE_ID="$MOVIE_ID" APPLY="$APPLY" YES="$YES" \
FILE_ONLY="$FILE_ONLY" PLAN_FP="$PLAN_FP" SCRIPT_DIR="$SCRIPT_DIR" \
ENVF="${ENVF:-/opt/media-assistant/.env}" \
RD_BASE="${RD_BASE:-http://192.168.122.10:7878}" \
QB_BASE="${QB_BASE:-http://192.168.122.10:8080}" \
QBPWF="${QBPWF:-/etc/media-vm/qbt_webui_password}" \
MEDIA_ASSISTANT_DB="${MEDIA_ASSISTANT_DB:-/var/lib/media-assistant/requests.db}" \
QBT_ADMIN="${QBT_ADMIN:-$SCRIPT_DIR/qbt_admin.sh}" \
JF_ADMIN="${JF_ADMIN:-$SCRIPT_DIR/jellyfin_admin.sh}" \
python3 - <<'PY'
import datetime
import getpass
import hashlib
import http.cookiejar
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TITLE = os.environ["TITLE"]
WANT_ID = os.environ.get("MOVIE_ID") or ""
APPLY = os.environ.get("APPLY") == "1"
YES = os.environ.get("YES") == "1"
FILE_ONLY = os.environ.get("FILE_ONLY") == "1"
GIVEN_FP = (os.environ.get("PLAN_FP") or "").lower()
RD = os.environ["RD_BASE"].rstrip("/")
QB = os.environ["QB_BASE"].rstrip("/")
ENVF = os.environ["ENVF"]
DB_PATH = os.environ["MEDIA_ASSISTANT_DB"]
QBT_ADMIN = os.environ["QBT_ADMIN"]
JF_ADMIN = os.environ["JF_ADMIN"]
QBPWF = os.environ["QBPWF"]


class RemoveError(Exception):
    pass


def exception_hook(kind, value, traceback):
    if kind is RemoveError:
        print("ERROR: %s" % value, file=sys.stderr)
    else:
        sys.__excepthook__(kind, value, traceback)


sys.excepthook = exception_hook


def norm(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def now_iso():
    return datetime.datetime.now().replace(microsecond=0).isoformat()


def human_size(value):
    try:
        return "%.2f GiB (%d bytes)" % (int(value or 0) / 2**30, int(value or 0))
    except (TypeError, ValueError):
        return "unknown"


def env_value(path, key):
    try:
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                if raw.startswith(key + "="):
                    return raw.rstrip("\n").split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


RD_KEY = env_value(ENVF, "RADARR_API_KEY")
if not RD_KEY:
    raise RemoveError("no RADARR_API_KEY in %s" % ENVF)
if WANT_ID and (not WANT_ID.isdigit() or int(WANT_ID) <= 0):
    raise RemoveError("--id must be a positive integer")
if GIVEN_FP and not re.fullmatch(r"[0-9a-f]{64}", GIVEN_FP):
    raise RemoveError("--plan must be a 64-character sha256 fingerprint")
if APPLY and YES and not GIVEN_FP:
    raise RemoveError("--yes requires --plan <fingerprint>; zero writes")
CONFIRM_TTY = None
if APPLY and not YES:
    try:
        tty_fd = os.open("/dev/tty", os.O_RDWR)
        CONFIRM_TTY = os.fdopen(tty_fd, "r", encoding="utf-8")
    except OSError:
        pass
    else:
        # Keep the original non-interactive guard meaningful despite Python's
        # heredoc stdin; confirmation below still uses /dev/tty explicitly.
        sys.stdin = CONFIRM_TTY
if APPLY and not sys.stdin.isatty() and not (YES and GIVEN_FP):
    raise RemoveError("non-interactive --apply requires BOTH --yes and --plan <fingerprint>")
for helper in (QBT_ADMIN, JF_ADMIN):
    if not os.path.isfile(helper):
        raise RemoveError("required helper is missing: %s" % helper)


def rd_call(path, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode()
    headers = {"X-Api-Key": RD_KEY, "Content-Type": "application/json"}
    req = urllib.request.Request(RD + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            raw = response.read()
            try:
                return response.status, (json.loads(raw) if raw else None)
            except Exception:
                return response.status, None
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except urllib.error.URLError as exc:
        raise RemoveError("cannot reach Radarr at %s: %s" % (RD, exc.reason))


def rd_get(path):
    status, body = rd_call(path)
    if status != 200:
        raise RemoveError("Radarr GET %s returned HTTP %s" % (path, status))
    return body


def radarr_movie(movie_id):
    status, body = rd_call("/api/v3/movie/%s" % movie_id)
    if status == 404:
        return None
    if status != 200 or not isinstance(body, dict):
        raise RemoveError("Radarr movie/%s read-back returned HTTP %s" % (movie_id, status))
    return body


# The plan opens SQLite read-only and never runs the daemon's schema creation.
def assistant_rows(path=DB_PATH):
    if not os.path.exists(path):
        return [], False
    uri = "file:%s?mode=ro" % urllib.parse.quote(os.path.abspath(path))
    try:
        con = sqlite3.connect(uri, uri=True, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=30000")
        table = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_requests'"
        ).fetchone()
        if not table:
            con.close()
            raise RemoveError("assistant DB has no media_requests table: %s" % path)
        columns = {r[1] for r in con.execute("PRAGMA table_info(media_requests)")}
        needed = {"id", "chat_id", "media_type", "title", "query", "radarr_id",
                  "state", "announced_ready", "last_notified_state", "updated_at"}
        if not needed.issubset(columns):
            con.close()
            raise RemoveError("assistant media_requests schema is incomplete")
        rows = [dict(r) for r in con.execute(
            "SELECT * FROM media_requests WHERE media_type='movie' ORDER BY id")]
        con.close()
        return rows, True
    except sqlite3.Error as exc:
        raise RemoveError("cannot read assistant DB %s: %s" % (path, exc))


class QbtClient:
    """Read/stop client using qbt_admin.sh's Host headers and credential order."""

    def __init__(self):
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(
            http.cookiejar.CookieJar()))
        self.password = ""

    def call(self, path, data=None):
        headers = {"Host": "localhost:8080",
                   "Referer": "http://localhost:8080/",
                   "Origin": "http://localhost:8080/"}
        encoded = None if data is None else urllib.parse.urlencode(data).encode()
        if encoded is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(QB + path, data=encoded, headers=headers)
        try:
            with self.opener.open(req, timeout=30) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()
        except urllib.error.URLError as exc:
            raise RemoveError("cannot reach qBittorrent at %s: %s" % (QB, exc.reason))

    @staticmethod
    def candidates():
        if os.environ.get("QB_PASS"):
            yield "environment", os.environ["QB_PASS"]
        try:
            with open(QBPWF, encoding="utf-8") as fh:
                password = fh.readline().strip()
            if password:
                yield "stored file", password
        except OSError:
            pass
        # Same final discovery source as qbt_admin.sh. The value is parsed in
        # memory, never logged, and never placed in subprocess argv.
        cmd = ["ssh", "-i", "/etc/media-vm/deploy_ed25519", "-o", "IdentitiesOnly=yes",
               "-o", "UserKnownHostsFile=/etc/media-vm/known_hosts",
               "-o", "ConnectTimeout=15", "jordan@192.168.122.10",
               "sudo docker logs qbittorrent 2>&1 | grep -i 'temporary password' | tail -1"]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
            match = re.search(r"password[^:]*: *([^\r\n]+)", result.stdout, re.I)
            if match and match.group(1).strip():
                yield "container log", match.group(1).strip()
        except (OSError, subprocess.SubprocessError):
            pass

    def login(self):
        status, raw = self.call("/api/v2/app/version")
        if status == 200 and raw.decode("utf-8", "replace").startswith("v"):
            return
        tried = 0
        for _, password in self.candidates():
            if tried >= 2:
                break
            tried += 1
            status, raw = self.call("/api/v2/auth/login", {
                "username": "admin", "password": password,
                "referer": "http://localhost:8080/"})
            text = raw.decode("utf-8", "replace").strip()
            if status == 200 and text.startswith("Ok"):
                self.password = password
                return
            if status == 403 or "banned" in text.lower():
                raise RemoveError("qBittorrent has banned this source IP; restart it before removal")
        if sys.stdin.isatty():
            password = getpass.getpass("qBittorrent WebUI password: ")
            if password:
                status, raw = self.call("/api/v2/auth/login", {
                    "username": "admin", "password": password,
                    "referer": "http://localhost:8080/"})
                if status == 200 and raw.decode("utf-8", "replace").strip().startswith("Ok"):
                    self.password = password
                    return
        raise RemoveError("qBittorrent login failed with the existing credential sources")

    def torrents(self):
        status, raw = self.call("/api/v2/torrents/info")
        if status != 200:
            raise RemoveError("qBittorrent torrents/info returned HTTP %s" % status)
        try:
            rows = json.loads(raw)
        except Exception:
            raise RemoveError("qBittorrent returned an unreadable torrent list")
        if not isinstance(rows, list):
            raise RemoveError("qBittorrent returned an invalid torrent list")
        return rows

    def stop(self, torrent_hash):
        status, _ = self.call("/api/v2/torrents/stop", {"hashes": torrent_hash})
        if status in (400, 404):  # qBittorrent 4.x spelling; 5.x uses /stop.
            status, _ = self.call("/api/v2/torrents/pause", {"hashes": torrent_hash})
        if status != 200:
            raise RemoveError("qBittorrent could not stop torrent %s (HTTP %s)" %
                              (torrent_hash, status))
        current = next((t for t in self.torrents()
                        if str(t.get("hash") or "").lower() == torrent_hash.lower()), None)
        if current is None:
            return  # Another actor already removed it; deletion read-back agrees.
        state = str(current.get("state") or "").lower()
        if state not in ("stoppeddl", "stoppedup", "pauseddl", "pausedup"):
            raise RemoveError("torrent %s did not read back as stopped (state=%s)" %
                              (torrent_hash, state))


def hash_match(torrent, queue_row):
    left = str(torrent.get("hash") or "").strip().lower()
    right = str(queue_row.get("downloadId") or "").strip().lower()
    return bool(left and right and
                (left == right or left.startswith(right) or right.startswith(left)))


def release_match(left, right):
    a, b = norm(left), norm(right)
    if not a or not b:
        return False
    if a == b:
        return True
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 6 and short in long_


def matching_torrents(torrents, queue, title, rows):
    hits = []
    for torrent in torrents:
        matched = any(hash_match(torrent, q) or
                      release_match(q.get("title"), torrent.get("name")) for q in queue)
        if not matched:
            matched = release_match(title, torrent.get("name"))
        if not matched:
            matched = any(release_match(r.get("release_name"), torrent.get("name"))
                          for r in rows)
        if matched:
            hits.append(torrent)
    return sorted(hits, key=lambda t: str(t.get("hash") or "").lower())


def jf_plan(title):
    env = dict(os.environ)
    env["JF_OUTPUT"] = "json"
    try:
        result = subprocess.run(["bash", JF_ADMIN, "--remove-item", title],
                                capture_output=True, text=True, timeout=150, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RemoveError("cannot run jellyfin_admin.sh: %s" % exc)
    payload = None
    for line in reversed(result.stdout.splitlines()):
        if line.startswith("{"):
            try:
                payload = json.loads(line)
                break
            except Exception:
                pass
    if not isinstance(payload, dict):
        raise RemoveError("jellyfin_admin.sh could not resolve the item (exit %s)" %
                          result.returncode)
    status = payload.get("status")
    if status == "not_found":
        return None
    if status != "ok" or result.returncode != 0:
        raise RemoveError("Jellyfin item resolution failed: %s" % status)
    item = payload.get("item") or {}
    if not item.get("id"):
        raise RemoveError("Jellyfin item resolution returned no id")
    return item


def jf_apply(title):
    env = dict(os.environ)
    env["JF_OUTPUT"] = "json"
    result = subprocess.run(["bash", JF_ADMIN, "--remove-item", title, "--apply"],
                            capture_output=True, text=True, timeout=150, env=env)
    if result.stdout:
        print(result.stdout.rstrip())
    if result.returncode != 0:
        if result.stderr:
            print(result.stderr.rstrip(), file=sys.stderr)
        raise RemoveError("jellyfin_admin.sh --remove-item --apply failed (exit %s)" %
                          result.returncode)
    if jf_plan(title) is not None:
        raise RemoveError("Jellyfin item is still present after deletion")


def queue_rows_for(queue, movie_id):
    rows = queue.get("records") if isinstance(queue, dict) else queue
    if not isinstance(rows, list):
        raise RemoveError("Radarr returned an invalid queue")
    return [q for q in rows if isinstance(q, dict) and str(q.get("movieId")) == str(movie_id)]


def exclusion_present(exclusions, movie):
    if not isinstance(exclusions, list):
        return False
    tmdb = movie.get("tmdbId")
    title = norm(movie.get("title"))
    year = movie.get("year")
    for row in exclusions:
        if not isinstance(row, dict):
            continue
        if tmdb and str(row.get("tmdbId") or "") == str(tmdb):
            return True
        if title and norm(row.get("movieTitle") or row.get("title")) == title \
                and (not year or not row.get("movieYear") or
                     str(row.get("movieYear")) == str(year)):
            return True
    return False


all_assistant, db_exists = assistant_rows()
movies = rd_get("/api/v3/movie")
if not isinstance(movies, list):
    raise RemoveError("Radarr returned an invalid movie list")
queue = rd_get("/api/v3/queue?page=1&pageSize=250&includeUnknownMovieItems=true&includeMovie=true")
exclusions = [] if FILE_ONLY else rd_get("/api/v3/importlist/exclusion")
if not FILE_ONLY and not isinstance(exclusions, list):
    raise RemoveError("Radarr returned an invalid import-exclusion list")

# Exact normalised titles win over substring matches, as in library_status.sh.
hits = [m for m in movies if norm(TITLE) and norm(TITLE) in norm(m.get("title"))]
exact = [m for m in hits if norm(m.get("title")) == norm(TITLE)]
if exact:
    hits = exact
if WANT_ID:
    hits = [m for m in hits if str(m.get("id")) == WANT_ID]
if len(hits) > 1:
    choices = ", ".join("id=%s %s (%s)" % (m.get("id"), m.get("title"), m.get("year"))
                        for m in hits)
    raise RemoveError("ambiguous title; use --id <n>: " + choices)

movie = hits[0] if hits else None
if movie is not None:
    fresh = radarr_movie(movie.get("id"))
    movie = fresh

resume_rows = []
if movie is None:
    # A whole-entry delete can have completed before a later step failed. The
    # assistant's radarr_id is the preferred durable identity for a safe resume.
    for row in all_assistant:
        if WANT_ID and str(row.get("radarr_id") or "") != WANT_ID:
            continue
        candidate_text = "%s %s" % (row.get("title") or "", row.get("query") or "")
        if WANT_ID or (norm(TITLE) and norm(TITLE) in norm(candidate_text)):
            resume_rows.append(row)
    ids = sorted({str(r.get("radarr_id")) for r in resume_rows if r.get("radarr_id") is not None})
    if len(ids) > 1:
        raise RemoveError("cannot resume: matching assistant rows have %d Radarr ids" % len(ids))
    if len(ids) == 1:
        first = resume_rows[0]
        movie = {"id": int(ids[0]), "title": first.get("title") or TITLE,
                 "year": first.get("year"), "path": first.get("media_path"),
                 "hasFile": False, "monitored": False, "movieFile": None,
                 "_resume": True}
    elif not FILE_ONLY:
        # Requests that did not originate in the assistant have no row. Radarr's
        # import exclusion is independent proof that its entry was already
        # deleted, and permits both idempotence and a safe post-Radarr resume.
        ehits = [e for e in exclusions if isinstance(e, dict) and norm(TITLE) and
                 norm(TITLE) in norm(e.get("movieTitle") or e.get("title"))]
        eexact = [e for e in ehits
                  if norm(e.get("movieTitle") or e.get("title")) == norm(TITLE)]
        if eexact:
            ehits = eexact
        if len(ehits) > 1:
            raise RemoveError("no Radarr movie and multiple import exclusions match %r" % TITLE)
        if ehits:
            excluded = ehits[0]
            known_id = excluded.get("radarrId") or (WANT_ID if WANT_ID else 0)
            movie = {"id": int(known_id),
                     "title": excluded.get("movieTitle") or excluded.get("title") or TITLE,
                     "year": excluded.get("movieYear") or excluded.get("year"),
                     "path": None, "hasFile": False, "monitored": False,
                     "movieFile": None, "_resume": True, "_entry_absent": True}
    if movie is None:
        raise RemoveError("no Radarr movie matching %r" % TITLE)

movie_id = movie.get("id")
if movie_id is None:
    raise RemoveError("resolved Radarr movie has no id")
movie_file = movie.get("movieFile") if isinstance(movie.get("movieFile"), dict) else {}
movie_file_id = movie_file.get("id")
if movie.get("hasFile") and not movie_file_id:
    raise RemoveError("Radarr says hasFile=true but movieFile id is unresolved")
if FILE_ONLY and movie.get("_resume"):
    raise RemoveError("--file-only cannot resume with the Radarr entry already absent")
if not FILE_ONLY and movie.get("_resume") and not exclusion_present(exclusions, movie):
    raise RemoveError("cannot resume whole-entry removal: Radarr import exclusion is absent")

selected_rows = []
for row in all_assistant:
    rid = row.get("radarr_id")
    if rid is not None and str(rid) == str(movie_id):
        selected_rows.append(row)
    elif rid is None and norm(TITLE) and norm(TITLE) in norm(
            "%s %s" % (row.get("title") or "", row.get("query") or "")):
        selected_rows.append(row)
selected_rows.sort(key=lambda r: int(r["id"]))
resolved_title = movie.get("title") or TITLE
queue_rows = queue_rows_for(queue, movie_id)
if any(q.get("id") is None for q in queue_rows):
    raise RemoveError("a matching Radarr queue row has no id")

qbt = QbtClient()
qbt.login()
all_torrents = qbt.torrents()
torrents = matching_torrents(all_torrents, queue_rows, resolved_title, selected_rows)
for torrent in torrents:
    if not torrent.get("hash") or not torrent.get("name"):
        raise RemoveError("a matching torrent has no hash/name")
    save_path = torrent.get("save_path") or ""
    if save_path != "/data/torrents" and not save_path.startswith("/data/torrents/"):
        raise RemoveError("torrent save_path is outside /data/torrents: %s" % save_path)
    # qbt_admin.sh --remove-torrent deliberately accepts exactly one normalised
    # name match. Prove that primitive will select this same torrent before the
    # queue is touched; otherwise its safety refusal would leave a partial plan.
    helper_hits = [t for t in all_torrents
                   if norm(torrent["name"]) in norm(t.get("name") or "")]
    if len(helper_hits) != 1 or str(helper_hits[0].get("hash") or "").lower() != \
            str(torrent["hash"]).lower():
        raise RemoveError("qbt_admin.sh would not resolve exactly one torrent for %r" %
                          torrent["name"])

jellyfin_item = jf_plan(resolved_title)
row_ids = sorted(int(r["id"]) for r in selected_rows)
torrent_hashes = sorted(str(t["hash"]).lower() for t in torrents)
canonical = "\n".join([
    "radarr_id=%s" % movie_id,
    "movie_file_id=%s" % (movie_file_id if movie_file_id is not None else ""),
    "torrent_hashes=%s" % ",".join(torrent_hashes),
    "jellyfin_item_id=%s" % ((jellyfin_item or {}).get("id") or ""),
    "assistant_row_ids=%s" % ",".join(str(i) for i in row_ids),
])
fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

print("== Radarr ==")
print("  id         : %s%s" % (movie_id, " (entry already absent; resume)" if movie.get("_resume") else ""))
print("  title      : %s" % resolved_title)
print("  year       : %s" % (movie.get("year") if movie.get("year") is not None else "?"))
print("  path       : %s" % (movie.get("path") or "?"))
print("  hasFile    : %s" % bool(movie.get("hasFile")))
print("  monitored  : %s" % bool(movie.get("monitored")))
print("  sizeOnDisk : %s" % human_size(movie.get("sizeOnDisk")))
print("  movieFile  : %s" % (movie_file_id if movie_file_id is not None else "(none)"))
print("  mode       : %s" % ("file-only + unmonitor" if FILE_ONLY else
                              "whole entry + files + import exclusion"))
print("== Radarr queue ==")
if queue_rows:
    for q in queue_rows:
        print("  id=%s status=%s tracked=%s title=%s" %
              (q.get("id"), q.get("status"), q.get("trackedDownloadState"), q.get("title")))
else:
    print("  (none)")
print("== qBittorrent ==")
if torrents:
    for t in torrents:
        print("  hash=%s" % t.get("hash"))
        print("    name=%s" % t.get("name"))
        print("    size=%s save_path=%s state=%s" %
              (human_size(t.get("size")), t.get("save_path"), t.get("state")))
else:
    print("  (none)")
print("== assistant media_requests ==")
if selected_rows:
    for row in selected_rows:
        print("  id=%s state=%s announced_ready=%s chat_id=%s" %
              (row.get("id"), row.get("state"), row.get("announced_ready"), row.get("chat_id")))
else:
    print("  (none%s)" % ("" if db_exists else "; DB absent"))
print("== Jellyfin ==")
if jellyfin_item:
    print("  id=%s" % jellyfin_item.get("id"))
    print("  name=%s" % jellyfin_item.get("name"))
    print("  path=%s" % jellyfin_item.get("path"))
else:
    print("  (none)")
print("== plan ==")
print("  fingerprint canonical string:")
for line in canonical.splitlines():
    print("    " + line)
print("  plan fingerprint: %s" % fingerprint)
command = ["sudo", "bash", os.path.join(os.environ["SCRIPT_DIR"], "media_remove.sh"), TITLE]
if movie_id:
    command += ["--id", str(movie_id)]
if FILE_ONLY:
    command.append("--file-only")
command += ["--apply", "--plan", fingerprint]
print("  apply command: " + shlex.join(command))

if not APPLY:
    print("  PLAN only — nothing written")
    raise SystemExit(0)

already = False
if FILE_ONLY and not movie.get("_resume") and not movie.get("hasFile") \
        and not movie.get("monitored") and not queue_rows and not torrents \
        and jellyfin_item is None and all(r.get("state") == "removed" for r in selected_rows):
    already = True
if not FILE_ONLY and movie.get("_resume") and not queue_rows and not torrents \
        and jellyfin_item is None \
        and all(r.get("state") == "removed" for r in selected_rows) \
        and exclusion_present(exclusions, movie):
    already = True
if already:
    print("already removed — all resolved end states agree; nothing written")
    raise SystemExit(0)

if GIVEN_FP and GIVEN_FP != fingerprint:
    raise RemoveError("plan fingerprint changed: expected %s, re-resolved %s; zero writes" %
                      (GIVEN_FP, fingerprint))

active_queue = {"downloading", "queued", "delay"}
active_torrents = {"downloading", "metadl", "forcedmetadl", "forceddl", "stalleddl",
                   "queueddl", "allocating", "checkingdl", "checkingresume", "moving"}
active = [str(q.get("id")) for q in queue_rows
          if str(q.get("status") or "").lower() in active_queue or
          str(q.get("trackedDownloadState") or "").lower() in active_queue]
active += [str(t.get("hash")) for t in torrents
           if str(t.get("state") or "").lower() in active_torrents]
if active:
    raise RemoveError("active download for this title (%s); stop/complete it before removal" %
                      ", ".join(active))

if not YES:
    if CONFIRM_TTY is None:
        raise RemoveError("interactive confirmation requires /dev/tty; "
                          "use BOTH --yes and --plan <fingerprint>; zero writes")
    try:
        prompt = "Type the literal word 'yes' to apply this exact plan: "
        os.write(CONFIRM_TTY.fileno(), prompt.encode("utf-8"))
        answer = CONFIRM_TTY.readline().rstrip("\r\n")
    except (OSError, UnicodeError, ValueError) as exc:
        raise RemoveError("could not read confirmation from /dev/tty: %s; zero writes" % exc)
    finally:
        CONFIRM_TTY.close()
    if answer != "yes":
        raise RemoveError("confirmation was not exactly 'yes'; zero writes")


def verify_queue_absent(queue_id):
    latest = rd_get("/api/v3/queue?page=1&pageSize=250&includeUnknownMovieItems=true&includeMovie=true")
    if any(str(q.get("id")) == str(queue_id)
           for q in queue_rows_for(latest, movie_id)):
        raise RemoveError("Radarr queue row %s is still present" % queue_id)


def apply_radarr():
    global movie
    if FILE_ONLY:
        current = radarr_movie(movie_id)
        if current is None:
            raise RemoveError("--file-only cannot continue: Radarr movie %s is absent" % movie_id)
        current_file = current.get("movieFile") if isinstance(current.get("movieFile"), dict) else {}
        file_id = current_file.get("id")
        if current.get("hasFile") or file_id:
            if not file_id:
                raise RemoveError("Radarr movieFile id disappeared before deletion")
            status, _ = rd_call("/api/v3/moviefile/%s" % file_id, "DELETE")
            if status not in (200, 202, 204, 404):
                raise RemoveError("DELETE moviefile/%s returned HTTP %s" % (file_id, status))
            print("  DELETE moviefile/%s -> HTTP %s" % (file_id, status))
        after = radarr_movie(movie_id)
        if after is None or after.get("hasFile") or isinstance(after.get("movieFile"), dict):
            raise RemoveError("Radarr movieFile read-back is still present")
        status, _ = rd_call("/api/v3/movie/editor", "PUT",
                            {"movieIds": [movie_id], "monitored": False})
        if status != 202:
            raise RemoveError("PUT movie/editor returned HTTP %s (want 202)" % status)
        after = radarr_movie(movie_id)
        if after is None or after.get("monitored") is not False or after.get("hasFile"):
            raise RemoveError("Radarr file-only read-back is not hasFile=false, monitored=false")
        print("  Radarr read-back: hasFile=false, monitored=false")
        return

    current = None if movie.get("_entry_absent") else radarr_movie(movie_id)
    if current is not None:
        status, _ = rd_call("/api/v3/movie/%s?deleteFiles=true&addImportExclusion=true" %
                            movie_id, "DELETE")
        if status not in (200, 202, 204, 404):
            raise RemoveError("DELETE movie/%s returned HTTP %s" % (movie_id, status))
        print("  DELETE movie/%s (files + import exclusion) -> HTTP %s" % (movie_id, status))
    if not movie.get("_entry_absent") and radarr_movie(movie_id) is not None:
        raise RemoveError("Radarr movie %s is still present after deletion" % movie_id)
    latest_exclusions = rd_get("/api/v3/importlist/exclusion")
    basis = current or movie
    if not exclusion_present(latest_exclusions, basis):
        raise RemoveError("Radarr movie is absent but its import exclusion is not present")
    print("  Radarr read-back: movie HTTP 404; import exclusion present")


def apply_assistant():
    if not selected_rows:
        print("  assistant rows: none to update")
        return
    con = sqlite3.connect(DB_PATH, timeout=30)
    try:
        con.execute("PRAGMA busy_timeout=30000")
        columns = {r[1] for r in con.execute("PRAGMA table_info(media_requests)")}
        if "removed_at" not in columns:
            # B3 adds the same nullable column in the daemon's migration. This
            # local, additive migration keeps an operator-only removal usable
            # before that daemon change is deployed; PLAN never executes it.
            con.execute("ALTER TABLE media_requests ADD COLUMN removed_at TEXT")
        stamp = now_iso()
        for row in selected_rows:
            con.execute(
                "UPDATE media_requests SET state='removed', announced_ready=1, "
                "last_notified_state='removed', removed_at=?, updated_at=? WHERE id=?",
                (stamp, stamp, row["id"]))
        con.commit()
    finally:
        con.close()
    check, _ = assistant_rows()
    by_id = {int(r["id"]): r for r in check}
    for row in selected_rows:
        got = by_id.get(int(row["id"]))
        if not got or got.get("state") != "removed" or got.get("announced_ready") != 1 \
                or got.get("last_notified_state") != "removed" or not got.get("removed_at"):
            raise RemoveError("assistant row %s did not read back as removed" % row["id"])
    print("  assistant read-back: %d row(s) state=removed, announced_ready=1" % len(selected_rows))


def print_remaining():
    print("== remaining state (best-effort read-back) ==")
    try:
        current = None if movie.get("_entry_absent") else radarr_movie(movie_id)
        if current is None:
            print("  Radarr: movie absent")
        else:
            print("  Radarr: id=%s hasFile=%s monitored=%s" %
                  (movie_id, current.get("hasFile"), current.get("monitored")))
    except Exception as exc:
        print("  Radarr: read-back unavailable: %s" % exc)
    try:
        remaining = {str(t.get("hash") or "").lower(): t for t in qbt.torrents()}
        for torrent_hash in torrent_hashes:
            if torrent_hash in remaining:
                t = remaining[torrent_hash]
                print("  qBittorrent: hash=%s state=%s name=%s" %
                      (torrent_hash, t.get("state"), t.get("name")))
            else:
                print("  qBittorrent: hash=%s absent" % torrent_hash)
    except Exception as exc:
        print("  qBittorrent: read-back unavailable: %s" % exc)
    try:
        item = jf_plan(resolved_title)
        print("  Jellyfin: %s" % (("id=%s still present" % item.get("id")) if item else "item absent"))
    except Exception as exc:
        print("  Jellyfin: read-back unavailable: %s" % exc)
    try:
        latest, _ = assistant_rows()
        states = {int(r["id"]): r.get("state") for r in latest}
        for row_id in row_ids:
            print("  assistant row %s: state=%s" % (row_id, states.get(row_id)))
    except Exception as exc:
        print("  assistant: read-back unavailable: %s" % exc)


try:
    print("== apply 1/5: Radarr queue ==")
    for q in queue_rows:
        status, _ = rd_call("/api/v3/queue/%s?removeFromClient=false&blocklist=false" %
                            q["id"], "DELETE")
        if status not in (200, 202, 204, 404):
            raise RemoveError("DELETE queue/%s returned HTTP %s" % (q["id"], status))
        verify_queue_absent(q["id"])
        print("  queue row %s absent on read-back (not blocklisted)" % q["id"])
    if not queue_rows:
        print("  no queue rows")

    print("== apply 2/5: qBittorrent ==")
    for torrent in torrents:
        torrent_hash = str(torrent["hash"])
        qbt.stop(torrent_hash)
        env = dict(os.environ)
        if qbt.password:
            env["QB_PASS"] = qbt.password  # child environment only, never argv/output
        result = subprocess.run(["bash", QBT_ADMIN, "--remove-torrent", torrent["name"], "--yes"],
                                capture_output=True, text=True, timeout=180, env=env)
        if result.stdout:
            print(result.stdout.rstrip())
        if result.returncode != 0:
            if result.stderr:
                print(result.stderr.rstrip(), file=sys.stderr)
            raise RemoveError("qbt_admin.sh failed for hash %s (exit %s)" %
                              (torrent_hash, result.returncode))
        remaining = {str(t.get("hash") or "").lower() for t in qbt.torrents()}
        if torrent_hash.lower() in remaining:
            raise RemoveError("qBittorrent torrent %s is still present" % torrent_hash)
        print("  torrent %s absent on read-back" % torrent_hash)
    if not torrents:
        print("  no matching torrents (already absent)")

    print("== apply 3/5: Radarr ==")
    apply_radarr()
    print("== apply 4/5: Jellyfin ==")
    if jellyfin_item:
        jf_apply(resolved_title)
    else:
        print("  no matching item (already absent)")
    print("== apply 5/5: assistant ==")
    apply_assistant()
except Exception as exc:
    print("ERROR: removal stopped: %s" % exc, file=sys.stderr)
    print("No direct file deletion was attempted. Re-plan, then re-run to resume safely.",
          file=sys.stderr)
    print_remaining()
    raise SystemExit(1)

print("removed complete — every step read back in its planned end state")
PY
