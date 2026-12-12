# MusicSaver

[![tests](https://github.com/NCF0126/MusicSaver/actions/workflows/tests.yml/badge.svg)](https://github.com/NCF0126/MusicSaver/actions/workflows/tests.yml)

Local web app that turns a CSV export of a music library into car-ready audio:
it matches each row to a real audio file, transcodes it to a target format, writes
head-unit-safe metadata, and organizes the result into a clean folder tree.

Built for a **2011 Acura TSX** (2nd-gen CU2) USB audio system, with a general
preset system so the same pipeline can target other formats.

---

## What it does

1. **Find music.** Search the iTunes/Deezer catalogue (30-second previews) or
   your local library, preview a track in the browser, and add the picks to the
   queue. You can also **import** a CSV library export (Spotify, Apple Music,
   iTunes, or generic); columns are auto-detected (`name`/`title`, `artist`,
   `album`, `track number`, …).
2. **Resolve** each row to a concrete audio file:
   - first against a local music folder (fuzzy match on filename + embedded tags),
   - optionally via the built-in `yt-dlp` downloader for tracks not found locally.
3. **Choose the playback target and audio quality.** Pick USB flash drive or
   iPhone/iPod, then use the one-click best-audible setting or any combination
   that target can play. The target matrix and perceptual policy reject
   incompatible, lossless and inaudible settings (see
   [Audio quality](#audio-quality--and-why-the-list-stops-where-it-does)).
4. **Transcode** to that target with `ffmpeg`.
5. **Tag** the file with correct title/artist/album/track metadata.
6. **Organize** into `Artist/Album/NN - Title.ext` and write a pass/fail report.

The server binds `127.0.0.1`; no account data or library metadata is uploaded.
Only the optional network features leave the machine: catalogue search queries
go to iTunes/Deezer, previews are proxied from their CDNs, and downloads fetch
from YouTube.

---

## Requirements

- Python 3.11+ (CI uses 3.13)
- `ffmpeg` / `ffprobe` on `PATH` (tested with 7.1.x)
- Python packages, pinned in `requirements.txt`: `fastapi`, `uvicorn`,
  `mutagen`, `python-multipart`, `sse-starlette`, `PyYAML`, `yt-dlp`
- `requirements-dev.txt` adds `pytest` and `httpx` for the test suite

The commands below create a `.venv` with `--system-site-packages` so it inherits
the system packages.

---

## Clone and run from GitHub

Prerequisite: `ffmpeg` and `ffprobe` on `PATH` (on Debian/Ubuntu:
`sudo apt-get install ffmpeg`).

```bash
git clone https://github.com/NCF0126/MusicSaver.git
cd MusicSaver
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements-dev.txt
./run.sh
```

Open <http://127.0.0.1:8765>. `run.sh` starts uvicorn on `127.0.0.1:8765`; set
`PORT` to change the port:

```bash
PORT=9000 ./run.sh
```

**Tests:**

```bash
.venv/bin/python -m pytest -q
```

`run.sh` needs the `.venv` created above (it runs `.venv/bin/python`). Running
from an existing checkout is the same: create `.venv` once, then `./run.sh`.

---

## The 2011 Acura TSX preset

Selected by default: `acura-tsx-2011` — **2011 Acura TSX (USB, MP3 256)**.

| Property | Value |
|---|---|
| Container / codec | MP3 / `libmp3lame` |
| Bitrate | CBR **256 kbps** (the perceptual ceiling for this equipment) |
| Sample rate / channels | 44,100 Hz / stereo |
| Tags | **ID3v2.3 + ID3v1.1** (not v2.4) |
| Folder template | `{artist}/{album}` |
| Filename template | `{track_number:02d} - {title}` |
| Filename safety | ASCII-folded, illegal chars stripped, ≤60 chars |
| USB file cap warning | 700 entries (app safety budget; see below) |

**How the car actually plays this:** the 2011 TSX reads MP3/WMA/AAC files from a
**FAT32** USB flash drive plugged into the USB port, and displays the
title/artist/album from the ID3 tags. The 2010 TSX navigation manual for the same
CU2 navigation/audio unit lists the USB limit as **up to 700 folders or up to
15,000 files**; the 2011 manual omits that table but documents the same
MP3/WMA/AAC format set and the same iTunes-only AAC caveat. MusicSaver therefore
keeps a deliberately conservative **700-entry** budget (songs + folders + other
files) instead of claiming that 700 is the hardware's published file limit. The
car's internal hard-drive audio only records **audio CDs ripped in-car**; you do
not copy MP3s onto that HDD directly. Format the USB stick as FAT32, copy the
output tree onto it, plug it in.

**Lossless is not a USB option.** The unit does not play FLAC, ALAC or WAV from
USB. The 2011 Tech Package's true high-resolution path is its **DVD-Audio / DTS
CD** player (the Acura/ELS Surround system), not the USB port; MusicSaver does
not author those discs, so it does not pretend that a USB FLAC file would use the
ELS system's full resolution.

ID3v2.3 is deliberate — the 2010-era Honda/Acura head units misread ID3v2.4
UTF-8 frames, which shows up as blank or garbled metadata. Both v1 and v2 tags
are written so the unit always has a fallback.

A conservative fallback, `acura-tsx-2011-safe`, uses MP3 192 kbps for head
units that choke on 256 kbps.

`presets.yaml` also keeps the older CLI presets (`mp3-128/192/256/320`,
`wma-192`, `aac-256`, `flac`) for command-line back-compat. The quality chooser
never offers `mp3-320` or `flac`: they are measurably larger and not audibly
better (see the next section). Edit `presets.yaml` to add or tune a preset,
then restart.

### USB flash drive vs. iPhone / iPod

The 2011 TSX Tech Package has two different playback paths, so the quality
chooser now asks which one you are preparing for. The server enforces each
target's matrix; the UI only renders combinations that target can actually play.

| | USB flash drive | iPhone / iPod (USB adapter cable) |
|---|---|---|
| Who decodes | the car's head unit | the iPhone; the car controls it |
| Best audible choice | **MP3 256 kbps / 44.1 kHz** | **AAC 256 kbps / 44.1 kHz** |
| Also playable | AAC (with the manual's iTunes caveat), WMA | MP3 |
| Not playable / hidden | FLAC, ALAC, WAV; MP3 320 and other inaudible tiers | WMA; ALAC is playable but hidden as an inaudible size increase |
| Sync | the app can copy the output tree to a FAT32 stick | convert, then add the files to the iPhone's Music library with Finder (macOS) or iTunes (Windows); the app cannot write to the phone |

**iPhone notes.** The 2011 TSX press release lists USB connectivity for a
compatible iPod, iPhone or USB mass-storage device, and the owner's manual
documents the iPod/iPhone path. The phone decodes the audio, so the car's
"only AAC recorded with iTunes is guaranteed" caveat does not apply to AAC on
this path; MP3 also works. Modern Lightning iPhones need Apple's
Lightning-to-30-pin adapter to use the car's 30-pin cable; USB-C iPhones need a
USB-C-to-30-pin adapter and are not officially listed for this 2011 head unit.
The iPhone can decode ALAC, but through this link it is not audibly better than
AAC 256 and uses about three times the space, so ALAC is not offered. The app
prepares the files; you perform the Finder/iTunes sync yourself.

---

## Audio quality — and why the list stops where it does

MusicSaver only offers formats and rates that make an audible difference on car
and headphone playback. Every selectable option is lossy, stereo, 16-bit and
capped at 48 kHz. There is deliberately **no bit-depth selector**: 16-bit already
exceeds the dynamic range of this equipment.

| Codec / container | Bitrates | Sample rates |
|---|---|---|
| MP3 (`libmp3lame`, `.mp3`) | 128, 192, **256** kbps | 44.1, 48 kHz |
| AAC (`aac`, `.m4a`) | 128, 192, **256** kbps | 44.1, 48 kHz |
| WMA 2 (`wmav2`, `.wma`) | 128, **192** kbps | 44.1 kHz |

**Best audible mode.** The Convert tab's “Best audible quality for this target”
checkbox (on by default) selects the target's highest audibly transparent
setting in one click and disables the individual selects while it is on:
MP3 256/44.1 for USB, AAC 256/44.1 for iPhone. Uncheck it to choose any other
codec/bitrate/sample-rate the selected target can play; the server rejects
target-crossing combinations such as WMA on the iPhone with HTTP 400.

**Why the numbers stop here.** The TSX Tech USB decoder actually accepts MP3 up
to 320 kbps, AAC up to 256 kbps and WMA up to 320 kbps; the iPhone can decode
ALAC. None of those higher settings is audibly better than 256 kbps MP3/AAC on
this equipment, and every one of them makes the file larger. They are therefore
listed as hidden rather than offered, including in `GET /api/audio/options`.
The 2011 model's acoustic windshield, thicker side glass and extra sound
deadening make the cabin quieter, but the extra bits still sit below the
road/cabin noise floor through the ELS system's USB/iPhone stereo lossy path.
The one
exception is the car's DVD-Audio/DTS CD player, which is a disc format the app
does not write; USB and iPhone playback are stereo, lossy paths.

`GET /api/audio/options` returns one matrix per target under `targets`, plus the
policy statement and the list of options that are **not** offered with the
reason for each. Add `?target=iphone` to make the iPhone matrix the top-level
`codecs` block.

- **MP3 320 kbps** — blind listening finds it identical to 256 kbps, for files
  about 25% larger.
- **FLAC / ALAC (lossless)** — USB cannot play either; on the iPhone path ALAC
  is several times larger with no audible benefit over 256 kbps AAC through the
  TSX link.
- **WAV (uncompressed)** — roughly 10× the size of the same song at 256 kbps and
  audibly no different.
- **24-bit depth** — 16-bit already exceeds the dynamic range of the playback
  equipment; 24-bit only adds file size.
- **88.2–192 kHz sample rates** — content above 48 kHz is ultrasonic, cannot be
  heard, and is downsampled on playback.
- **More than 2 channels (5.1/surround)** — every head unit and headphone set
  downmixes to stereo, so the extra channels are discarded.
- **Mono (1 channel)** — collapses the stereo image; stereo costs nothing extra
  at these bitrates.

A custom selection is validated against the target's matrix: `POST /api/jobs`
accepts `target`, `codec`, `bitrate_kbps` and `sample_rate` form fields, and
`POST /api/library/add` accepts a `quality` object with the same keys
(`target`, `codec`, `bitrate_kbps`, `sample_rate`). Anything outside the matrix
(MP3 320, lossless, >48 kHz, mono/surround) or unplayable on the selected
target (WMA on iPhone, for example) is rejected with HTTP 400 and an explanation
rather than silently downgraded. When a named `preset` is supplied together with
an explicit `target`, the preset is checked against that target too.

The advanced presets in `presets.yaml` (`mp3-320`, `flac`) still exist for
command-line back-compat, but the quality chooser never offers them.

---

## Search & preview

There are two search sources: catalogue results can be added to the library
through the normal job path, while local-library results are for finding and
previewing songs that are already on disk.

**Catalogue search.** `GET /api/search?q=<query>&limit=20` (limit 1–50) searches
iTunes first and falls back to Deezer when iTunes returns no usable rows or
errors. Results are provider-neutral rows (`id`, `title`, `artist`, `album`,
`duration_s`, `artwork_url`, `preview_url`, `source`, …). Previews are the
providers' ~30-second clips, streamed through the server by
`GET /api/preview?src=<preview_url>`:

- an SSRF guard allows only `https` URLs on `itunes.apple.com`, `mzstatic.com`,
  `deezer.com` and `dzcdn.net` (including their subdomains); non-HTTPS schemes,
  userinfo, look-alike hosts and redirects to other hosts are rejected;
- the browser's `Range` header is passed through, so seeking in a preview works;
- the remote URL is never exposed to the browser and signed query strings are
  redacted from the logs.

**My library.** `GET /api/library/search?q=<query>&root=<folder>&limit=50`
searches audio files already on disk (default root: the `output/` folder,
`limit` 1–100). It matches titles, artists, albums and relative paths using the
same normalization as the rest of the app, returns `total` alongside the page,
and returns HTTP 404 when `root` does not exist (so the UI can distinguish a
missing folder from zero matches). Each row carries an `audio_url` built from
the path-safe preview endpoint.

`GET /api/library/preview?root=<folder>&path=<relative path>` streams one local
audio file for playback. Only audio extensions are served; the resolver rejects
absolute paths, `..` traversal, null bytes, directories, non-audio files and
symlinks that escape `root`. Starlette's `FileResponse` answers `Range`
requests (HTTP 206), so seeking works, and the response is sent with
`Cache-Control: no-store`. The index is cached for 60 seconds and invalidated
when a library clean run changes the tree.

Add selected rows with `POST /api/library/add` — pass `quality`
(`{target, codec, bitrate_kbps, sample_rate}`) to use a custom quality instead
of a named preset.

## Owned library manifest

Scanning `output/` only knows about audio files that are on this machine. When
the library also lives on an offline laptop, a download would duplicate songs
whose files are elsewhere. `engine/owned.py` keeps a small durable manifest in
`.state/owned.json` (independent of the filesystem) and
`scripts/import_owned_csv.py` loads an export into it:

```bash
./.venv/bin/python scripts/import_owned_csv.py export.csv --source <label>
```

`GET /api/owned` reports `count`, `sources`, `updated_at` and the manifest
`path`. `POST /api/library/add` unions the manifest with the on-disk scan,
matching both through `engine.dedupe.song_key`, so a file on disk and a
manifest row for the same track are recognised as already owned. See
[docs/OWNED-MANIFEST.md](docs/OWNED-MANIFEST.md).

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

**Never commit a config.** `engine/wg-*.conf` and `wireguard/` are listed in
`.gitignore`; your real WireGuard configs live in
`~/.config/musicsaver/wireguard/` (or the folder given by `MUSICSAVER_VPN_DIR`)
and are never part of the repository. CI fails the build if any `*.conf` file is
tracked (`git ls-files '*.conf'` must be empty).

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
# from the repository root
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
   700-entry budget, and names files case-insensitively so two different songs
   can't overwrite each other on FAT32.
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
5. **Every entry counts.** MusicSaver applies its conservative **700-entry**
   budget to the total number of directory entries: songs **+ folders + any
   other file** (car wallpapers, notes). A stick with 8 pictures and 7 Disc
   folders therefore tops out at **685 songs** (685 + 7 + 8 = 700).

> **Manual limit vs. app budget.** The 2010 TSX navigation manual for the same
> CU2 audio/navigation unit lists up to **700 folders or 15,000 USB files**; the
> 2011 manual documents the same formats but omits that table. MusicSaver keeps
> a much stricter **700-entry** budget, a **255-folder** cap and **99 songs per
> `Disc NN`** folder. Those are deliberate app layout/safety choices for cheap
> flash and the head unit's indexer, not the manual's published ceilings. If you
> need the full 15,000-file capacity, the transfer budget itself must change;
> editing this paragraph alone would not do it.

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

The app remembers which songs are on which stick, so a playlist larger than the
app's 700-entry budget can be spread over two (or more) drives without overlap.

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

## HTTP API

The web UI is a client of the same JSON API the command line can use. FastAPI's
interactive docs are at <http://127.0.0.1:8765/docs>.

| Area | Endpoints |
|---|---|
| Health / presets / quality | `GET /api/health`, `GET /api/presets`, `GET /api/audio/options` (optional `?target=usb\|iphone`) |
| Catalogue search | `GET /api/search?q=&limit=`, `GET /api/preview?src=` |
| Local library | `GET /api/library/search?q=&root=&limit=`, `GET /api/library/preview?root=&path=`, `POST /api/library/add`, `POST /api/library/clean` |
| Jobs | `POST /api/jobs`, `GET /api/jobs`, `GET /api/jobs/{job_id}`, `POST /api/jobs/{job_id}/halt`, `GET /api/jobs/{job_id}/report`, `GET /api/jobs/{job_id}/events` (SSE) |
| USB | `GET /api/usb`, `GET /api/usb/events`, `GET /api/usb/capacity`, `POST /api/usb/fill`, `POST /api/usb/dedupe`, `POST /api/usb/transfer`, `POST /api/usb/format`, `POST /api/usb/format/stream` |
| Remembered drives | `GET /api/drives`, `POST /api/drives/preference`, `POST /api/drives/rescan`, `DELETE /api/drives` |
| VPN rotation | `GET /api/vpn/status`, `POST /api/vpn/import`, `POST /api/vpn/rotate` |
| Curation / preview a CSV | `POST /api/curate`, `POST /api/inspect` |

---

## Project layout

```
app/            FastAPI app: routes, SSE job manager, USB watcher
engine/         conversion pipeline: importer, resolver, download, transcoder,
                tagger, organizer, usb, dedupe, transfer
  audio_quality.py  perceptual format/bitrate/sample-rate matrix and policy
  library.py        local library index, search and path-safe preview resolver
  owned.py          durable owned-track manifest (works without the audio)
  catalog.py        iTunes/Deezer catalogue search and preview policy
  presets.py        target presets, including the Acura TSX preset
scripts/        format_usb.sh (root helper for the TSX format), dedupe_usb.py (drive cleanup)
web/            single-page UI (index.html, app.js, style.css)
tests/          unit/integration tests
docs/           owned-manifest guide and the Search-tab report
presets.yaml    editable target presets
run.sh          start script
requirements.txt / requirements-dev.txt   runtime / test dependencies
.github/workflows/tests.yml               CI: pytest plus the no-committed-.conf guard
```

---

## Notes / Phase 2

- v1 uses the CSV's own artist/album values (already correct) as metadata truth.
  MusicBrainz/AcoustID enrichment is a documented future step.
- Jobs are in-memory; restarting the server clears job history (output files and
  reports stay on disk).
- No AcoustID audio fingerprinting yet — local matching is title/artist fuzzy
  scoring plus embedded tags.
