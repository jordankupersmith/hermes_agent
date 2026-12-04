# OPERATIONS.md — SystemBuild day-2 operator runbook

This is the book you open after the build is live. QUICKSTART.md installs
things; this file keeps them working. The first-run runbook stays
`phase5_manual_steps.md`; the Telegram assistant stays in
`phase6_*`. Everything here is either read-only, or names the exact helper
that writes and the exact flag that makes it write.

Conventions used below:

- `clawbox` is the host (LAN `192.168.1.133`). `media-vm` is the KVM guest
  (`192.168.122.10`). Helpers run **on clawbox** with `sudo` unless noted.
- Nothing in this file contains a real secret. Keys come from the root-owned
  files under `/etc/media-vm/` and `/opt/media-assistant/.env`. Never paste a
  key into a shell history, a chat, or a commit.
- `VERIFY_FAILS=0` is the pass line for every diag and guardrail.

## 1. 1-Minute Post-Reboot Health Check

After any reboot (planned or not), run the Phase 7 diagnostic once:

```bash
cd ~/Documents/SystemBuild
sudo bash phase7_diag.sh
```

It is read-only. It ends with `VERIFY_FAILS=<n>`. Read the S-lines in order:

| Check | Meaning | If it fails, look at |
| --- | --- | --- |
| **S1** host & VM service matrix | 12 host units enabled+active, 5 in-VM units active, 9 containers `Up` and not `unhealthy`. gluetun and qBittorrent are start-gated on `vpn.env` credentials, so they are expected to be down until real credentials exist. | §4.4 (VPN) and `systemctl status` on the named unit |
| **S2** listener & LAN surface | Only `:22`, `:8096`, `:8443` TCP and `:7359`/`:8443` UDP on the LAN address. `:4000`, `:8642`, `:9119` on `127.0.0.1` only. No wildcard listener. | A new listener means a compose or unit file changed. Do not open a firewall rule to make it pass; find the bind. |
| **S3** firewall & pivot guard | ufw active, LAN-only rows, the VM-to-LAN guard drops at the top of FORWARD, DOCKER-USER guards present. | `sudo ufw status numbered`, §5 before touching rules |
| **S4** VPN kill switch & peer health | gluetun has `tun0`; qBittorrent listens on `37686` inside gluetun's namespace; `UseCategoryPathsInManualMode=true`; no duplicate `qBittorrent.conf`. | §4.2 (stalled torrent vs port-forward) |
| **S5** AI stack chain | Hermes `/health` is 200, a garbage bearer gets 401/403, Hermes `/v1/models` is 200, and **LiteLLM** `/v1/models` (`:4000`, master key) is exactly the 3-model allowlist. | §4.5 |
| **S6** media wiring & Rule 0 | Jellyfin 12.4.x with ServerName "Family Media", discovery responder up, Caddy `:8443` reaches Jellyseerr, Radarr's download client valid, Bazarr 1.5.6 with the 3-row language profile. | §2 first if playback is the complaint |
| **S7** storage, hardlinks & normalizer | `/data` is one ext4 mount, free above 15%, normalizer log has zero unresolved failures, newest title has one non-TrueHD audio track and Spanish-only subs. | §4.4 disk recovery, `check_normalize.sh` |
| **S8** Telegram assistant | `media-assistant` active, DB schema valid, `.env` lint clean, every target URL reachable by the `mediabot` user. | §4.6 |
| **S9** journal cleanliness | Only errors from each unit's **current** run count. Errors from an earlier boot are ignored on purpose. | `journalctl -u <unit> -b` |

Benign noise you will see and should ignore: `virsh net-start default` →
"already active"; the single `caddy.service` line about the root certificate
(Caddy cannot write the system trust store with `admin off`); `EndpointAddress:
null` in discovery JSON; the `WebRootPath /wwwroot` warning; a `ServerName`
showing a container ID until renamed. Bind failures in the first ~25 s after
boot, before DHCP assigns `192.168.1.133`, are also expected because the retry
loops self-heal; S9 only flags them if they persist in the current run.

If S10 or S11 appear in the diag output, they are the migration audit and the
public-git leak check. S10 is informational until you start §6. S11 must
always pass before a push.

## 2. Rule 0 — Playback Triage (30-second version-pairing check)

