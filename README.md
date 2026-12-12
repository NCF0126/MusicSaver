# MusicSaver

Local web app that turns a CSV export of a music library into car-ready audio:
it matches each row to a real audio file, transcodes it to a target format, writes
head-unit-safe metadata, and organizes the result into a clean folder tree.

Built for a **2011 Acura TSX** (2nd-gen CU2) USB audio system, with a general
preset system so the same pipeline can target other formats.

---

## What it does

1. **Import** a CSV library export (Spotify, Apple Music, iTunes, or generic).
   Columns are auto-detected (`name`/`title`, `artist`, `album`, `track number`, …).
2. **Resolve** each row to a concrete audio file:
   - first against a local music folder (fuzzy match on filename + embedded tags),
   - optionally via the existing `spotdl` download tool for tracks not found locally.
3. **Transcode** to the chosen target preset with `ffmpeg`.
4. **Tag** the file with correct title/artist/album/track metadata.
5. **Organize** into `Artist/Album/NN - Title.ext` and write a pass/fail report.

Everything runs on `127.0.0.1`; nothing is uploaded anywhere.

---

## Requirements

- Python 3.11+ (this machine has 3.13)
- `ffmpeg` / `ffprobe` on `PATH` (this machine has 7.1.5)
- Python packages: `fastapi`, `uvicorn`, `mutagen`, `python-multipart`,
  `sse-starlette`, `PyYAML` (already present system-wide)
- Optional: the existing spotdl venv at
  `/home/john/spotdl/spotdl/bin/spotdl` (for downloading unresolved tracks)

A `.venv` with `--system-site-packages` is already created and inherits the
system packages.

---

## Run

```bash
cd /home/john/MusicSaver
./run.sh                     # or: PORT=8765 .venv/bin/python -m uvicorn app.main:app
```

Open <http://127.0.0.1:8765>.

**Tests:**

```bash
.venv/bin/python -m pytest
```

---

## The 2011 Acura TSX preset

Selected by default: `acura-tsx-2011`.

| Property | Value |
|---|---|
| Container / codec | MP3 / `libmp3lame` |
| Bitrate | CBR 320 kbps |
| Sample rate / channels | 44,100 Hz / stereo |
| Tags | **ID3v2.3 + ID3v1.1** (not v2.4) |
| Folder template | `{artist}/{album}` |
| Filename template | `{track_number:02d} - {title}` |
| Filename safety | ASCII-folded, illegal chars stripped, ≤60 chars |
| USB file cap warning | 700 files (community-reported head-unit limit) |

**How the car actually plays this:** the 2011 TSX reads MP3/WMA/AAC files from a
**FAT32** USB flash drive plugged into the USB port, and displays the
title/artist/album from the ID3 tags. The car's internal hard-drive audio only
records **audio CDs ripped in-car**; you do not copy MP3s onto that HDD directly.
So: format the USB stick as FAT32, copy the output tree onto it, plug it in.

ID3v2.3 is deliberate — the 2010-era Honda/Acura head units misread ID3v2.4
UTF-8 frames, which shows up as blank or garbled metadata. Both v1 and v2 tags
are written so the unit always has a fallback.

Other presets: `mp3-128/192/256/320`, `wma-192`, `aac-256`, `flac` (lossless
archive). Edit `presets.yaml` to add or tune presets, then restart.

---

## CSV support

Auto-detects common header spellings. Examples that work out of the box:

```csv
id,name,artist,album
i.abc,A Song,Artist Name,Album X
```

```csv
Name,Artist,Album,Track Number
Hello,World,Album,3
```

- UTF-8 BOM, `;` / tab / `|` delimiters, and curly quotes are handled.
- Duplicate rows are skipped; rows missing title **and** artist are skipped and reported.
- `feat.` / `ft.` / `features` are split off the primary artist.

---

## Download provider (optional)

Unresolved rows can be downloaded in-app with `yt-dlp` (checkbox in the UI).
Local-file matching is the primary path. Only use it for content you are
authorized to download.

YouTube regularly breaks a given extraction client, so downloads retry across a
small client fallback chain (`default → android → ios → web_safari → tv_embedded`)
and use Node.js for JS challenges when it is on `PATH`. Keep `yt-dlp` current;
the venv ships `>= 2026.10.26` because older releases fail with
"page needs to be reloaded" / SABR errors.

---

## VPN / IP rotation (NetworkManager)

