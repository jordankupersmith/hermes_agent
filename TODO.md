# TODO — SystemBuild

Backlog of record. The operator runbook stays `phase5_manual_steps.md`; this file
only tracks *what is left*, so nothing depends on a chat scrollback.

> **Handing this build to someone else (or to another AI agent)?** Read
> `PROJECT_MEMORY.md` **§2a "Version-pairing invariant"** first. If a TV/console
> app shows the library but fails every play request, check
> `jellyfin/<server pin>` against the client's compile line
> (`Dashboard → Devices`) *before* touching codecs, transcoding, discovery or
> firewall rules — that mismatch is silent in the server log.

Last updated: **2026-11-18**.

---

## P1 — media stack, first-run (open now)

Details: manual **Step 10** (10a–10i).

- [x] **Apply fix 58 — DONE 2026-11-18 16:31Z** (`apply VERIFY_FAILS=0`,
      `diag VERIFY_FAILS=0`): backup `jellyfin-backup-20261118T163106Z-pre-10.10.6.tar.gz`
      (14M), stepped `10.10.7 → 12.4`, V6 `12.4 image` + `12.4.0`, S5 `12.4.0`.
- [x] **After the 12.4 upgrade (manual 10h):** scan run 2026-11-24 (`jellyfin_admin.sh --scan` → HTTP 204, state Idle), TV playback confirmed on 12.1.wgt, `.wgt` version recorded.
- [x] **Rename the server** — done: `ServerName` = "Family Media" (diag S5).
- [x] **Re-check Jellyseerr on 12.4:** works (user-confirmed 2026-11-24).
- [x] **Family-facing (10e):** done — CA import, Jellyfin users, Jellyseerr user import + permissions, TV + Music libraries, TV playback on 12.1.wgt verified.

- [x] **Finish Prowlarr → Radarr sync.** Done 2026-11-24 (inferred from the three
      successful grabs through Radarr; indexer count not separately verified, but
      search + download worked for all three films).
      application test, cannot connect to Radarr. Connection refused
      (localhost:7878)` → the *Radarr Server* field still holds the pre-filled
      default. Set Prowlarr Server `http://prowlarr:9696`, Radarr Server
      `http://radarr:7878`, Radarr API key, Sync Level `Full Sync` → Test → Save.
      Expect: `api/v1/applications` shows `"implementation":"Radarr"` +
      `"syncLevel":"fullSync"`, and Radarr's indexer count becomes `1` (YTS).
- [x] **qBittorrent WebUI password** permanently set (10b) — diag S9 PASSes the
      600 root-only store; apply recreates the container but the password lives
      in the config, so it survives.
      credentials in Radarr's download client.
      **Scripted (fix 71, 2026-11-20):** `sudo bash qbt_admin.sh --set-password`
      — one atomic run (set + fresh-login proof + 600 root-only store + Radarr
      PUT + ban-clearing restart + `testall`). Needed because qBittorrent's
      temporary password is **regenerated on every container start**, so each
      apply re-created the "Authentication Failure" incident.
- [x] **qBt category** `radarr` → `/data/torrents/movies` **and** the manual-mode
      path switch (10c). On-disk gate passed 2026-11-24: `savePath=/data/torrents/movies`,
      `UseCategoryPathsInManualMode=true` on disk. Functional proof (next grab lands
      in `/data/torrents/movies/`) is still pending — that's the passive first-real-grab
      test.
      path switch (10c).
      **Confirmed 2026-11-19:** the category exists but its `savePath` is
      **empty**, and Radarr already tags the torrent `cat=radarr` — so the name
      is right and the path falls back to the default `/data/torrents`.
      Looking under `torrents/movies/` therefore finds nothing and the 41 GiB
      looks like a leak. `createCategory` returns 409 for an existing name and
      does not change the path; the helper falls back to `editCategory`.
      Scripted: `sudo bash qbt_admin.sh --create-category radarr /data/torrents/movies`
      then `sudo bash qbt_admin.sh --set-radarr-category radarr` (manual 10j).
      **Done 2026-11-19:** category `savePath` = `/data/torrents/movies`
      (`createCategory` 409 → `editCategory` 200). Radarr's client field is
      **`movieCategory`**, not `category` — writing `category` returns HTTP 202
      and is silently ignored (verified against a schema-faithful mock).
      **Still open (fix 69, 2026-11-20):** the path is not used at all until
      `Session\UseCategoryPathsInManualMode` is on — Radarr's add is manual-mode
      (category only, no `savepath`/`autoTMM`), and the switch defaults off, so
      the torrent still landed in `/data/torrents`. Run
      `sudo bash qbt_admin.sh --fix-category-paths` (live, no restart) and
      confirm the next grab's `save_path`.
      **fix 70/72:** it was never applied — the key was written to a
      `qBittorrent.conf` **outside** the `qBittorrent/` subdirectory, which the
      app never reads (fix 72). `phase5_apply.sh` now writes it to
      `/data/config/qbittorrent/qBittorrent/qBittorrent.conf` while qBt is
      stopped and retires the ignored duplicate; `phase5_diag.sh` S3 fails if
      the key is absent/`false` or the duplicate exists. Gate: after an apply,
      `qbt_admin.sh --status` must show the real path and
      `on disk: UseCategoryPathsInManualMode=true`.
- [ ] **`Session\Interface=tun0` is now live on this VM too — verify it can't
      bite.** The fix-72 migration carried `Session\Interface(+Name)=tun0` from
      the retired duplicate into the real conf, so after the 11:1x restart the
      app-level bind is in effect (diag S3 now PASSes it). It is correct while
      gluetun's netns uses `tun0` for both OpenVPN and WireGuard, but a name
      change would leave qBittorrent bound to nothing (`--status` would show
      `disconnected`). Either pin it deliberately with a startup check that the
      interface exists in the netns, or drop it and rely on the netns alone
      (which is the actual boundary). Do not remove it while the client is mid
      download.
- [x] **Both titles imported (2026-11-20 10:33Z / later).** *The Breakfast Club*
      `hasFile True`, `downloadFolderImported 10:33Z`, Jellyfin sees it as 97 min;
      *Ferris Bueller's Day Off* at 100% and importing. Verdict **YES**.
- [x] **Reclaim the pre-remux copies (done — 2026-11-24).** `/data` is 46 G used / 38 G free,
      matching the library-only size (~45 G for the three remuxes + config), so the
      duplicated torrent inodes are gone. `qbt_admin.sh --remove-torrent` is still
      the correct tool if a future reclaim is needed; `--status` confirms it.
- [ ] **Subtitle policy reversed (fix 78) — new titles keep their Spanish subs.**
      Owner decision 2026-11-20: embedded `spa`/`es`/`es-XX` subtitle tracks are
      KEPT (a possibly-Castilian track beats none); every other language is still
      dropped, and Bazarr's es-LA `.srt` stays the preferred file. The normalizer,
      its verify gate, diag S11, AGENTS.md Rule 2b, manual 10i and G21 were all
      re-pinned. **The three existing films stay at 0 embedded subtitles** (owner:
      do not redownload) — Bazarr covers them, which is exactly why the fix-77
      check matters. Next real import is the first proof the new rule runs.
