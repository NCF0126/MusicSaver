# Reconciliation report — laptop-variant owned registry onto main

Branch: `reconcile/owned-onto-main`, created from `origin/main` (`a3c75d6`).
Source feature branch: `origin/laptop-variant` (`71b68a8`, a snapshot commit whose
parent is `a3c75d6`; its tree is the divergent local working copy).

The snapshot commit rewinds almost every shared file to an older state, so the
merge was done by extracting the one complementary feature and re-wiring it onto
main, not by merging the snapshot tree.

## Files changed

- `engine/owned.py:1-216` — new (taken verbatim from `origin/laptop-variant`).
  Durable `.state/owned.json` registry; keys are `engine.dedupe.song_key(artist,
  title)`, so a manifest row and a scanned file agree on identity. Atomic save,
  sorted keys, "load never raises" behaviour.
- `scripts/import_owned_csv.py:1-148` — new (verbatim). CLI/importer for CSV
  exports; accepts `artist`/`title`/`album` columns or a one-column `label`
  (`Artist - Title`); idempotent; `--dry-run`.
- `tests/test_owned.py:1-131` — new (verbatim). Registry merge/duplicate/
  identity/versioned-file/corrupt-file and CSV-importer tests.
- `tests/test_owned_api.py:1-109` — new (reconciliation-only). Asserts
  `GET /api/owned` shape and that `POST /api/library/add` unions the manifest
  with the on-disk scan: a track present both as a file and as a manifest row is
  skipped once, via the manifest branch, using the same `song_key`.
- `app/main.py:28` — import `owned` alongside `audio_quality`, `catalog`,
  `library`.
- `app/main.py:231-254` — `GET /api/health` now also returns `owned` (count) and
  new `GET /api/owned` returns `{count, sources, updated_at, path}` (the exact
  shape laptop-variant returns). The route loads the manifest off the event loop.
- `app/main.py:585-623` — `POST /api/library/add` loads the manifest and unions
  it with `_owned_index()` (main's existing scan helper — not duplicated). The
  manifest is checked first (`reason: "already owned"`, `source: "manifest"`),
  then the existing filesystem check (`reason: "already in library"`, kept
  unchanged so the existing public response shape/tests stay intact).
- `docs/OWNED-MANIFEST.md:1-68` — new (taken from `origin/laptop-variant`).
- `docs/REPORT.md:1-241` — new (taken from `origin/laptop-variant`; the Search-tab
  report it shipped alongside the manifest).
- `README.md:264-280` — short "Owned library manifest" section pointing at
  `docs/OWNED-MANIFEST.md`, `GET /api/owned` and the importer.
- `README.md:612-622` — project layout notes `engine/owned.py` and `docs/`.

## requirements-test.txt

Not ported as a file. Every entry is already covered by main's
`requirements-dev.txt`: `fastapi`, `uvicorn`, `mutagen`, `python-multipart`,
`sse-starlette` and `PyYAML` come from `-r requirements.txt`; `pytest` and
`httpx` are listed explicitly. Nothing was missing, so `requirements-dev.txt`
was left untouched (and not deleted).

## Laptop-variant changes deliberately NOT ported

- `engine/download.py` — main is strictly newer: PO-token (`bgutil`) wiring,
  `default,-tv` client ordering, `NoAudioFormatError` candidate skipping and the
  ranked-candidate download loop. The laptop copy is the older, simpler
  version. Porting it would regress main's YouTube bot-wall handling.
- `engine/presets.py` — main builds the Acura presets from `engine.audio_quality`
  (256 kbps perceptual ceiling, single source of truth). Laptop still hard-codes
  320/192. Main is better; nothing to port.
- `engine/transfer.py` — main has corrected capacity-budget wording (700-entry
  app budget vs. the 2010 TSX manual's published ceiling). No functional
  laptop-only change.
- `scripts/dedupe_usb.py` — main has the updated docstring wording only; no
  laptop-only behaviour.
- `run.sh` — main honours a `HOST` override; laptop hard-codes `127.0.0.1`.
  Main is a superset.
- `presets.yaml` — main's 256 kbps ceiling and explanatory comments are newer.
  Laptop's 320 kbps file would regress the quality policy.
- `requirements-test.txt` — see above; fully subsumed, not added.
- `curation_exclude.txt` — personal, 472-line local blocklist. `.gitignore`
  already excludes it in main; it contains no project feature, so it was not
  added.
- Laptop's copies of `README.md`, `app/main.py`, `web/*`, `app/jobs.py`,
  `tests/*`, etc. — older than main (they lack the library/quality/search UI and
  endpoints). Only main's versions were kept, with the owned wiring added.
- `.gitignore` — already identical; no change.

## Verification

```
$ env -u PYTHONPATH .venv/bin/python -m pytest -q
... (full output in the final report)
402 passed, 35 warnings in 69.50s (0:01:09)
```

`git ls-files | grep -E 'wg-|\.csv$|\.state/'` → no secrets/data tracked.

## Not verified

- The live 929-track `.state/owned.json` was not present in this clone (it is
  gitignored and belongs to the live copy), so the real laptop manifest was not
  read or exercised. All manifest behaviour was checked against throwaway
  `MUSICSAVER_STATE_DIR` fixtures.
- The real 929-row `library-export.csv` import was not run: the file is not in
  the repo, and `/home/john/MusicSaver-laptop` was left untouched as required.
- No real download/end-to-end job was run (`enable_download=true` would hit the
  network). The add path was verified only through `TestClient` with a stubbed
  `JobManager.start`.
- `/api/owned` and `/api/health` were exercised through FastAPI `TestClient`,
  not against a running uvicorn service.
- The `docs/REPORT.md` acceptance numbers/URLs are historical claims from the
  laptop snapshot and were not re-run; they are kept as project documentation,
  not as proof of this branch.
- Guesswork: pairing `OWNED-MANIFEST.md` and `REPORT.md` under `docs/` is a
  judgement call (the task allowed either root or `docs/`; `docs/` did not
  exist, so it was created). The exact wording of the README pointer section is
  new prose, not copied from laptop-variant.
