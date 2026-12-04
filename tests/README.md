# Offline test suites

These tests need **no VM, no containers and no network**. Each one extracts the
Python (or shell) logic out of the helper it covers, points a mock HTTP server
at it, and asserts the behaviour that was learned the hard way on the live
stack. Run them before changing a helper:

```bash
python3 tests/test_bz.py            # bazarr_policy.sh  — profile writes
python3 tests/test_jf.py            # jellyfin_admin.sh — scan / server name
python3 tests/test_rd.py            # qbt_admin.sh      — Radarr category field
python3 tests/test_qbt.py           # qbt_admin.sh      — category path mode (fix 69)
python3 tests/test_qbt_pw.py        # qbt_admin.sh      — --set-password (fix 71)
python3 tests/test_library_status.py # library_status.sh — verdicts + fixes
python3 tests/test_media_research.py # phase5_apply.sh — media-research (fix 93)
python3 tests/test_media_rename.py   # phase5_apply.sh — media-rename (D2b PascalCase)
python3 tests/test_media_remove.py   # media_remove.sh  — removal end states (backlog §2)
python3 tests/test_prowlarr_admin.py # prowlarr_admin.sh — plan/apply/read-back (backlog §3)
```

| Test | What it proves |
| --- | --- |
| `test_bz.py` | Bazarr 1.5.6's profiles API is read-only; the write goes through `POST /api/system/settings` as a form field carrying the **complete** profile list (a profile missing from it is deleted). `cutoff` is an item id. A second profile must survive. |
| `test_jf.py` | The Jellyfin helper probes `192.168.122.10:8096` then loopback, exits 2/5/7 without tracebacks, and observes `Running -> Idle` on a scan. |
| `test_rd.py` | Radarr's qBittorrent category field is `movieCategory`: an unknown `category` name is accepted (202) and silently dropped, so the read-back is what must decide success. |
| `test_qbt.py` | A category `savePath` is **not** used for a *arr add unless `use_category_paths_in_manual_mode` is on (qBt default off, and Radarr sends no `savepath`/`autoTMM`). Covers the check/verify branches, an empty category path, and the idempotent already-on case (fix 69). |
| `test_qbt_pw.py` | `--set-password` must be one atomic repair. Fake qBittorrent (session cookie, ban switch, a setPreferences that can be rejected **or silently ignored**) and fake Radarr (save-time client test, `testall` that checks the stored password). Proves the new value with a **fresh** login, that nothing changes when the current password is wrong, and every exit code 4/5/6/7/8/9/10 (fix 71). Also covers `--import-downloads` → `DownloadedMoviesScan`. |
| `test_library_status.py` | Every verdict branch (YES / PARTLY / STUCK / downloading / NO / unknown title), the download-client host warning, password injection (without echoing it), that `--retry` selects only parked rows, and that a run with a write flag reports `ACTION TAKEN` from the pre-action snapshot instead of repeating `STUCK` (fix 68). |
| `test_media_rename.py` | The PascalCase renamer (D2b), extracted from `phase5_apply.sh` by content marker and run against a fake Radarr with temp movie folders. PLAN (default) renames nothing and sends only GET. APPLY renames folder, video and sidecars and updates the movie path and moviefile path + relativePath with a read-back; the map is 0600 in a 0700 dir and hardlinks survive. A rejected moviefile PUT (404/405) falls back to RescanMovie, accepted only with a correct read-back: `hasFile=false` or a wrong relativePath FAILS and rolls the disk back. A failed movie PUT rolls back before any moviefile call; a failed path restore is loud (`radarr=restore_failed`). A collision keeps the lowest id clean. `hasFile=false` films are untouched, a second apply is a no-op, and a missing file or existing target refuses with no writes. The API key appears in no output. The rescan path is a hard check: a correct path with a wrong relativePath fails (0 XFAIL). |
| `test_media_remove.py` | `media_remove.sh` end states, run for real against mock Radarr/qBittorrent/Jellyfin and a temp assistant DB (real `media_assistant.py` schema and `mark_ready`). Default whole-entry delete: Radarr 404 with an import exclusion, torrent and Jellyfin item gone, row `removed` with `announced_ready=1`, and no re-announce. `--file-only`: entry kept with `hasFile=false`, `monitored=false`, no movieFile. Plan mode makes only GET/HEAD calls and writes nothing. Ambiguous title, changed fingerprint, missing `--yes` and an active download refuse with zero writes. A failed Jellyfin step exits 1 with residue reported, and a re-run from a fresh plan completes. An absent torrent is noted, not fatal. Static check: no bare `rm` (backlog §2). |
| `test_prowlarr_admin.py` | `prowlarr_admin.sh` run as-is against a mock Prowlarr API, with `id` and `ssh` shims on PATH (no sudo, no VM). `--status` and `--candidates` are read-only, and candidates exclude private and FlareSolverr-flagged definitions. `--test` posts only to the test endpoint and never saves. `--add` without `--apply` makes zero writes. `--apply` does one POST with appProfileId 1, priority 25 and enable true, a 0600 backup before it, a read-back, then `ApplicationIndexerSync`. A read-back mismatch or a vanished indexer exits 3 and names the id for rollback. The API key is a sentinel that appears in no output. Non-root refuses. Two known bugs are pinned as XFAIL: a failed test exits 5, not 4, and a name-only mismatch passes. |
| `test_media_research.py` | The nightly `media-research` re-search (fix 93): only `hasFile=false AND monitored=true` titles reach one `MoviesSearch` command with the exact sorted ids (never `MissingMoviesSearch`; the two unmonitored deleted films and any file-owning movie are excluded); zero missing posts nothing; a Radarr 500 or unreachable Radarr exits non-zero and leaves the state byte-identical; a missing/empty `<ApiKey>` sends no request; `landed`/`still` come from the previous state; the API key appears in no stdout, stderr, log or state; log and state are 0600, the state dir 0700. |

`test_library_status.py` locates each embedded block by a **content marker**, not
by position, so reordering the script does not break the suite.

## What is *not* here

- No live-stack tests: they need root, the deploy key and the VM. Those are the
  guardrail suites (`phase*_guardrail_test.sh`), which fail closed and are run
  against the installed copies.
- No network calls and no real credentials. Mock servers bind `127.0.0.1` on an
  ephemeral port.