- [x] **Reversed subtitle rule installed** (apply + diag `VERIFY_FAILS=0`,
      17:57Z) — `subs:2->0` in the log is now the *old* entries only; the next
      import is the first proof the normalizer keeps `spa`.
- [x] **All three films have a Spanish subtitle on disk** (2026-11-20 19:49Z):
      Ferris `.es-MX.srt` + `.es.srt`; Breakfast Club the same pair after
      `--search` (the first attempt wrote nothing — transient provider miss);
      Project Hail Mary `.es-MX.hi.srt` (row 3, cutoff satisfied).
- [x] **Jellyfin indexing verified — and it exposed a naming bug (fix 83).**
      `--subs` reports `.es.srt` as `spa Spanish`, `.es-MX.srt` as
      `? Indefinido`, and `.es-MX.hi.srt` as **`hin Hindi`**: Jellyfin resolves
      the rightmost filename token as a culture, and the HI repair only fires
      when the token to its left is a real culture (`es`, not `es-MX`).
- [x] **3-row profile applied** (`ea, es, es.hi`, cutoff on `es.hi`).
- [x] **PHM's LatAm-HI file removed** (Jellyfin read it as Hindi).
- [x] **PHM recompute (fix 84)** — `--rescan` now syncs, scans and recomputes.
- [x] **Root cause found (fix 85): Bazarr trusted Radarr's import-time language list.**
      Bazarr's `audio_language` came from `movieFile.languages`, which still
      named Spanish/French/German/... after the normalizer left one English
      track, and `audio_exclude=True` then dropped every Spanish row — so
      `missing_subtitles` was `[]` and the search job exited in 0.13 s.
      **Done 2026-11-21:** `--fix-audio-source` live (`parse_embedded_audio_track=True`),
      PHM's list rebuilt to `ea, es, es.hi`, and the search then downloaded one.
- [x] **PHM's subtitle is plain Castilian, mislabelled `.hi` (fix 86).** The
      text has 1 HI-regex hit in 2445 cues (the year in the title card), so
      Bazarr named it `.es.hi.srt` and Jellyfin showed *HI Spanish*.
      **Done 2026-11-21:** renamed to `.es.srt`, `--rescan 1`, `--scan`, `--subs`
      → `spa external Spanish`, no `HI`, no `hin`. All three films now carry a
      plain non-HI Spanish track.
- [ ] **`missing: ea, es.hi` is expected on all three films, not a fault.**
      The `es.hi` row is the last resort and the providers have no HI match for
      these releases; the `ea` row can never be matched at all
      (`Subliminal` filters on `language.basename`, `spl` vs `es-MX`, fix 86), so
      it stays missing until a Castilian search happens to return an MX-tagged
      file — which is how Ferris/Breakfast got theirs. Bazarr retries both every
      6 h harmlessly. **Do not delete the `ea` row** to silence it: it is what
      ranks a `.es-MX.srt` as *best*, and dropping rows risks the LatAm sidecar
      being treated as unwanted.
- [ ] **Re-install + diag to verify fix 79 live**: `phase5_step1_install.sh`
      then `phase5_diag.sh`; S11 must print audio/subs **and languages** for the
      newest file with no `audio=?`.
- [ ] **`check_normalize.sh` does not yet print subtitle languages.** It reports
      audio/subs counts, which under fix 78 can read `subs:2` without saying
      whether both are `spa` (diag S11 does check languages). Low priority; add
      if a title with mixed-language subs shows up.
- [ ] **Install the reversed rule into media-vm.** The scripts live in the repo
      and the *units* come from `phase5_apply.sh`; the normalizer binary itself is
      rewritten by an apply:
      `sudo bash phase5_step1_install.sh` then
      `sudo bash /usr/local/sbin/phase5/phase5_apply.sh` (VERIFY_FAILS=0), then
      `sudo bash /usr/local/sbin/phase5/phase5_diag.sh` (S11 now reports subtitle
      languages).
- [ ] **Confirm the normalizer handled both new titles.** The library file is
      still exactly the torrent's size (6.68 GiB) and its mtime is 11 min after
      the import, which is consistent with a remux that had nothing to drop (a
      release already carrying 1 audio + 0 subs is copied, not shrunk). That is
      a *guess* until `sudo bash check_normalize.sh` (now: newest file by
      default, with inode/link count) shows `audio 1 subs 0` **and** a
      `done:`/`remux:` line for each title in the log.
- [ ] **Let both titles finish, then prove the hardlink (2026-11-20 11:3xZ).**
      The stall diagnosis came back clean: `connection_status=connected`,
      ~1.3 MiB/s combined, 27 seeds, DHT 226 — the earlier `stalledDL` was swarm
      timing, not the stack, and the live `Session\Interface=tun0` pin is not
      hurting (this is the check that had to be made before trusting it).
      *The Breakfast Club* ~20 min, *Ferris Bueller's Day Off* ~2 h 20 min.
      **Both are in Radarr's queue again** (`downloading / downloading`), i.e. the
      credential repair let Radarr re-adopt them — so Radarr imports both by
      itself and `--import-downloads` is NOT needed (fix 75 makes it refuse while
      a download is tracked). After each import: the normalizer rewrites the file
      (new inode), then Jellyfin scan, then `library_status.sh <title>` = YES.
      Hardlink proof *before* the normalizer runs: same inode, `n=2`.
- [ ] **End-to-end request** + hardlink proof (`n=2`, same inode) (10d).
- [ ] **Family-facing** (10e): CA import, Jellyfin users, Jellyseerr user import
      + permissions (Request on / Auto-Approve off), Application URL
      `https://192.168.1.133:8443`, Jellyfin server name, TV + Music libraries.
- [x] **§5 peer-health check** (`phase5_fix52_plan.md`): AirVPN test-open **green** on
      port 37686 (2026-11-26), qBt `Connected` (not `Firewalled`), DHT 300 nodes,
      listening port 37686, UPnP/NAT-PMP off, category path on disk. Established-peer
      proof remains passive (next real download). Closed.