If a TV or console app **shows the library but every play request fails**,
suspect a client/server major-version mismatch before codecs, transcoding,
discovery or firewall. The playback contract changes across majors while the
REST browse API does not, so the UI renders and the request dies before
`PlaybackInfo`. The server log shows nothing at `[INF]`.

Run these three read-only checks, in order:

```bash
# 1. Version the server advertises (expect 12.4.x)
curl -s http://192.168.122.10:8096/System/Info/Public | grep -o '"Version":"[^"]*"'

# 2. Image actually running (expect jellyfin/jellyfin:12.4...)
ssh -i /etc/media-vm/deploy_ed25519 -o IdentitiesOnly=yes \
    -o UserKnownHostsFile=/etc/media-vm/known_hosts jordan@192.168.122.10 \
    "sudo docker inspect -f '{{.Config.Image}}' jellyfin"

# 3. Compile line of the client the server has seen (expect Jellyfin-12.z.wgt)
#    Read from a COPY of the database; the live DB is never opened.
ssh -i /etc/media-vm/deploy_ed25519 -o IdentitiesOnly=yes \
    -o UserKnownHostsFile=/etc/media-vm/known_hosts jordan@192.168.122.10 \
    'sudo cp /data/config/jellyfin/data/jellyfin.db* /tmp/ 2>/dev/null; sudo python3 -c "
import sqlite3;c=sqlite3.connect(\"/tmp/jellyfin.db\")
print(list(c.execute(\"select AppName,AppVersion,DeviceName from Devices\")))"'
```

Pin of record: `jellyfin/jellyfin:12.4` with `Jellyfin-12.z.wgt` (jeppevinkel
builds, jellyfin-web 12.z). A `10.10.z` client against a 12.x server, or the
reverse, is the known-bad pairing.

Do **not** downgrade the server to fix a client. Move the client forward. A
library scan is mandatory after any 12.x change (*Dashboard → Scheduled Tasks →
Scan Media Library*, or `jellyfin_admin.sh --scan`).

## 3. Day-2 Helper Cheat Sheet

Every helper has a header that states what it will and will not touch. Read
it with `head -40 <script>` before using a write flag. The default mode of each
helper is read-only unless the table says otherwise.

### 3.1 `library_status.sh` — "do I actually have this title?"

```bash
sudo bash library_status.sh "breakfast club"                       # read-only chain
sudo bash library_status.sh "breakfast club" --fix-client-host     # writes Radarr qBt host -> gluetun
sudo bash library_status.sh "breakfast club" --fix-client-password # copies qBt password into Radarr (never printed)
sudo bash library_status.sh "breakfast club" --fix-qbt-auth        # restarts qBt to clear its ban list
sudo bash library_status.sh "breakfast club" --retry               # drops parked queue entry, then searches
```

The chain is: Jellyseerr request → Radarr movie → Radarr queue → qBt torrent →
file in `/data/media/movies` → Jellyfin item. The last block is the verdict.

### 3.2 `qbt_admin.sh` — qBittorrent and Radarr credentials, categories, reclaim

```bash
sudo bash qbt_admin.sh --status                        # read-only: prefs, category, disk
sudo bash qbt_admin.sh --set-password                  # ONE atomic run: set, prove login, store 600, PUT Radarr, restart, testall
sudo bash qbt_admin.sh --fix-category-paths            # live: enable UseCategoryPathsInManualMode
sudo bash qbt_admin.sh --create-category radarr /data/torrents/movies
sudo bash qbt_admin.sh --set-radarr-category radarr    # Radarr field is movieCategory
sudo bash qbt_admin.sh --remove-torrent "Title.Name"           # dry run: shows what would go
sudo bash qbt_admin.sh --remove-torrent "Title.Name" --yes     # deletes the torrent copy
sudo bash qbt_admin.sh --import-downloads [path]
```

`--remove-torrent` never deletes without `--yes`. Run `check_normalize.sh`
first (§4.4) to confirm the library file is a hardlink or the normalized copy.

### 3.3 `radarr_admin.sh` — release scoring and quality profile

```bash
sudo bash radarr_admin.sh                            # status, read-only
sudo bash radarr_admin.sh --custom-formats           # plan only
sudo bash radarr_admin.sh --custom-formats --apply   # writes the managed Custom Formats
sudo bash radarr_admin.sh --quality-profile          # plan only
sudo bash radarr_admin.sh --quality-profile --apply
sudo bash radarr_admin.sh --restore <backup.json> --apply
sudo bash radarr_admin.sh --language original            # plan only (fix 91)
sudo bash radarr_admin.sh --language original --apply    # backup + write + read back
```

