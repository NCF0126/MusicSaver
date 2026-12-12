# Owned library — the 929 tracks from the laptop

Written 2026-12-09. Read this before importing any playlist or adding from the
Search tab, or you will re-download songs you already own.

## What is registered

929 tracks, imported from the VLC media library export taken off the laptop
before it died:

- Source file: `.state/vlc_ml_new.xspf` (929 unique `file:///home/john/MusicSaver/output/All Songs/...` entries)
- Converted manifest: `library-export.csv` (929 rows: label, artist, title, album, track, duration_ms, path)
- Registry: `.state/owned.json` — `{"version": 1, "tracks": [{"song_key", "artist", "title", "album", "source"}]}`
- Source label: `vlc-xspf-2026-11-28`

`owned.json` is keyed by `engine.dedupe.song_key(artist, title)`, the same
identity the pipeline, the USB code and `/api/library/add` already use. That is
the whole point: the manifest and a real scanned file resolve to the same key,
so the two checks cannot disagree.

## Current state of the audio

The registry is a **manifest, not the files**. All 929 paths point at
`/home/john/MusicSaver/output/All Songs`, which does not exist on this server —
the audio is still on the laptop. Nothing will play from here until the files
are copied over; the registry only prevents duplicates.

When the laptop returns:

```bash
rsync -av --info=progress2 john@<laptop>:'~/MusicSaver/output/All Songs/' \
      /home/john/MusicSaver-laptop/output/All\ Songs/
```

The files and the manifest then overlap by design. `song_key` matching means
nothing is duplicated and `--force` is not needed.

## How to check or extend it

```bash
# count + sources
curl -s http://127.0.0.1:8765/api/owned

# add another CSV export (idempotent: re-running reports duplicates, not errors)
./.venv/bin/python scripts/import_owned_csv.py other-export.csv --source <label>

# preview without writing
./.venv/bin/python scripts/import_owned_csv.py other-export.csv --source <label> --dry-run
```

`--source` is a free-text label that records where a batch came from, so a
future audit can tell the laptop export apart from an SSD export or a Spotify
CSV. Do not reuse a label for a different source.

## Verification performed

- `pytest -q` → 308 passed.
- First import → `added=929 duplicate=0 skipped=0 total=929`.
- Second import → `added=0 duplicate=929 skipped=0 total=929`.
- `POST /api/library/add` with `16yrold & KILLY – No Romance` (present only in
  the manifest, no file on disk) → `accepted: 0`, `reason: "already owned"`,
  `source: "manifest"`. `force: true` still overrides.

## Service

`~/.config/systemd/user/musicsaver.service` — `HOST=0.0.0.0 PORT=8765`, linger
enabled, `Restart=on-failure`. LAN `http://10.53.0.10:8765`, Tailscale
`http://100.71.74.126:8765`.