- [x] **Add more torrent trackers (indexer coverage).** **Done 2026-12-04 (item 3; offline green, Knaben live).**
      `prowlarr_admin.sh` (root, plan by default) added **Knaben** (Prowlarr id 3,
      `https://knaben.org/`, enabled); ApplicationIndexerSync done; Radarr now sees
      3 indexers (The Pirate Bay, YTS, Knaben). Torrent9 tested green, not added
      (owner: `prowlarr_admin.sh --add torrent9 --apply`). Findings: Prowlarr 1.32.2
      has **no** Spanish definitions (MejorTorrent, DonTorrent, EliteTorrent,
      DivxTotal); arthouse trackers need **owner accounts** (RuTracker, CinemaZ,
      Secret Cinema, Cinematik, Karagarga, PTP); FlareSolverr **deferred** (P2).
      Gates: `tests/test_prowlarr_admin.py` 95 checks, 0 XFAIL. Manual 10a.2.
      Original scope note retained:
      Prowlarr currently feeds Radarr/Sonarr from only two public indexers:
      The Pirate Bay and YTS. A brand-new 2026 Spanish title
      (*LA BOLA NEGRA*, TMDb 1422041) returned **0 releases** from that pair,
      at the first interactive search. That is a snapshot, not a verdict: the same
       title appeared on YTS the next day and was grabbed automatically at
       2026-12-03T18:37Z (see fix 92 below). Coverage is still only The Pirate Bay
       and YTS, so a new title may still need another indexer.
      Add additional indexers in Prowlarr and confirm Radarr's interactive
      search (`/api/v3/release?movieId=<id>`) starts returning non-rejected
      candidates. Keep the VPN kill-switch and LAN isolation unchanged:
      indexers are reached from Prowlarr inside `media-vm`, never by exposing
      a new port.
- [x] **Daily 04:00 UTC re-search for missing movies, with a Telegram notice when one lands.**
      Today a movie that returns 0 releases (e.g. *LA BOLA NEGRA* 2026) is only
      retried by hand: the assistant expires it after 48 h and stops looking, so a
      title that appears on an indexer a week later is never picked up. Add a
      `systemd` timer pair (repo convention is `.timer` + `.service` installed by
      `phase5_apply.sh`, not `cron` — same shape as `media-normalize.timer`, with
      `Persistent=true` so a missed 04:00 runs after boot, and `flock` so runs
      cannot overlap) that at **04:00 UTC** asks Radarr to search everything still
      missing a file: `/api/v3/movie` filtered to `hasFile=false` and
      `monitored=true`, then prefer Radarr's single `MissingMoviesSearch` command
      over N per-movie `MoviesSearch` calls.
      The notification half already exists: fix 92B reconciles an `expired` request
      to `ready` — and sends "Lista para ver" — as soon as Radarr reports `hasFile`.
      So the timer only has to kick the search; the assistant turns the landing into
      the Telegram message. Decide how to handle movies added straight into Radarr
      (no `media_requests` row, so no chat to notify): skip them or report to the
      operator chat — do not silently invent a recipient.
      Constraints: one miss per title per day (never hammer indexers), log every
      attempt with the count searched/found, expose no new port, and add a diag or
      guardrail assertion that the timer is enabled, `Persistent=true`, and scheduled
      for `04:00`. Send the notice only when a file is actually downloaded — not when
      a release is merely queued.
      Evidence it is needed: the exact case already happened. *LA BOLA NEGRA* had 0
      releases on 2026-12-02 and was on YTS about 19 h later, on 2026-12-03, where
      Radarr found it with no human action.
      **Done 2026-12-04 — fix 93 (built; offline tests green; live apply/diag pending the owner).**
      `media-research` (stdlib Python, in `media-vm`) runs from `media-research.timer`
      at 04:00 UTC (`Persistent=true`, `flock`). It lists `/api/v3/movie`, keeps only
      `hasFile=false` and `monitored=true`, and issues ONE `MoviesSearch` with the exact
      sorted ids (D1: not `MissingMoviesSearch`). Radarr-only titles are logged only (D2):
      no Telegram notice and no bot token copied into the VM; the fix-92B reconciler still
      announces `media_requests` rows. The API key is read at runtime from Radarr's
      `config.xml`, never stored. State in `/var/lib/media-research/state.json` gives
      `landed`/`still` counts per run. Gates: `tests/test_media_research.py` (57 checks),
      guardrail G40 (22 mutations), `phase5_diag.sh` S11 timer checks.
- [x] **A supported deletion path, so removing a title cannot leave the stack lying to itself.**
      **Done 2026-12-04 — built (offline green; live apply/diag pending the owner).**
      `media_remove.sh` (root-only, plan by default) resolves exactly one Radarr movie
      (`--id` disambiguates) and prints a sha256 plan fingerprint. `--apply` needs a literal
      `yes` at /dev/tty, or `--yes` AND `--plan <fingerprint>`; a changed fingerprint refuses
      with zero writes. D6 default deletes the whole Radarr entry with files + import
      exclusion; `--file-only` deletes the file and unmonitors. Apply order: Radarr queue ->
      qBittorrent torrent with files -> Radarr delete -> Jellyfin item (`jellyfin_admin.sh
      --remove-item`) -> assistant row `removed` (terminal). D3: `/remove` in Telegram only
      relays the operator commands; no sudo in the assistant. Gates:
      `tests/test_media_remove.py` (111 checks), `tests/test_media_assistant.py` (107),
      guardrail G15 (22 mutations).
      Owner request 2026-12-03, after deleting *Ferris Bueller's Day Off* (Radarr
      id 2) and *The Breakfast Club* (id 3) by hand to free space: the files went
      away, Radarr logged `movieFileDeleted` and reported `hasFile=false` but left
      both `monitored=true`, Jellyfin kept stale entries until a scan, the assistant
      still had no idea, and the planned daily 04:00 search would have quietly
      re-downloaded both. The manual repair was a single
      `PUT /api/v3/movie/editor {"movieIds":[2,3],"monitored":false}` (202, then a
      read-back) — one API call plus a mental note, which is exactly the kind of
      state drift a script should own.
      Add `media_remove.sh "<title>"`, plan by default and `--apply` to write:
      resolve the Radarr/Sonarr id, print what will change (size on disk,
      monitored/hasFile, matching qBittorrent torrent, assistant `media_requests`
      row, Jellyfin item), then on apply — stop and delete the torrent with its
      files, delete the movie file through Radarr (`DELETE /api/v3/moviefile/<id>`)
      or the whole entry (`DELETE /api/v3/movie/<id>?deleteFiles=true&
      addImportExclusion=true`, so lists and a future search cannot re-add it),
      unmonitor when only the file goes, remove or hide the Jellyfin item, and mark
      the assistant row so a `ready` request is not re-announced and a reconciler
      cannot flip it back.
      Expose it to Hermes as one tool with an explicit confirmation step: a cheap
      model may *propose* a deletion by printing the plan, but the write happens
      only on an operator `--apply`/yes, and the script — never the model — resolves
      and prints the ids it matched.
      Pin the end state in the script's own offline suite rather than in diag: a
      file-only delete must leave `monitored=false`, a full delete must leave no
      movie entry plus an import exclusion, and a torrent must be gone. A diag rule
      "hasFile=false implies monitored=false" would be wrong — a legitimately wanted
      movie is exactly that state while it waits.
      Deletion must never be a bare `rm`: that is what produced this item.
