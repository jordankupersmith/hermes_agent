# AGENTS.md — read this before debugging playback

This repository deploys the SystemBuild Phase 5 media stack (KVM `media-vm` +
Docker Compose: Jellyfin, Jellyseerr, Radarr, Sonarr, Prowlarr, Lidarr, Bazarr,
qBittorrent behind gluetun).

Full context lives in `PROJECT_MEMORY.md` (see **§2a — version-pairing
invariant**) and the runbook is `phase5_manual_steps.md` (Step 10). This file is
the short version for an agent picking the project up cold.

## Rule 0 — match the client and the server before anything else

If a smart-TV/console app **shows the library but fails every play request**,
the most likely cause is a **client/server major-version mismatch**, not codecs,
transcoding, HLS, discovery or firewall.

Verify all three, read-only, before changing anything:

```bash
# 1. version the server advertises (e.g. 12.4.x)
curl -s http://192.168.122.10:8096/System/Info/Public | grep -o '"Version":"[^"]*"'

# 2. image actually running
ssh -i /etc/media-vm/deploy_ed25519 -o IdentitiesOnly=yes \
    -o UserKnownHostsFile=/etc/media-vm/known_hosts jordan@192.168.122.10 \
    "sudo docker inspect -f '{{.Config.Image}}' jellyfin"

# 3. compile line of the client the server has seen
ssh -i /etc/media-vm/deploy_ed25519 -o IdentitiesOnly=yes \
    -o UserKnownHostsFile=/etc/media-vm/known_hosts jordan@192.168.122.10 \
    'sudo cp /data/config/jellyfin/data/jellyfin.db* /tmp/ 2>/dev/null; sudo python3 -c "
import sqlite3;c=sqlite3.connect(\"/tmp/jellyfin.db\")
print(list(c.execute(\"select AppName,AppVersion,DeviceName from Devices\")))"'
```

Pin of record: **`jellyfin/jellyfin:12.4`** ↔ **`Jellyfin-12.z.wgt`**
(jeppevinkel builds, jellyfin-web 12.z). A `10.10.z` client or a `10.10.x`
server against the other is the known-bad pairing.