When repeated downloads look blocked (HTTP 403/429, bot check), MusicSaver can
rotate the egress IP by switching between **WireGuard connections managed by
NetworkManager**. This is optional: without it, downloads still use the client
fallback chain.

NetworkManager is the right backend on this machine: it configures WireGuard
tunnels **and DNS** itself, so **no `resolvconf`, root helper, or sudoers rule is
needed**. This matters on Parrot OS, where `resolvconf` conflicts with
NetworkManager and breaks DNS.

**Add server configs:** in the Proton VPN dashboard, generate WireGuard
configuration files for several **different** servers and save the `.conf` files
into `~/.config/musicsaver/wireguard/` (or any folder you can point the app at).
At least two configs for distinct servers are needed for a real IP change;
duplicate configs for one server rotate the same exit IP.

**Import them:** open the **Network** tab, set the folder (default
`~/.config/musicsaver/wireguard`), and press **Import configs**. For each file the
app runs `nmcli connection import type wireguard`, assigns a short interface name
(`msvpnXXXXXX`), and renames the connection to `MusicSaver WG …`. The import keeps
the config's `DNS = 10.2.0.1`, so NetworkManager handles tunnel DNS and restores
the original DNS when the tunnel goes down.

**Use it:** press **Rotate IP now** to cycle connections and confirm the egress IP
changed. In the **Convert** tab, tick *Rotate VPN IP if downloads get blocked*; on
a block the job switches to the next connection and retries. Connections rotate
round-robin, one full tunnel at a time.