- [x] **Store all media files in camelCase with no spaces (naming policy).**
      DONE 2026-12-04 (item 4): Radarr cannot strip spaces natively
      (`{Movie CleanTitle}` keeps them), so the owner chose a post-processing
      renamer, `media-rename`, instead of Radarr naming. Live migration of the
      5 films is done (no library path has a space; Radarr, Bazarr sidecars and
      Jellyfin updated; normalizer did not re-remux). Host `phase5_apply.sh` and
      `phase5_diag.sh` are pending the owner.
      Owner request 2026-12-02: library files and folders should use camelCase
      with no spaces instead of today's `Title Case (Year)` + ` Bluray-1080p`
      form (e.g. `Broken Flowers (2005)/Broken Flowers (2005) Bluray-1080p.mp4`).
      This is a policy change, not a rename: every component that constructs or
      parses a library path has to agree, or titles silently stop resolving.
      Surfaces that must change together:
      - Radarr `MovieFolderFormat` / `MovieFileFormat` (and the Sonarr equivalents);
      - the `media-normalize` unit pair, which writes the final path itself and
        would otherwise undo the convention on the next rewrite;
      - Bazarr's external Latin-American-Spanish sidecar naming (it follows the
        video filename);
      - every script that matches the current shape — `library_status.sh`,
        `phase5_diag.sh` S11 newest-file checks, and the normalizer's own verify
        and `skip(...)` reason strings;
      - Jellyfin's library paths, which need a full rescan after a move.
      Decide the exact scheme before touching files (e.g. how year, quality and
      release group are encoded without spaces — `brokenFlowers2005` vs
      `brokenFlowers.2005.1080p`), because it is not reversible once titles are
      renamed and re-imported. Add a `camelCase` assertion to the diag/guardrail
      in the same change so the old shape cannot creep back.

## P2 — FlareSolverr (deferred by choice, apply-tracked)

Added 2026-11-18. **Why:** EZTV (and most other Cloudflare-fronted Prowlarr
definitions) fail with `blocked by CloudFlare Protection`. YTS works without it,
so nothing is currently blocked — this is coverage, not a fix.

- [ ] Add a pinned `flaresolverr` service to `phase5_compose.yaml`.
- [ ] **No published port**: Prowlarr reaches it as `http://flaresolverr:8191`
      over the compose network. (If a debug port is ever published it must bind
      `192.168.122.10:8191`, gain a `ufw` row and the `DOCKER-USER` inbound
      guard, and be added to the guardrail's port list — more moving parts for
      no benefit.)
- [ ] Image pinned to an explicit release tag (never `:latest`), recorded in the
      compose header's image-pin line and added as a 10th entry in guardrail
      **G2** (mutation-test: drop the pin → must fail).
- [ ] Compose / apply / diag / guardrail edited **together**; every `.sh` passes
      `bash -n`; guardrail `VERIFY_FAILS=0`; new assertions mutation-tested.
- [ ] Re-run apply (does not need the `vpn` profile — FlareSolverr is clearnet).
- [ ] Prowlarr side: *Settings → Indexers → Indexer Proxies → + → FlareSolverr*
      (`http://flaresolverr:8191`), then tag the EZTV definition with that proxy
      and re-Test.
- [ ] Docs: manual 10a.2 (drop the "stack does not run FlareSolverr" note),
      `PROJECT_MEMORY.md` fix entry.
- [ ] Not a `docker run` side-car: it would be invisible to the next apply and
      fail the canonical-copy discipline.

## P2 — library policy: TV-compatible releases (added 2026-11-18)

**Why:** the first imported film (`Project Hail Mary (2026) Remux-1080p.mkv`,
43 GB) carries **1 video + 11 audio + 36 SubRip subtitle tracks + cover art**.
It plays in the browser (server-side software transcode, ~1.9× realtime). The
Tizen app also failed on it, but the *cause* of that failure turned out to be a
**client/server version mismatch** (fix 58), not the file: the sideloaded client
is `Jellyfin for Tizen 0.1.0 … with Jellyfin-12.z` while the server was pinned
to `10.10.6`. The policy below is still worth doing — it keeps the household on
files that direct-play and stops a 43 GB remux from pinning a CPU core per
stream — but it is no longer the blocker.

- [ ] **Preferred shape for household media:** 1080p **H.264 High** + **AC3 5.1**
      (or AAC 5.1), **one** audio track, **at most two** subtitle tracks
      (English + English SDH). MP4 or MKV. That combination direct-plays on
      Tizen/webOS/Android TV, so no HLS/fMP4 transcode is involved at all.
- [ ] **Reject** in Radarr's quality profile: `Remux`, `Bluray-2160p`, and
      anything tagged multi-audio/multi-sub (`MULTi`, `DUAL`, 10+ languages).
      Prefer `WEBDL-1080p` / `Bluray-1080p` with a sane size cap.
- [x] **Proof test before re-adding this title (ran 2026-11-18):** cut a 2-minute
      clip and remuxed to MP4 (`make_playback_test.sh`: `-map 0:0 -map 0:2 -c copy -map_metadata -1`,
      H.264 + English AC3 5.1, faststart). **Result:** visible on both Mac and TV;
      **plays on Mac, fails with the same playback error on the Tizen TV**. This
      proves the blocker was **not** the 43 GB remux — see the fix-58 root cause
      below (client built for jellyfin-web 12.z, server pinned to 10.10.6).
      (Keep the library policy anyway for sane storage and transcode load.)
- [ ] **Subtitles: the 43 GB remux costs ~10 min on first use.** With
      `EnableSubtitleExtraction=true` (Jellyfin default, and correct), the first
      request for *any* embedded track makes ffmpeg demux the **whole** file and
      write an `.srt` into `/config/data/subtitles/`; the TV blocks on that
      request. Confirmed on the TV 2026-11-18 (playback OK, ~10 min for subs).
      Once a track is cached the same track is instant — but the 12.4 upgrade +
      library scan cold-started the cache, and each *different* track costs
      another full pass. Two cheap mitigations: (a) keep two external
      `Movie (2026).en.srt` / `Movie (2026).en.sdh.srt` files next to the media
      (served as plain text, no demux pass, survives rescans); (b) slim the file
      so fewer tracks exist to extract. The library policy above is the durable
      fix. Do **not** set `EnableSubtitleExtraction=false` — that forces burn-in
      transcodes.
- [x] **Slimming is now automatic (fix 59).** A `media-normalize` timer +
      path unit in `media-vm` rewrites every title to one original-language
      audio track (never TrueHD/Atmos — re-encoded to AC3 5.1) and zero
      embedded subtitles. **For the existing film:** the gate is
      `1.05 × size + 256 MiB` (~42.4 GiB) and `/data` has ~43.2 GiB, so it fits
      (~0.8 GiB spare) and will run on the next sweep. The first sweep refused
      it under the old 1.1× gate (1 GiB short). Pause with
      `sudo systemctl stop media-normalize.timer` if you want to pick the time.
      **Result size: ~32 GB, not ~12 GB** — the video stream is copied.