Why it is invisible: the REST API used for posters/*Recently Added* is stable
across majors, so the UI renders. The playback contract is not, so the request
dies **before `PlaybackInfo`** and nothing appears in `log_YYYYMMDD.log` at
`[INF]`. Do not conclude "the server is fine, so it is the file".

## Rule 1 — the 12.x database migration is one-way

- Never downgrade the pin to make a client work; move the server forward.
- `phase5_apply.sh` already tars `/data/config/jellyfin` (fail-closed on space)
  and steps `10.10.x → 10.10.7 → 12.4` through throwaway containers. Re-run it;
  do not hand-edit the image tag.
- Keep `/data/config/jellyfin-backup-*.tar.gz` until a title plays on the TV.

## Rule 2 — a full library scan is mandatory after a 12.x upgrade

*Dashboard → Scheduled Tasks → “Scan Media Library” → ▶*. The type change drops
auto-resolved alternative versions and some titles reappear as *newly added*.
Manual **Step 10h** has the details.

## Rule 2b — library files are rewritten on purpose (fix 59, amended by fix 78)

A **`media-normalize`** unit pair inside `media-vm` rewrites every title once so
it matches the household policy: **exactly one audio track** (the best
non-commentary track in the film's original language, and never TrueHD/Atmos/
DTS-HD — those are re-encoded to AC3 5.1), and **only the Spanish subtitle
tracks** — every other subtitle language is dropped. Bazarr additionally
supplies **Latin American Spanish** as an external `.srt`, which Jellyfin
prefers.

**Spanish subs are kept, not stripped (owner decision 2026-11-20, fix 78).**
An MKV tags subtitles `spa` and cannot distinguish es-ES from es-419, so an
embedded track may be Castilian. The owner's ruling: a Spanish track that is
present is worth keeping; the external es-LA `.srt` is the preferred one, not
the only one. So:

- `subs: 2` in the log is now a **normal, correct** result when both are `spa`;
- a **non-Spanish** subtitle in a library file means the policy was not applied
  (diag S11 fails on it);
- older files made under the old rule legitimately have **0 subtitles** —
  *The Breakfast Club*, *Ferris Bueller's Day Off* and *Project Hail Mary* are
  in that state on purpose. **Do not re-download or re-remux them** to add
  subtitles; Bazarr covers them with the external file.
- The owner removed *The Breakfast Club* (Radarr id 3) and *Ferris Bueller's
  Day Off* (Radarr id 2) on **2026-12-03** to free disk space. They are gone from
  `/data/media/movies` and are now `hasFile=false` **and `monitored=false`** (set
  via `PUT /api/v3/movie/editor`, HTTP 202, read back). This is the **intended
  state, not a missing-file fault**. Do **not** re-download, re-import,
  re-monitor or "restore" them; do not treat their absent files as a diag
  failure; and do not "fix" their missing subtitles. The 0-subtitle history
  therefore now applies to *Project Hail Mary* alone.

That means a 43 GB remux becoming a **~32 GB** single-audio MKV is **expected**
(the video stream is copied byte-for-byte — only the extra audio and non-Spanish
subtitle tracks are dropped; the saving is whatever those tracks cost, not the
dubbing "quality"). Check state with:

```bash
ssh -i /etc/media-vm/deploy_ed25519 -o IdentitiesOnly=yes \
    -o UserKnownHostsFile=/etc/media-vm/known_hosts jordan@192.168.122.10 \
    'systemctl is-active media-normalize.timer media-normalize.path; \
     sudo tail -n 20 /var/log/media-normalize.log'
```

It is serialized (`flock`), waits 120 s for a file to stop changing, verifies
the output (1 audio / 0 subs / 1 video / the **film stream's own** duration
±5 s) **before** the atomic rename, and keeps the original on any failure —
including low disk space (`skip(space)`). ffmpeg is the already-pinned Jellyfin
image; no extra container.

**fix 61 — trust the stream, not the container.** A remux lies about its own
shape in two ways that both bit this system on 2026-11-18:

- its **container duration is the longest contained stream**, so a 02:40:54
  German dub (and an mjpeg cover-art still) made a correct 02:36:31 remux look
  263 s truncated — the verify rejected it and the timer retried every 10
  minutes forever. Duration is therefore compared between the source's and the
  output's **primary video stream**, never `format=duration`;
- its **first video stream may be cover art** (mjpeg/png). `-map 0:v:0` would
  have written the still as the "movie" and still passed a 1-video count check.
  The film is the largest non-cover-art video stream, mapped by absolute index.

If a film's runtime cannot be probed, it is **skipped** (`skip(no duration)`)
rather than remuxed blind. **fix 89 (2026-12-01):** the probe has a fallback
chain — the film stream's own duration, then the **packet count** divided by
the frame rate (some HEVC MKVs report `duration=N/A`), and only then the
container duration. The container duration is the *last* resort because it can
be inflated by a longer dub (fix 61); the ±5 s verify gate is unchanged.

## Rule 3 — change protocol for this repo

Any edit to `phase5_compose.yaml`, `phase5_apply.sh`, `phase5_diag.sh` or
`phase5_guardrail_test.sh` must satisfy, in this order:

1. `bash -n` on every `.sh` (including the heredoc bodies embedded in apply);
2. `bash phase5_guardrail_test.sh` → `VERIFY_FAILS=0`;
3. **mutation-test every new assertion** (break it deliberately, confirm it
   fails, restore, verify the hash);
4. `sudo bash phase5_step1_install.sh` (installs the canonical root-owned copies
   under `/usr/local/sbin/phase5/`);
5. `sudo bash /usr/local/sbin/phase5/phase5_apply.sh` → `VERIFY_FAILS=0`;
6. `sudo bash /usr/local/sbin/phase5/phase5_diag.sh` → `VERIFY_FAILS=0`;
7. update `phase5_manual_steps.md` **and** `PROJECT_MEMORY.md` / `TODO.md` in the
   same change.

Never loosen a security check to make something pass, never publish a port
outside `192.168.122.10` (LAN exposure is Jellyfin `:8096`, discovery
`:7359/udp`, Jellyseerr via Caddy `:8443`), and never echo secret values
(`vpn.env`, API keys, `.env`).

## Known-benign noise

`virsh net-start default` → "network is already active"; stale `ufw` DENY rows
for the old `51413`; one `caddy.service` error line per boot (`pki.ca.local` →
"failed to install root certificate" — Caddy cannot write the system trust store
with `admin off`); `"EndpointAddress": null` in the discovery JSON;
`WebRootPath /wwwroot` warning; `ServerName` showing a container ID until it is
renamed in *Dashboard → General*.

Also benign, but only because it self-heals: **bind failures in the first ~25 s
of a boot**, before DHCP assigns `192.168.1.133` (`Cannot assign requested
address` from the `7359` relay or Caddy on `:8443`). diag reports only errors
from each unit's **current run**, so a later `Started` supersedes them; a unit
that never did start stays visible (and its listener probe fails). Both retry
loops are deliberately not rate-limited (`StartLimitIntervalSec=0`), because the
default limit could leave discovery / the family UI dead until reboot.

## Rule 4 — model routing (`go-model-router`)

Every session in this repository must follow `go-model-router`:

- **Plan mode:** call `skill(id="go-model-router")` and run `usage.sh` before presenting any plan (including git/commit/release plans). Include a Routed Subtask Table (`Task ID | Subtask | Matrix Row | Intrinsic Tier | Routed Tier | Recommended Model | Fallback Model`) in every plan.
- **Build mode:** dispatch every subtask via `subagent(agent="general", model="opencode-go/<Recommended model from table>", description="...", prompt="...")`. Use `agent="explore"` for read-only scouts.
- **Never** pass `exec-cheap`, `exec-mid`, or `exec-premium` as the `agent` parameter — OpenCode only accepts `general` or `explore`.
- **No mid-plan orchestrator drift:** never fall back to direct `write`/`edit`/`shell` edits in the main session after an early subtask finishes or if a dispatch errors; fix the dispatch and re-dispatch.
- **Post-compaction:** if `<skill_content name="go-model-router">` is not in active context (e.g. after a `<conversation-checkpoint>`), call the skill and run `usage.sh` before any plan or build output.