Custom Formats are **title regexes**, because MediaInfo conditions are unknown
at grab time and match nothing. `Bluray-1080p Remux` stays allowed on purpose.
`--language original` sets every quality profile's language to `Original`, so a
non-English film is judged against its own original language (§4.7).

### 3.4 `bazarr_status.sh` — why is there no Spanish `.srt`?

```bash
sudo bash bazarr_status.sh                       # every movie
sudo bash bazarr_status.sh "ferris"              # one title (substring)
sudo bash bazarr_status.sh --rescan <id|title>   # sync and recompute
sudo bash bazarr_status.sh --search <id|title>   # search providers now
sudo bash bazarr_status.sh --assign-all          # give movies with no profile the default
sudo bash bazarr_status.sh --default-profile     # future Radarr syncs get the profile
sudo bash bazarr_status.sh --upgrade             # "Upgrade Previously Downloaded Subtitles"
sudo bash bazarr_status.sh --fix-audio-source    # read audio languages from the FILE (fix 85)
```

`missing: ea, es.hi` on a film is **expected**, not a fault. Do not delete
those rows; the `ea` row is what ranks an `.es-MX.srt` as best (§4.3).

### 3.5 `bazarr_policy.sh` — the household subtitle profile

```bash
sudo bash bazarr_policy.sh                           # dry run: show what would change
sudo bash bazarr_policy.sh --apply                   # change, verify, re-search
sudo bash bazarr_policy.sh --apply --profile 1 --movie 1
```

The three rows are: Spanish (Latino) non-HI `.es-MX.srt`, Spanish non-HI
`.es.srt`, and Spanish HI `.es.hi.srt`. The LatAm **HI** row is deliberately
absent (§4.3).

### 3.6 `jellyfin_admin.sh` — scan, subtitle view, server name

```bash
sudo bash jellyfin_admin.sh --show                       # read-only: name, version, state
sudo bash jellyfin_admin.sh --scan                       # trigger library scan (HTTP 204 = ok)
sudo bash jellyfin_admin.sh --subs                       # what the TV will offer per title
sudo bash jellyfin_admin.sh --server-name "Family Media" # set ServerName
```

The API key is read from Jellyfin's own database inside the VM and is never
printed. If no key exists the helper says so and prints the two GUI clicks.

### 3.7 `check_normalize.sh` — did the normalizer run on this file?

```bash
sudo bash check_normalize.sh                             # newest .mkv under /data/media/movies
sudo bash check_normalize.sh "/data/media/movies/<Title>/<file>.mkv"
watch -n 30 sudo bash check_normalize.sh
```

Target state after an import: `audio=1`, subtitles only `spa`, and a hardlink
count above 1 (same inode as the torrent copy) or a single full copy after a
normalize. A non-Spanish subtitle means the policy was not applied.

### 3.7a `media-research.timer` — daily re-search of missing movies

Runs `/usr/local/sbin/media-research` inside `media-vm` at **04:00 UTC** daily
(`Persistent=true`, `flock` so runs cannot overlap). It lists Radarr movies with
`hasFile=false` and `monitored=true`, then sends ONE `MoviesSearch` command with
those exact ids. If none are missing it logs and exits. Radarr-only titles are logged
only (no Telegram notice in v1). Each run writes one line to the journal and to
`/var/log/media-research.log`, with `missing`, `ids`, `command`, `landed` and `still`.

```bash
sudo journalctl -u media-research                        # run history (media-vm)
sudo tail -n 20 /var/log/media-research.log              # last structured lines
systemctl list-timers media-research.timer               # next/last run
```