- [x] **Install + apply fix 61 (2026-11-18), then let the film remux once —
      DONE 2026-11-18 22:59Z.** `apply`/`diag VERIFY_FAILS=0`, then a manual
      `systemctl start media-normalize.service` produced
      `done: … (audio:1 subs:0 video:1 dur:9391s->9391s)` in 3 m 53 s and a
      **32 GB** file (was 41 GB) with `audio 1 / subtitle 0 / video 1`.
      The bug it replaced: the first live sweep logged
      `fail(verify … dur=9654->9391): kept original` on a **correct** remux —
      `format=duration` is the container's longest stream, and this title
      carries a `02:40:54` German dub plus an mjpeg cover-art still next to the
      `02:36:31` film. The same code mapped `0:v:0`, which would have written
      the cover art as the "movie" and still passed the `1 video` check.
- [x] **fix 89 — normalizer packet-count/format duration fallback for MKVs with
      no per-stream duration.** *Natural Born Killers (1994)* logged
      `skip(no duration)` on **every** sweep: its HEVC stream reports
      `duration=N/A` / `nb_frames=N/A` (the container says 7315.875 s), and the
      fix-61 probe only knew the stream duration and the MKV `DURATION` tag.
      `probe_vdur` now falls back to **packet counting**
      (`nb_read_packets ÷ frame rate`, taken from the film by absolute index so
      a cover-art still cannot be counted instead) and only then to the
      container duration; the ±5 s verify gate is untouched. Offline suite
      `tests/test_norm_vdur.py`, guardrail **G39** + the **G24** re-pin.
- [x] **fix 89 verified live (2026-12-02)** — *Natural Born Killers (1994) Bluray-1080p Proper.mkv*
      (video stream `duration=N/A`, container `duration=7315.875`) was finally remuxed by the packet-count fallback:
      `remux: … (orig_lang=eng audio=eac3 copy=1 audio_tracks:2->1 subs:21->1 es; dropped=20 uncarryable=0)` and
      `done: … (audio:1 subs:1 video:1 dur:7315s->7315s)`. `phase5_diag.sh` S11 now PASSes on the newest file.
- [x] **fix 90 — S11 double-zero counter bug (2026-12-02).** `phase7_diag.sh` printed `[: 0\n0: integer expected`
      on the live run: `X="$(grep -c … || echo 0)"` — grep already prints `0` and exits 1, so the fallback appended a second `0`.
      Fixed with `| head -n1 || true`. The same defect class at 9 `curl -w '%{http_code}' … || echo 000` sites was a
      **latent false PASS** (`"000000" != "000"` reported an unreachable service as reachable); fixed too, with
      `C="${C:-000}"` on the mediabot reachability probe. Guardrail **G13** (`S11 counters are double-zero-safe`) prevents
      reintroduction; mutation-tested (both `[FAIL]` branches observed, restore verified byte-identical by sha256).
      **Still open:** the working-tree fix needs `sudo bash phase7_step1_install.sh` before the installed
      `/usr/local/sbin/phase7/phase7_diag.sh` carries it; until then the cosmetic S11 error may still print.
- [x] **Reclaim the hardlinked original (~41 GiB) — DONE 2026-11-19.**
      Removed the film's torrent **with data** (`c517e636…`): `/data` went from
      72 G used / 13 G free to **32 G used / 53 G free (38%)**, and the library
      remux was left untouched (`nlink=1`, `check_normalize.sh` still reports
      audio 1 / subtitle 0 / video 1).
- [x] **Decide the es-LA policy for the existing film — DECIDED 2026-11-19.**
      `…es-MX.hi.srt` (117 KB, Latin American, hearing-impaired) is accepted
      because the profile now carries HI fallback rows; `missing` went from
      `['ea']` to `[]` once the cutoff included them (see the policy item).
- [x] **Bazarr pin bumped 1.5.1 -> 1.5.6 (fix 60)** — OpenSubtitles.com rejects
      any Bazarr below 1.5.4 with HTTP 426, so the provider was throttled on
      every search. Apply V6 + diag S4 now assert the running image.
      **Verified live 2026-11-18:** last 426 at `22:29:44` (old container),
      `22:41:50 Using opensubtitlescom again`, status `Good`, `.srt` written.