> Rotation only manages the app's own `MusicSaver WG …` connections. If another
> VPN (the ProtonVPN app's `proton0`, for example) is already active, rotation
> pauses and asks you to disconnect it first — this prevents a VPN **kill switch**
> from cutting the whole machine off the network the moment the old tunnel drops.
> If you still use Proton VPN, turn its Kill Switch off; its split-tunneling
> daemon otherwise blocks traffic whenever the tunnel is down.

---

## USB drive detection & formatting

Plug in a USB flash drive and the app detects it within ~2 seconds. If the drive
is not already TSX-ready it shows a prompt asking whether to format it; the USB
card also lists every connected drive and its readiness.

**Exact target spec — what the car needs:**

| Property | Value | Why |
|---|---|---|
| Partition table | **MBR (msdos)**, single **primary** partition | 2010-era head units don't read GPT |
| Partition type | **0x0C** — FAT32 LBA | standard FAT32 partition type |
| Filesystem | **FAT32** | the TSX manual lists FAT16/FAT32; FAT32 is the universal choice |
| Cluster / allocation unit | **4096 bytes** (512 B–32 KB selectable) | Honda/Acura USB units of this era are more reliable with *lower* allocation units; owners report 4–16 KB working, 32 KB risky. 4 KB is the safe default. |
| Format style | **full reset, not a Windows "quick format"** | "Unsupported"/"No Files" errors are commonly fixed by a full re-initialisation; we wipe signatures, zero the first 16 MiB, rebuild the MBR, then mkfs |
| Label | `ACURA_TSX` (≤ 11 chars) | FAT label limit |
| Capacity | **≤ 32 GB** recommended | common limit for 2010-era head units |

Formatting is destructive and needs root. The app tries, in order:
1. **`sudo -n`** — silent one-click, if the one-time setup below has been run;
2. **`pkexec`** — desktop password prompt (no setup needed), if a polkit agent is present;
3. otherwise it returns the exact command to run.

The privileged work happens in [scripts/format_usb.sh](scripts/format_usb.sh),
which independently re-checks that the target is a removable/USB disk and not the
root disk.

### Make in-app formatting work

**Option A — one-time setup (recommended, no password prompts):**

```bash
cd /home/john/MusicSaver
sudo ./scripts/install_permissions.sh
```

That installs a root-owned helper to `/usr/local/libexec/musicsaver-format-usb`
and adds a sudoers rule (`/etc/sudoers.d/musicsaver`) allowing only that helper.
The USB card then shows “In-app formatting ready”, and the Format button just works.
Revoke with `sudo rm /etc/sudoers.d/musicsaver`.

**Option B — no setup:** run the app from a normal desktop terminal; the Format
button uses `pkexec` and asks for your password. (This needs MATE’s polkit agent,
which is normally running.)

**Manual fallback:**

```bash
sudo ./scripts/format_usb.sh /dev/sdb 4096 ACURA_TSX reset
```

> In a sandbox/container with `no_new_privs` (like the agent shell), `sudo` and
> `pkexec` cannot elevate — start the app from a normal terminal on the host.

---

## Duplicate songs

A song is identified by its **normalized artist + cleaned title** (`engine/dedupe.py`),
so the same track pulled from two albums — or converted twice by a second job run —
is treated as one song. Length is used as a guard: two files with the same tags but
very different durations are kept apart (radio edit vs. extended mix).

Duplicates are prevented in three places:

1. **Conversion** — a run first indexes the output folder. A song that is already
   there comes back as `duplicate` and reuses the existing file instead of writing
   another `Song (2).mp3`.
2. **USB copy** — the car repack plans one file per song *before* applying the
   700-file cap, and names files case-insensitively so two different songs can't
   overwrite each other on FAT32.
3. **Cleanup** — the **Remove duplicate songs** button on the USB tab scans the
   drive, keeps the canonical copy of each song and deletes the extras.

### Adding more songs to a drive that already has music

The **Add more songs** button on the USB tab tops the drive up without ever
duplicating a song or passing the limit:

1. It indexes everything already on the drive (by tags, with a filename fallback)
   and shows `Drive holds N of 700 songs — M slots free`.
2. It walks the output folder, keeps one canonical file per song, and drops
   anything whose song key is already on the drive.
3. It fills the existing `Disc NN` folders to 99 songs each, creating the next
   folder only when they are full, and **stops at exactly 700**.
4. Anything parked in `.dedupe-staging` by an interrupted run is restored first,
   and stale `.part` files are cleaned up.
5. **Every entry counts.** The 700-file ceiling is applied to the total number of
   directory entries: songs **+ folders + any other file** (car wallpapers, notes).
   A stick with 8 pictures and 7 Disc folders therefore tops out at **685 songs**
   (685 + 7 + 8 = 700), so it stays inside the limit whether or not the head unit
   counts folders.

> **Files vs. items.** The unit's published limits are 700 files and 255 folders.
> The app budgets the stricter reading — **songs + folders + other files ≤ 700** —
> so Explorer can never report more than 700 files on the stick, and there is no
> "708 items" grey area to argue about.

The same thing from the command line:

```bash
# what would be added (no writes) — this preview honours the drive memory
.venv/bin/python scripts/dedupe_usb.py --usb /media/john/ACURA_TSX --output output --fill

# API equivalents
curl -s localhost:8765/api/usb/capacity
curl -s -N -X POST localhost:8765/api/usb/fill \
     -H 'Content-Type: application/json' -d '{"order":"newest"}'
```

### Remembering drives between sessions

The app remembers which songs are on which stick, so a playlist larger than
700 songs can be spread over two (or more) drives without overlap.

**The guarantee.** With the switch on, a delivered song lives on **one** drive
only — unless that drive is cleared (forgotten). Every write path honours it:
*Add more songs*, *Rebuild drive* (both the `Disc NN` car layout and the mirrored
artist/album layout) and the live copy that runs after a conversion job all skip
songs recorded on another, non-cleared drive. The same song only becomes
copyable again when the drive that owns it is cleared, so two sticks cannot end
up holding it by accident. (Turning the memory switch off is the deliberate
escape hatch: drives are then filled independently, e.g. for a backup clone.)

* **Identity.** A drive is recognised by its FAT **volume UUID** (falling back to
  label + serial, then to the mount path), so re-plugging the same stick — or
  restarting the app — is recognised as the same drive.
* **Storage.** Everything lives in `.state/drives.json` next to the project
  (override with `MUSICSAVER_STATE_DIR`). Writes are atomic; a damaged file is
  quarantined as `drives.json.bad-<timestamp>` instead of being overwritten.
* **The switch.** *Skip songs already added to my other drive* on the USB tab is
  **on by default**. With it on, filling drive #2 skips every song recorded for
  drive #1, so the two sticks complement each other. Turn it off to fill each
  drive independently (useful for a backup clone, or to start over).
* **Per-drive controls.** The list under the switch shows each remembered drive
  (label, song count, last sync) with a **Forget** button. **Update list from
  this drive** re-reads the stick and replaces its record — handy after manual
  edits or a reformat.
* **Clearing a drive ("forget").** **Forget** dismisses that drive's record, and
  the record is what holds its songs: after clearing, they are no longer treated
  as belonging to another drive and may be delivered to a different stick again.
  This is the only thing that releases the guarantee — wiping or reformatting a
  stick does not, because the old record stays in `.state/drives.json`. Press
  **Forget** on the stale entry after a reformat (or when a stick is retired),
  then re-add songs to the new/empty drive. **Update list from this drive** only
  refreshes the record of the stick that is plugged in; it does not release
  another drive.

#### Repairing a stick that already has another drive's songs

A stick written by an older version of the app — or by another application — can
already contain songs that live on your other remembered drive. The guarantee
prevents new copies, but it cannot retroactively un-copy old ones. The **Remove
songs already on another drive** button under *Remembered drives* does that:

1. Plug in the stick and open the **USB** tab. Above the button the app reports,
   for example, **"3 songs here are already on Drive A and Drive B."** The
   button is enabled only when the count is above zero, so a clean stick shows
   *"No songs on this drive are also on another drive."*
2. Press it and confirm. The dialog repeats the count and the other drive(s):
   the files are deleted **from the inserted drive only** — they stay on the
   drive that should own them. Non-audio files (wallpapers, notes, other files)
   are never touched.
3. The status line reports how many files were removed and the capacity panel
   refreshes. The inserted drive's record is re-scanned, so the removed songs
   stop counting against it.

The comparison uses the app's remembered drives and follows the same memory
switch: with *Skip songs already added to my other drive* off, drives are treated
as independent and the button finds nothing to remove. If the *other* stick has
never been seen by this app, plug it in once and use **Update list from this
drive** (or fill it) first, otherwise its songs are not known and nothing can be
matched.

The same repair from the command line — report first, then apply:

```bash
# count shown in the panel (cross_drive_duplicates + cross_drive_owners)
curl -s localhost:8765/api/usb/capacity

# report only: which files would be removed (no writes)
curl -s -X POST localhost:8765/api/usb/dedupe \
     -H 'Content-Type: application/json' \
     -d '{"scope":"all-drives"}'

# delete only those song files from the inserted drive
curl -s -X POST localhost:8765/api/usb/dedupe \
     -H 'Content-Type: application/json' \
     -d '{"scope":"all-drives","apply":true}'
```

`scope` defaults to `this-drive`, which keeps the historical behaviour of
removing only extra copies of the same song *within* the inserted stick. The
cross-drive response also lists `duplicates`, `groups`, `owners` and the files
in `remove`; `owners` uses the same `[{label, songs}]` shape as the capacity
endpoint.

> **What counts as a duplicate?** The same artist + title (tags first, filename
> fallback) — exactly the identity used when the app first delivered the song.
> A file is removed from the inserted drive only when its key is recorded on
> another drive that has not been forgotten. Clearing that other drive releases
> its songs, after which the button treats them as free to deliver again.

Each successful *Add more songs*, *Rebuild drive*, *Remove duplicate songs* or
*Remove songs already on another drive* updates the record for the drive that is
plugged in.

For a full one-off clean-up (also removes duplicates):

```bash
# report only
.venv/bin/python scripts/dedupe_usb.py --usb /media/john/ACURA_TSX --output output --fill

# delete duplicates and top the drive back up to 700 unique songs
.venv/bin/python scripts/dedupe_usb.py --usb /media/john/ACURA_TSX --output output \
    --fill --order-file .dedupe/order.txt --apply --manifest .dedupe/dedupe.json
```

Existing songs are *moved* into place on the drive (metadata-only on FAT), so a
rebuild only writes the songs that are genuinely missing.

---

## Project layout

```
app/            FastAPI app: routes, SSE job manager, USB watcher
engine/         importer, resolver, transcoder, tagger, organizer, presets, usb, dedupe, transfer
scripts/        format_usb.sh (root helper for the TSX format), dedupe_usb.py (drive cleanup)
web/            single-page UI (index.html, app.js, style.css)
tests/          unit/integration tests
presets.yaml    editable target presets
run.sh          start script
```

---

## Notes / Phase 2

- v1 uses the CSV's own artist/album values (already correct) as metadata truth.
  MusicBrainz/AcoustID enrichment is a documented future step.
- Jobs are in-memory; restarting the server clears job history (output files and
  reports stay on disk).
- No AcoustID audio fingerprinting yet — local matching is title/artist fuzzy
  scoring plus embedded tags.