Do not add the Radarr API key to `/etc/media-research.env` (the key is read at
runtime from Radarr's `config.xml`). Do not re-monitor films you deleted on purpose
(*Ferris Bueller's Day Off*, *The Breakfast Club*); the `monitored=true` filter
keeps them out, and that is the intended state.

### 3.8 Telegram assistant entry (`media_assistant.py`)

The assistant reads `/opt/media-assistant/.env`, which has the keys listed in
`media-assistant.env.example`. That template is the reconciled contract
(P7-5, checked against `phase5_apply.sh` APPLY 7/7 and `phase6_apply.sh`
APPLY 4/6):

- **19 auto-harvested keys** — written unconditionally by the Phase 6
  harvest, so S8 fails if any is missing: `PROWLARR_URL`, `PROWLARR_API_KEY`,
  `RADARR_URL`, `RADARR_API_KEY`, `SONARR_URL`, `SONARR_API_KEY`,
  `LIDARR_URL`, `LIDARR_API_KEY`, `BAZARR_URL`, `BAZARR_API_KEY`,
  `JELLYFIN_URL`, `JELLYSEERR_URL`, `QBITTORRENT_URL`, `QBITTORRENT_USER`,
  `QBITTORRENT_PASS`, `HERMES_API_URL`, `HERMES_API_KEY`, `HERMES_MODEL`,
  `HERMES_FALLBACK_MODEL`.
- **2 operator-supplied keys** — `TELEGRAM_BOT_TOKEN`,
  `TELEGRAM_ALLOWED_IDS`. Never harvested; the assistant service is held
  until both are filled. S8 notes (never fails) when they are empty.
- **2 optional best-effort keys** — `JELLYFIN_API_KEY`,
  `JELLYSEERR_API_KEY`. Harvested only when the source service already
  holds a key. S8 notes them as optional when absent; they are commented
  out in the template so the empty-value lint rule stays satisfied.

So: 19 auto-harvested + 2 operator-supplied = **21 active keys**, plus 2
optional best-effort keys that stay commented until populated. To see which
keys the live file has, by **name only**:
`sudo cut -d= -f1 /opt/media-assistant/.env`.

### 3.9 `media_remove.sh` — remove one movie safely

Never delete a library file with a bare `rm`. This script removes a movie only
through the owner APIs (Radarr, qBittorrent, Jellyfin, then the assistant row).

```bash
# 1. Plan (default, no writes): prints Radarr facts, torrents, assistant rows, Jellyfin item and a fingerprint
sudo bash media_remove.sh "Project Hail Mary"
# 2a. Apply, interactive: type the literal word yes at the /dev/tty prompt
sudo bash media_remove.sh "Project Hail Mary" --apply
# 2b. Apply, non-interactive: both --yes and the fingerprint from step 1
sudo bash media_remove.sh "Project Hail Mary" --apply --yes --plan <fingerprint>
```

Add `--id <radarrId>` when the title is ambiguous. Modes:

- **Default (D6):** deletes the whole Radarr entry with its files and an import
  exclusion, so lists and a future search cannot re-add it.
- **`--file-only`:** deletes only the movie file and leaves the entry unmonitored.

Apply order: Radarr queue entry → qBittorrent torrent with files → Radarr delete
→ Jellyfin item → assistant row. A changed fingerprint refuses with zero writes.

**Partial failure:** re-run the plan (step 1). It re-reads every service, so
already-completed steps show as absent and the remaining ones are planned again.
Then apply with the new fingerprint.

**Assistant state:** the row becomes `removed`, a terminal state. It is excluded
from active requests, never re-announced, and never flipped back. In Telegram,
`/remove <title>` only prints these operator commands; the assistant has no sudo and
never claims a deletion itself.

### 3.10 `media-rename.timer` — PascalCase library names

Every 15 minutes (first run 10 min after boot) `media-rename` renames any
library film that is not already `Folder/Folder.Quality[.Proper].ext`, with no
spaces: `Title (Year)` becomes `TitleYear`, and Radarr's movie and moviefile
paths are updated to match. It shares `/run/media-normalize.lock` with the
normalizer, so the two never run at once. Sidecars (Bazarr `.srt`) follow the
video name.

```bash
sudo journalctl -u media-rename --no-pager -n 50     # the timer's runs
sudo tail -n 20 /var/log/media-rename.log            # per-film decisions
sudo cat /var/lib/media-rename/last-map.json         # old and new path per film (0600, dir 0700)
```

- The previous run's map is kept in `/var/lib/media-rename/last-map.prev.json`.
- The renamer rolls back on its own when a step fails. It has **no** per-movie
  rollback command. If one film must go back, stop and ask the owner; do not
  move files or edit Radarr by hand.
- **Never rename by hand; the renamer owns Radarr's path.** A manual `mv` or a
  Radarr path edit leaves Radarr, Bazarr and Jellyfin pointing at different
  places.

## 4. Common Failure Recovery Playbooks

### 4.1 qBittorrent auth ban or lost WebUI password

Symptom: Radarr's download-client test says "Authentication Failure", or
`library_status.sh` shows the client as unreachable after a restart.

Cause: qBittorrent regenerates a temporary password on every container start,
and it bans a client after repeated failed logins. The ban list lives in
memory, so a restart clears it.

Recovery, in order:

1. `sudo bash library_status.sh "<title>" --fix-qbt-auth` — restart only, clears the ban.
2. `sudo bash qbt_admin.sh --status` — confirms login works.
3. If login still fails, the stored password no longer matches. Run
   `sudo bash qbt_admin.sh --set-password`. It sets a new password, proves a
   fresh login, stores it mode 600 root-only at `/etc/media-vm/qbt_webui_password`,
   updates Radarr, restarts, and runs Radarr's `testall`.

Never type the password into a command line or a chat. `--set-password` reads
it from the file and never echoes it.

### 4.2 Stalled torrent vs VPN port-forward

Triage, in order (each step rules out the next):

1. **Is the tunnel up?** S4 must show `tun0` in gluetun. If not, the torrent
   cannot move; fix the VPN first (see 4.4 "VPN down").
2. **Is the forwarded port the one qBittorrent listens on?** S4 expects
   qBittorrent on `37686` inside gluetun's namespace. The provider's forwarded
   port must equal `FIREWALL_VPN_INPUT_PORTS` in `vpn.env`. A mismatch means
   the port changed on the provider side; update `vpn.env` (mode 600) and
   re-apply.
3. **Does the torrent have peers?** `sudo bash qbt_admin.sh --status` lists
   per-torrent seeds and peers. Zero seeds across all torrents with an up
   tunnel points at the port or the provider, not at Radarr.
4. **Is it only one torrent?** A single dead torrent is a swarm problem.
   Remove it with `--remove-torrent` (dry run first), let Radarr re-grab.

Do not open ports on the LAN or on `192.168.1.1` to fix a stall. The kill
switch is the point of the design.

### 4.3 Subtitle missing or mislabelled (`.hi` triage)

Work through the chain in this order:

1. `sudo bash bazarr_status.sh "<title>"` — what Bazarr thinks is missing.
   `missing: ea, es.hi` is expected on films with no provider match (see §3.4).
2. `sudo bash jellyfin_admin.sh --subs` — what Jellyfin actually labels the file as.
3. Read the label, then fix the name, not the policy:
   - `.es-MX.srt` shows as **Indefinido** in Jellyfin. This is expected. The
     `.es.srt` file beside it shows as Spanish.
   - `.es-MX.hi.srt` shows as **Hindi** (`hin`). Jellyfin reads the rightmost
     token as a culture. **Delete it**; the LatAm HI row was removed for this reason.
   - A plain Spanish subtitle labelled HI (no HI cues in the text) is renamed to
     `.es.srt`, then `bazarr_status.sh --rescan <title>` and `jellyfin_admin.sh --scan`.
4. Recompute with `sudo bash bazarr_status.sh --rescan <title>`, then `--subs` again.

If a title has **no** Spanish subtitle at all, that is also expected for
films that were normalized before the keep-Spanish rule (fix 78). Do not
re-download or re-remux them to add subtitles; run `--search` instead.

### 4.4 Disk space recovery after normalization

Normalization rewrites every title once. It keeps the original on any failure,
and it skips a film when there is not enough free space (`skip(space)`). A
normalized copy plus the torrent copy can temporarily double a title's size.

Recovery:

1. Check the state: `df -h /data`, then `sudo tail -n 20 /var/log/media-normalize.log` on the VM.
   S7 requires free space above 15%.
2. Confirm the library file is the normalized copy:
   `sudo bash check_normalize.sh "<file>"` — expect `audio=1`.
3. Remove only the duplicate torrent copy:
   `sudo bash qbt_admin.sh --remove-torrent "<Title>"` (dry run), then add `--yes`.
   Check that the library file still plays before removing anything.
4. Never delete from `/data/media` by hand. The library is the only copy after
   step 3.

A 43 GB remux becoming ~32 GB with one audio track is the expected result. The
video stream is copied byte for byte.

**VPN down:** if `gluetun` will not start, the first cause is almost always an
invalid `vpn.env`. Run the lint (the rules are in `vpn.env.example`) and check
the eight required keys exist. Never print the values.

### 4.5 AI stack (LiteLLM and Hermes) unhealthy

1. `systemctl status litellm hermes-api hermes-serve` on clawbox.
2. Check S5. A garbage bearer must return 401/403, never 200.
3. The 3-model allowlist lives on **LiteLLM** (`:4000/v1/models`, authenticated
   with `LITELLM_MASTER_KEY`), not on Hermes: Hermes is a gateway and its
   `/v1/models` legitimately advertises the gateway model `hermes-agent`. If
   the LiteLLM list differs from the allowlist, the `model_list` in
   `phase3_config.yaml` (or `ALLOWED_MODELS` / `REJECT_MODELS` in the LiteLLM
   env file) is wrong. Fix the file, do not widen the bind.
4. Keys are root-owned and mode 600. Do not `cat` them.

### 4.6 Telegram bot or Hermes troubleshooting

Symptom: the bot does not answer, or it answers with "no model" or "unauthorized".

1. `systemctl status media-assistant` and `sudo journalctl -u media-assistant -b`
   (current boot only; old errors are not a fault).
2. Confirm the chat is in the allowlist. `TELEGRAM_ALLOWED_IDS` is a set of
   numeric chat IDs. A message from any other chat is ignored on purpose.
3. Confirm Hermes answers: `curl -s http://127.0.0.1:8642/health` must be 200.
4. "unauthorized" from Hermes means `HERMES_API_KEY` does not match
   `API_SERVER_KEY`. Compare by name and mode only; never print either value.
5. If the primary model is down, the assistant uses `HERMES_FALLBACK_MODEL`.
   Confirm that key exists before blaming the model.
6. A stuck request is a state-machine issue, not a Telegram one. Read the
   assistant DB through a **copy** (S8 does this for you).

### 4.7 A requested title never downloads

Work through the chain in this order:

1. `sudo bash library_status.sh "<title>"` — where the request stopped (Radarr
   movie, queue, torrent, file, Jellyfin item).
2. If Radarr has the movie but no queue or history, look at its interactive
   search rejections in the Radarr GUI (*Movies → the film → Search*).
3. `English is wanted, but found <language>` on every release means the
   quality-profile language is pinned to English. A non-English film can never
   download until it is set to `Original`. Inspect, then fix:
   `sudo bash radarr_admin.sh --language original`, then add `--apply` (fix 91).
4. Zero releases from every indexer is a coverage problem, not a profile one;
   see *Add more torrent trackers* in `TODO.md`.
5. A title you re-searched by hand needs no database edit. Once Radarr reports
   the file, the assistant reconciles its `expired` request to `ready` and sends
   *Lista para ver* on its next sweep (fix 92B).
6. **Daily re-search (fix 93):** `media-research.timer` re-searches every still-missing
   monitored movie at 04:00 UTC (§3.7a). Live apply/diag verification is pending the
   owner; until then, treat a title with zero releases as retried only by hand.

## 5. Mandatory Change Protocol (AGENTS.md Rule 3)

Any edit to `phase5_compose.yaml`, `phase5_apply.sh`, `phase5_diag.sh` or
`phase5_guardrail_test.sh` (and by extension the Phase 6 and 7 scripts) must
pass these steps **in this order**:

1. `bash -n` on every `.sh`, including heredoc bodies embedded in apply scripts.
2. `bash phase7_guardrail_test.sh` (and the phase 5 suite) → `VERIFY_FAILS=0`.
3. **Mutation-test every new assertion**: break the thing on purpose, confirm the
   assertion fails, restore it, verify the hash matches the original.
4. `sudo bash phase7_step1_install.sh` (installs the root-owned copies under
   `/usr/local/sbin/phase7/`).
5. `sudo bash /usr/local/sbin/phase7/phase7_apply.sh` → `VERIFY_FAILS=0`.
6. `sudo bash /usr/local/sbin/phase7/phase7_diag.sh` → `VERIFY_FAILS=0`.
7. Update `phase5_manual_steps.md` **and** `PROJECT_MEMORY.md` / `TODO.md` in the
   same change.

Hard rules that never bend: do not loosen a security check to make something
pass; never publish a port outside `192.168.122.10` (LAN exposure is Jellyfin
`:8096`, discovery `:7359/udp`, Jellyseerr via Caddy `:8443`); never echo a
secret value (`vpn.env`, API keys, `.env`).

## 6. Split-Host Migration Audit & Cutover Runbook

Goal: move the media VM's services to a dedicated media server on the LAN
without changing any family-facing URL more than once, and with a rollback
that works at each step.

### 6.1 Pre-migration inventory checklist

- [ ] `sudo bash phase7_diag.sh` → S10 evidence section read end to end; every blocker understood.
- [ ] Inventory the `/data` tree: `sudo du -sh /data/*` and `findmnt /data`.
      Record that it is a single ext4 mount (S7). Hardlinks only work on one filesystem.
- [ ] Record hardlink counts for a sample title: `stat -c '%h %n' <file>`.
- [ ] Back up the Jellyfin config: `/data/config/jellyfin-backup-*.tar.gz` present and readable.
- [ ] Record every current URL: `grep -n '_URL=' /opt/media-assistant/.env` (names and values of hosts only).
- [ ] Record the current Radarr and Sonarr download-client hosts (should be `gluetun`, not an IP).
- [ ] Confirm `phase5_compose.yaml` has **no named volumes** (G6, G11). Every mapping is a `/data` bind.
- [ ] Confirm `media_assistant.py` has no hardcoded `192.168.122.10` (G7). Only `*_URL` env values carry it.
- [ ] Freeze: no grabs in flight. Check `qbt_admin.sh --status` shows nothing downloading.

### 6.2 rsync the data (`-aH --numeric-ids`)

Run from the current media VM host, with the new server reachable on the LAN.
`-H` preserves hardlinks, which the library depends on; `--numeric-ids` keeps
uid/gid stable across hosts.

```bash
sudo rsync -aH --numeric-ids --info=progress2 \
    /data/ <NEW_MEDIA_LAN_IP>:/data/
```

Run it twice: once while live to copy bulk, then once with the services
stopped to copy the delta. Verify with a dry run and a hardlink spot check
before cutover: `sudo rsync -aHn --numeric-ids --itemize-changes /data/ <NEW_MEDIA_LAN_IP>:/data/`
must list nothing.

### 6.3 New media server: firewall & compose checklist

- [ ] Same ufw posture as clawbox (S3): default deny inbound, LAN-only rows.
- [ ] Publish only the three LAN ports (`:8096`, `:7359/udp`, `:8443`). Nothing else on the LAN.
- [ ] VM-to-LAN guard and DOCKER-USER guards reproduced from `phase5_apply.sh`.
- [ ] `phase5_compose.yaml` applied with the same pins (Jellyfin 12.4, Radarr, Sonarr, Bazarr). No named volumes.
- [ ] gluetun and qBittorrent start gated on `vpn.env` (mode 600) being present.
- [ ] `phase7_diag.sh` on the new server reports S1–S9 `VERIFY_FAILS=0` before any client is re-pointed.

### 6.4 Re-pointing clawbox in two steps

Step A — the assistant's service URLs. Change only the host part of each
`*_URL` in `/opt/media-assistant/.env`, keeping the port:

```text
RADARR_URL=http://<NEW_MEDIA_LAN_IP>:7878
SONARR_URL=http://<NEW_MEDIA_LAN_IP>:8989
...
```

Then `sudo systemctl restart media-assistant` and confirm S8 passes.

Step B — the family-facing endpoint. Repoint Caddy `:8443` (Jellyseerr) and the
discovery relay to the new host, then `phase7_diag.sh` S6 (wiring). TV apps
keep their server address only if the new host kept the same LAN IP; otherwise
each TV needs its server address changed once.

### 6.5 Rollback

- Keep the old VM running and its `/data` untouched until a full library
  scan and one successful TV playback on the new server.
- To roll back step B: point Caddy and the relay back at `192.168.122.10`.
- To roll back step A: restore the previous `.env` from its backup, restart `media-assistant`.
- Never roll back by deleting data on either side. Both copies are valid until
  you have verified the new one.

## 7. Reconstructing Policy from Git (if `/data/config` is lost)

Everything policy-shaped is in the committed scripts. Live state (API keys,
passwords, the Jellyfin database, the Radarr and Bazarr databases) is not in
git, and it cannot be recovered from git. Rebuilding is a re-run of the
scripts plus manual secret re-entry. Use the committed scripts, in this order.

1. **Radarr Custom Formats:** `radarr_admin.sh --custom-formats` shows the six
   managed formats (title regexes). Apply with `--custom-formats --apply`. The
   quality profile is `--quality-profile --apply`. The script is the source of truth;
   a `--restore <backup.json>` covers the case where a backup exists.
2. **Bazarr language profile:** `bazarr_policy.sh --apply` writes the three-row
   profile (Spanish LatAm non-HI, Spanish non-HI, Spanish HI). Then
   `bazarr_status.sh --assign-all` and `--default-profile`. Confirm
   `parse_embedded_audio_track=true` with `--fix-audio-source`.
3. **qBt categories and path mode:** `qbt_admin.sh --create-category radarr /data/torrents/movies`,
   `--set-radarr-category radarr`, `--fix-category-paths`. Confirm with `--status`.
4. **Jellyfin ServerName:** `jellyfin_admin.sh --server-name "Family Media"`.
   The name is a string only; no secret is involved.
5. **Passwords:** the qBt WebUI password is regenerated by `qbt_admin.sh --set-password`.
   Jellyfin and Radarr API keys are read from their own configs and cannot be
   reconstructed from git; generate new ones in the GUI and feed them to the
   `.env` files from the `*.env.example` templates.
6. Re-run `sudo bash phase7_diag.sh` and confirm `VERIFY_FAILS=0`.

## 8. Public-Repo Secret & Privacy Hygiene

This repository is written to be public. Anything tracked in git is public.

### 8.1 What must never be committed

- Live env files: `vpn.env`, `.env`, `*.env` (any real one). Only the `*.env.example`
  templates are tracked.
- Keys and certificates: `*.key`, `*.pem`, `id_ed25519*`, `known_hosts`, the
  deploy key, the family CA private key.
- Runtime state: `qbt_webui_password`, `*.out`, `*.log` (these may hold
  hostnames, paths, or secret-shaped strings), the Jellyfin, Radarr, Bazarr
  and assistant databases, and any `jellyfin-backup-*.tar.gz`.
- Secret-shaped text: provider keys (`sk-…`), Telegram bot tokens
  (`<digits>:<35 chars>`), WireGuard private keys, PEM private-key blocks,
  and `@ByteArray` blobs. <!-- secret-scan:ok -->

If one is committed: rotate it first, then remove it from history. Deleting
the file in a new commit does not remove it from history.

### 8.2 The `.env.example` pattern

1. The template carries **the key names and placeholder values only**, such as
   `<RADARR_API_KEY>`. It has the lint rules as comments and is safe to publish.
2. The real file is created from the template on the host, mode 600, root- or
   service-owned. It is never copied into the repo.
3. Templates are the reference for "which keys exist." If a key is added to the
   daemon, add it to the template in the same change.
4. A key that the harvest fills **conditionally** (the optional best-effort
   `JELLYFIN_API_KEY` / `JELLYSEERR_API_KEY`) is listed **commented out**, so
   the template still names it but the empty-value lint rule is not tripped.
   The same applies to operator-supplied keys the harvest never writes.

Shipped templates: `vpn.env.example`, `media-assistant.env.example`,
`litellm-hermes.env.example`.

### 8.3 How `phase7_guardrail_test.sh` G12 enforces it

G12 is an offline scan of `git ls-files`. It prints **names and patterns, never
matched values**.

- **Names:** it fails if any tracked file ends in `.env`, `.key`, `.pem`, `.out`,
  `.log`, is named `id_ed25519*`, `known_hosts`, or `qbt_webui_password`.
- **Content:** it runs `git grep` for `sk-` tokens of 20+ characters, Telegram
  token shape, a WireGuard private key assignment, a PEM private-key header, and
  `@ByteArray`. Any hit fails G12. <!-- secret-scan:ok -->
  The scan's own definition and the prose documenting it carry a `secret-scan:ok`
  marker. The exemption is per line and applies only to the byte-array pattern, so a
  secret on a marked line in any other pattern still fails.

G8 separately requires at least three `*.env.example` files, each with at least
three `KEY=` lines, so the templates stay useful.

Before every push:

```bash
bash phase7_guardrail_test.sh      # G12 must pass; VERIFY_FAILS=0
git status --short                  # nothing secret-shaped staged
git diff --cached --stat
```

If G12 fails, do not "fix" the regex. Find the file and remove the secret, then
rotate the secret, because it was exposed to the working tree and possibly to a
backup.