- [x] **Subtitle policy — APPLIED 2026-11-19T17:56Z (order corrected by the
      owner): LatAm first, Castilian second, then the two HI fallbacks**
      (manual 10j). `sudo bash bazarr_policy.sh --apply` wrote the four rows
      below and the read-back verified order + HI flags + cutoff item id 4;
      movie `radarrId 1` now reports `missing: []` with
      `…es-MX.hi.srt` under `have`.
      1. `Spanish (Latino)` (`ea`) non-HI — **preferred**
      2. `Spanish` (`es`) non-HI — Castilian
      3. `Spanish (Latino)` (`ea`) HI — accepted
      4. `Spanish` (`es`) HI — accepted (**`es-MX.hi` counts as row 3**; it
      never satisfied a non-HI item, which is why `missing=['ea']` persisted
      with the file on disk)
      Cutoff on row 4 so any of the four satisfies. **Follow-up (tested
      2026-11-19, fix 66):** `sudo bash bazarr_status.sh --upgrade` ran the
      *Upgrade Previously Downloaded Subtitles* task and it **did** search this
      film (job #33 completed, progress `Project Hail Mary`) — and left the
      file alone, because the task is **HI-preserving** (it searches with the
      subtitle's own hi flag, forced to `force HI` by the new HI rows) and needs
      `score + 2`. It cannot convert HI → non-HI. Only a *fresh* search
      (backup + delete `.srt` + `scan-disk` + `search-missing`) can try, with a
      real risk of ending at `missing` if no non-HI exists. HI is an accepted
      row, so the applied profile + this file is a valid end state.
- [x] **Configure Bazarr: languages enabled, Radarr wired** (manual 10i):
      `Spanish (Latino)` + `Spanish` enabled, profile `id=1`, providers
      `opensubtitlescom` + `subf2m` both `Good`, embedded subs stripped by the
      normalizer so every new title is a fresh fetch.
- [x] **Radarr Custom Formats (fix 87, scripted 2026-11-21)** —
      `radarr_admin.sh --custom-formats` / `--quality-profile` (plan first,
      `--apply` to write, backup + read-back). Six **release-title** regexes:
      `-10000` for TrueHD/Atmos, DTS-HD/DTS-X, Remux, MULTi/DUAL; `+50` H.264,
      `+25` AC3. A MediaInfo condition would be **unknown at grab time** and
      could never block the download, which is the whole point.
      **Live facts (2026-11-21, Radarr 5.20.2.9777):** six stock profiles
      (`Any`, `SD`, `HD-720p`, `HD-1080p`, `Ultra-HD`, `HD - 720p/1080p`), 0
      custom formats, and the remux tier is spelled **`Remux-1080p`**. The
      script now reads the target profile from `/api/v3/movie` instead of
      guessing, and resolves the remux slot in either spelling (fix 87b).
      **Still to run:** `sudo bash radarr_admin.sh --status` to see which
      profile the three films are on, then `--custom-formats --apply` and
      `--quality-profile --apply` (add `--profile <id>` only if the films are
      split). Keep the remux tier allowed — owner ruling 2026-11-21: the
      Breakfast Club picture was good, and `upgradeAllowed=False` everywhere.

      **Applied 2026-11-21 10:29Z:** 6 formats created, `HD-1080p` (id=4)
      restricted to `WEBDL-1080p, Bluray-1080p, Remux-1080p`, cutoff 7;
      read-backs OK. Backup of record
      `/var/backups/phase5/radarr-qualityprofile-4-20261121T102928Z.json`
      (fix 87c: the second apply reused that name, so it holds the post-CF
      profile — a revert is `--restore` **plus** deleting the six formats).
      **Rule-3 chain done 2026-11-21 10:44Z:** `phase5_step1_install.sh`
      (canonical copies match), `phase5_apply.sh` → `VERIFY_FAILS=0`,
      `phase5_diag.sh` → `VERIFY_FAILS=0` (qBittorrent's restart is the VPN
      profile being re-created, not a fault).
      **Deferred on purpose (owner, 2026-11-21):** proving that a *new* search
      rejects a remux is not worth a forced search now. The scores are verified
      by the script's read-back, which is the failure mode that is silent; when
      the next film is added, read the queue/history and expect the
      `NO Remux` / `NO TrueHD / Atmos` rows to appear as rejected. No action
      needed until then — a forced search would only re-prove what the
      read-back already shows.
- [x] **Diag false alarms (fix 88, 2026-11-21)** — S11 counted every `fail(`
      line ever written, so the two pre-fix-61 verify retries for *Project Hail
      Mary* (`dur=9654->9391`, later `done` at 22:59) warned forever; the journal
      scan counted boot-time bind failures that a later `Started` superseded
      (2026-11-19: `network-online` at 02:14:00.4, DHCP address at ~02:14:26 →
      discovery 5 exits, Caddy 8 bind attempts, both then healthy).
      S11 now pairs a failure with a **later** success for the same path and
      reports only unpaired ones; the journal scan reads only the unit's
      **current run**; the documented Caddy local-CA line is ignored by exact
      message; discovery + Caddy get `StartLimitIntervalSec=0` so a slow DHCP
      lease cannot leave them dead until reboot.
      Offline: `tests/test_norm_log.py` (24 checks), guardrail **G38**,
      mutations **9/9**. **Rule-3 chain done 2026-11-21 12:59Z:** install
      copies match, apply `VERIFY_FAILS=0`, diag `VERIFY_FAILS=0`; live
      `StartLimitIntervalUSec=0` on both units, and S11 now reports the two
      historical rows as `(2 resolved — fix 61 retries)` instead of a note.
- [ ] **Client side — ROOT CAUSE FOUND (fix 58, 2026-11-18):** the sideloaded
      build reports `Jellyfin for Tizen 0.1.0 compiled 2026/11/06 @ 00h56 with
      Jellyfin-12.z` (jellyfin-web 12.z) while the stack was pinned to server
      `10.10.6`. The library renders (API works) and **every** play request dies
      before `PlaybackInfo`. Upstream moved `10.11.x → 12.0 → 12.4`, and
      `jeppevinkel/jellyfin-tizen-builds` no longer ships `10.10.z`; the stack is
      now pinned to `jellyfin/jellyfin:12.4` with a stepped, backed-up DB
      migration in `phase5_apply.sh`. **Remaining check:** after the apply,
      confirm playback on the TV (and a full library scan, manual 10h). If it
      still fails, capture the wire with `diagnose_tv_playback.sh` before
      changing anything else — do **not** re-pin the server backwards.

## P4 — request workflow (Jellyseerr/Seerr)

- [ ] **Partial series requests for South Park (and ongoing shows).** User wants only
      the latest season now, then individual episodes as they air — not the whole
      series. Seerr/Jellyseerr supports this:
      - `Settings → General → Allow Partial Series Requests` must be ON (default).
      - In the request dialog, tick only the desired season(s)/episode(s) before
        submitting; Seerr tells Sonarr to monitor only those.
      - Admin-only "first season only" restriction is available if that policy is
        wanted; JellyBridge plugin adds "Request Only First Season"; Shortlist can
        cap seasons. Manual selection is the simplest and matches the request.
      - Note: Sonarr must be wired up first (P3 item) for any of this to grab.


- [ ] **Deployment topologies — a non-VM install is allowed (owner, 2026-11-20).**
      `media-vm` must stop being mandatory: a single host running the same
      Compose stack is acceptable **provided torrent traffic still cannot leave
      without the tunnel**. The VM is defence-in-depth (boundary, snapshots,
      deploy key); the security property is the netns + gluetun firewall.
      Acceptance for a flat install:
      - qBittorrent in gluetun's namespace — no `network_mode: host`, no second
        interface, no re-added default route;
      - gluetun firewall **on** (the kill switch); `FIREWALL_OUTBOUND_SUBNETS`
        names only LANs that truly need direct access;
      - kill-switch proof: with the tunnel down, `docker exec qbittorrent curl
        -s ifconfig.me` fails and the client still reports `tun0`;
      - host firewall backstop replaces the VM's ufw rules: `DOCKER-USER`
        egress guard for 6881–6889 + inbound source guard, admin UIs bound to
        loopback/private address and **never** `0.0.0.0`;
      - `phase5_diag.sh` S6 re-expressed as "admin ports are not on the LAN
        interface" (the `192.168.122.10` literals become placeholders);
      - no guest→RFC1918 pivot guard on a flat host, so container→LAN is denied
        by the host firewall except for the services that need it;
      - same `PUID/PGID`, one ext4 filesystem, normalizer units run on the host.
      Do not relax the kill switch, port bindings or guards to make it pass.
- [ ] **Sonarr** — skipped by choice; blocked on the Jellyseerr `fetch failed`
      (URL field, not the key — see manual 10f introspection snippet). Then:
      root folder `/data/media/tv`, download client `gluetun:8080` category
      `sonarr`, Prowlarr app entry, qBt category `/data/torrents/tv`.
- [ ] **Lidarr** — music, owner-only; nothing in the request flow uses it.
- [ ] **Jellyfin Connect hook** from Radarr (`jellyfin:8096`) — instant library
      update on import instead of the scheduled scan.
- [ ] Extra indexers for coverage (1337x is a dead domain — `1337x.to` NXDOMAIN;
      don't chase mirrors).

## Phase 7 — DONE (2026-11-30)

- [x] **P7-1 — offline E2E suite** (`tests/test_phase7_e2e.py`, run by `phase7_guardrail_test.sh` G3).
- [x] **P7-2 — read-only diagnostics** (`phase7_diag.sh` S1–S11; S10 split-host audit, S11 live-secret leak check).
- [x] **P7-3 — operator artifacts**: `vpn.env.example`, `media-assistant.env.example`,
      `litellm-hermes.env.example` (placeholders only), `OPERATIONS.md` (day-2 runbook, §1–§8).
- [x] **Guardrail** `phase7_guardrail_test.sh` G0–G12 (G8 template key counts, G9 runbook sections, G12 public-repo secret scan).
- [x] **P7-5 — reconciled media-assistant key count** (19 auto-harvested +
      2 operator-supplied Telegram + 2 optional best-effort = 21 active keys);
      `phase7_diag.sh` S8, `media-assistant.env.example`, `OPERATIONS.md` §3.8/§8
      and `PROJECT_MEMORY.md` updated (see OPERATIONS.md §3.8).
- [x] **Live Phase 7 run GREEN — DONE 2026-12-02 (clawbox, 07:19Z).** `sudo bash /usr/local/sbin/phase7/phase7_apply.sh` → `VERIFY_FAILS=0` (V1–V10 PASS, 16/16 offline suites green); `sudo bash /usr/local/sbin/phase7/phase7_diag.sh` → `VERIFY_FAILS=0` (S1–S11 PASS).
- [x] **Investigate why the two movies requested through Telegram have not downloaded — DONE 2026-12-02 (clawbox).**
      Requests in `/var/lib/media-assistant/requests.db`, both `movie`, both stuck in `requested` with `release_name` NULL:
      - id 1 — `a poet` → **A Poet (2025)**, `radarr_id=5`, TMDb 1465563 (last update = the 6 h `timeout_6h_sent` notice, not progress).
      - id 2 — `La bola negra` → **LA BOLA NEGRA (2026)**, `radarr_id=6`, TMDb 1422041 (same 6 h notice).
      Radarr had metadata but no file, nothing queued, and empty history for both; qBittorrent held no matching torrent. The download client is healthy (`testall` `isValid=True`, `http://gluetun:8080` → 200 from the radarr container). Control: *Broken Flowers (2005)*, requested as a new request, downloaded normally, so the media-assistant → Radarr → qBittorrent → import chain works.
      - **A Poet — failing stage: Radarr release rejection.** Interactive search returns 12 releases, all rejected with `English is wanted, but found Spanish`. Every quality profile (ids 1–6, including `HD-1080p`) has `language` pinned to English (id 1), so every non-English film is undownloadable through this stack. Movie metadata is correct (`originalLanguage` Spanish id 3), so the fault is the profile, not the add payload or the indexers. See fix 91.
      - **LA BOLA NEGRA — failing stage: no releases.** Interactive search returns 0 releases from The Pirate Bay and YTS. No profile change can fix that; see *Add more torrent trackers*.
      Do not open LAN ports or loosen the VPN kill-switch to force a download.
- [x] **fix 91 — set Radarr quality-profile language to `Original` (-2) so non-English films can download.** Implemented and verified offline 2026-12-02.
      All six profiles were pinned to English, which rejected 12/12 releases
      for *A Poet* with `English is wanted, but found Spanish`. Root cause: Radarr
      compares the release title language with the profile `language`; `Original`
      (-2) makes it judge each release against the movie's own `originalLanguage`.
      - Implemented: `radarr_admin.sh --language <any|original|name>` (plan by
        default; `--apply` = 0600 backup per profile to
        `/var/backups/phase5/radarr-qualityprofile-<id>-<stamp>.json`, PUT, then a
        read-back of every target profile, mismatch exits 3; a second `--apply`
        writes nothing). Targets all profiles unless `--profile <id|name>`; placed
        before `pick()` so a split library can still be fixed.
      - Guardrail: `phase7_diag.sh` S6 language-policy audit (fails on any profile
        not `Original`, and on `Any`, which lets a dub win); `phase7_guardrail_test.sh`
        G14, mutation-tested. New offline suite `tests/test_radarr_lang.py` (17th).
      - Live-verified 2026-12-02 (clawbox): `radarr_admin.sh --language original --apply`
        wrote six 0600 backups (`/var/backups/phase5/radarr-qualityprofile-{1..6}-20261202T211138Z.json`)
        and read back `verify: OK — 6 profile(s) on Original`; a second `--apply` printed
        `already in the planned state`. After the Phase 7 re-install, `phase7_diag.sh` S6
        PASSes on all six profiles. Re-search of Radarr movie ids 5 and 6 returned HTTP 201.
        ***A Poet (2025)* then ran end to end**: grabbed 21:17Z (`Un poeta (2025) 1080p BRRip 5.1 x264 -YTS`,
        indexer YTS via Prowlarr), imported 21:42Z (2.28 GiB), normalizer `ok(already normalized)`
        at 21:52Z (1 audio, 0 subs, hardlink to `/data/torrents` intact), and Jellyfin indexed it
        automatically (trickplay 22:01). The 12/12 `English is wanted, but found Spanish` rejections are gone.
        `LA BOLA NEGRA` still returns 0 releases — that is indexer coverage, tracked by the
        "Add more torrent trackers" item.
- [x] **fix 92 — the request trace misread a foreign-title download, and an `expired` request never recovered when Radarr got the file later (2026-12-02).**
      Found by the *A Poet* run (fix 91). Implemented and verified offline 2026-12-02; live-verified 2026-12-03 (see the live notes after the gates line).
      - **A. `library_status.sh`** (diagnostic tracer; no installed copy under `/usr/local/sbin/`, so no install step).
        It matched the qBittorrent torrent by display title, so `A Poet` never matched the release `Un Poeta`
        and a downloading film reported `no torrent matching`. It now matches in priority order: the queue row's
        `downloadId` (qBittorrent infohash, prefix and case tolerant), then the queue row's release name, then the
        old title substring. `matched by :` prints which one hit. Verdict: `errored = errorMessage or
        downloadClientUnavailable`, `alive = downloading|queued|paused`, `stuck = errored or (no torrent and not alive)`,
        so a live queue row is never `STUCK`; a live row with no torrent prints `NOT YET` plus a hint.
        `tests/test_library_status.py`: 7 new scenarios, 25 new assertions, all existing scenarios unchanged;
        9 deliberate mutations, all detected.
      - **B. `media_assistant.py`** (state machine). `db_active()` only polled `state NOT IN ('ready','expired')`, so a
        film recovered by a manual re-search never re-entered the lifecycle. `reconcile_expired_movies()` runs once
        per sweep after the active pass, in its own `try/except`: for each `expired` movie row with a `radarr_id` it
        reads `GET /api/v3/movie/<id>`; when `hasFile` is true it fills `title`, `year`, `media_path`, `import_at` and
        sets `state="ready"`, and the existing `mark_ready()` announces it exactly once (`announced_ready` guard
        unchanged). Rows without a file, without `radarr_id`, or of a non-movie type are never touched; a Radarr error
        only logs a warning. `tests/test_media_assistant.py`: 4 new scenarios (announce once, second pass silent,
        `hasFile=False` stays expired, `radarr_id NULL` never queried).
      - Gates: suite 92 tests green; `bash -n` clean on every `.sh`; `phase5_guardrail_test.sh` and
        `phase7_guardrail_test.sh` `VERIFY_FAILS=0`; all `tests/test_*.py` suites green.
      - **Live verification 2026-12-03** (`phase6_step1_install.sh` + `phase6_apply.sh`, `VERIFY_FAILS=0`).
        The first sweep logged `reconciled expired request 1 (a poet) — Radarr hasFile` and
        `reconciled expired request 2 (La bola negra) — Radarr hasFile` at 2026-12-03T20:18:23. Both rows
        went to `state='ready'`, `announced_ready=1`, with real `media_path`. No `Telegram sendMessage failed`
        warning was logged, so both "Lista para ver" notices were delivered.
      - **LA BOLA NEGRA downloaded by itself** (UTC, 2026-12-03): `grabbed 18:37:22Z`
        (`La bola negra (2026) 1080p WEBRip 5.1 x264 -YTS`, indexer YTS via Prowlarr);
        `downloadFolderImported 18:55:00Z` → `/data/media/movies/LA BOLA NEGRA (2026)/LA BOLA NEGRA (2026) WEBRip-1080p.mp4`
        (2.94 GiB); Bazarr sidecar `...es.hi.srt` (Castilian HI; no LatAm non-HI subtitle was available);
        normalizer `ok(already normalized)` at 19:05:15Z; Jellyfin trickplay at 19:19. Radarr's own automatic
        search found it, not us: interactive search had returned 0 about 19 h earlier.
      - **`import_at` follow-up.** `reconcile_expired_movies()` read `import_at` from `movieFile.dateCreated`,
        which this Radarr does not populate, so both reconciled rows got the reconcile instant. The chain is now:
        existing `import_at` → `movieFile.dateCreated` → `movieFile.dateAdded` → now. This matters because
        `import_at` drives the ready gate's 15-minute grace window (`READY_GRACE_SECONDS`). `tests/test_media_assistant.py`
        gained 4 tests (`dateAdded` used verbatim; `dateCreated` preferred when both exist; neither field reconciles
        with a current timestamp; existing `import_at` preserved).

## Phase 6 — IMPLEMENTED & LIVE (2026-11-30)

Spec of record for the Hermes request notifications, now implemented and live.

Recorded 2026-11-18 at the owner's request. Scope: when a movie is **requested**,
the assistant must report three milestones — **found on qBittorrent**,
**download actually started** (not merely "torrent added"), and **ready** — to the
chat that made the request. Written now so the Phase 6 design does not depend on
a chat scrollback.

**State machine (one row per request, persisted in SQLite):**

```
requested ──found──▶ downloading ──imported──▶ preparing ──normalized──▶ ready
                 └─(no progress 10 min)─▶ stalled ──resumed──▶ downloading
```

| State | Detect with | Message |
| --- | --- | --- |
| `requested` | the request itself | "Buscando *<title> (<year>)*…" |
| `found` | Radarr `GET /api/v3/queue` (or history `grabbed`) gains the movie, **or** qBt `/api/v2/torrents/info` shows a hash whose name matches | "Encontrada en qBittorrent: *<release name>*" |
| `downloading` | **must be proven, not assumed:** sample qBt `progress` (or `downloaded`) at t0, +45 s, +90 s; require `Δ > 0` across two consecutive samples **and** `dlspeed > 0` | "Descarga iniciada — <pct>% (<size>)" |
| `stalled` | 10 min with `Δ == 0` or `dlspeed == 0` after the torrent exists | once only: "Descarga detenida/sin seeds — reintentando" |
| `preparing` | Radarr history `downloadFolderImported` (file present in `/data/media/movies`), but `media-normalize` has not logged `done:` for that path yet | "Descargada — optimizando para la TV" |
| `ready` | `media-normalize` log has `done: <path>` **or** 15 min elapsed since import (then say "lista (aún optimizando)") **plus** Bazarr status for es-LA | "Lista para ver: *<title>* — subtítulos es-LA: sí/pendiente" |

**Rules that matter more than the text:**

1. **Never send `downloading` on "torrent added" alone** — that is the stall case
   the owner explicitly flagged. Two advancing samples is the gate.
2. **Exactly one message per (request, state).** Persist `last_notified_state`;
   a restart must not replay notifications. No percentage spam.
3. **"Ready" means playable on the TV** — i.e. after normalization, not merely
   after import, otherwise the first play hits a 10-minute remux.
4. **Deliver to the requesting chat**, not the admin, unless the request came
   from the owner. One message per state per chat.
5. **Timeouts**: no `found` in 6 h → "sin resultados aún"; no `ready` in 48 h →
   one summary, then stop (no daily nagging).
6. **Subtitle status is part of "ready"** — Bazarr es-LA presence is the
   household's actual requirement.

**APIs/keys already available** (harvested into `/opt/media-assistant/.env` by
apply): `RADARR_URL` / `RADARR_API_KEY`, `BAZARR_URL` / `BAZARR_API_KEY`,
`QBITTORRENT_URL`. **Missing:** qBt WebUI credentials/API key for
`/api/v2/torrents/info` — add a `QBITTORRENT_USER`/`QBITTORRENT_PASS` pair (or a
qBt API key) to that same harvest when Phase 6 starts. Never echo values.

## Done (for context)

- [x] Phase 6 — COMPLETE (2026-11-30): Telegram media assistant daemon live; media-assistant.service + media-normalize-sync.timer active; VERIFY_FAILS=0 on apply/diag/guardrail; 88 offline tests pass; Telegram → Hermes → Radarr end-to-end verified.

- [x] **Phase 5 — COMPLETE (2026-11-26).** All §10g done criteria satisfied:
      requested movie downloaded, hardlinked, playable in Jellyfin; family UI
      trusted on devices; Jellyseerr requests working; peer health green
      (AirVPN test-open on 37686, Connected not Firewalled). Only passive
      proofs (next real grab) and deferred-by-choice items (FlareSolverr,
      Sonarr/Lidarr, flat-host topology, Phase 6) remain.

- [x] 2026-11-16 — fix 56 applied live; port `37686` + `Session\Port` + netns
      listener green; AirVPN forward open TCP+UDP.
- [x] 2026-11-16 — Jellyfin wizard claimed; Jellyseerr ↔ Jellyfin sign-in fixed.
- [x] 2026-11-17 — Jellyseerr ↔ Radarr wired (root folder, `HD-1080p`,
      `Released`).
- [x] 2026-11-18 — Prowlarr **YTS** indexer added and testing green.

## Change protocol (for any script-touching item above)

1. Edit the working copy in `/home/jordan/Documents/SystemBuild`.
2. `bash -n` on every modified `.sh`.
3. `bash phase5_guardrail_test.sh` → must print `VERIFY_FAILS=0`; mutate each new
   assertion to prove it can fail.
4. Install to `/usr/local/sbin/phase5/` (manual Step 1), then root apply, then
   `phase5_diag.sh` → `VERIFY_FAILS=0`.
5. Update `phase5_manual_steps.md` **and** `PROJECT_MEMORY.md` in the same
   change. Preserve V1–V10, S1–S10, G1–G19; additive changes carry a
   `# fix NN` comment.
