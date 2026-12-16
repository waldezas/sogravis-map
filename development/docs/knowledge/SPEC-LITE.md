# SPEC-LITE: Music Explorer

Maps a personal music library for video editing: one CSV to filter, one interactive
similarity map. `MUSIC_DIR` comes from `user_data/config/.env`. Single local user, Windows.

## Success criteria

1.  One command writes `user_data/maps/current/clap_ranked.csv` + `user_data/maps/current/explorer.html`; `start.bat` opens the
    last map in the default browser with a settings dialog (scan is user-triggered); state
    lives in `user_data/cache/` and `user_data/analysis/`; `--check` validates read-only and exits non-zero on breaches.
2.  One CSV row per embedded track.
3.  Fixed column order with a `z:` and `cos:` column per group (33 columns for the preset); `new_since_scan` last.
4.  Custom groups use all qualifying rule matches, strongest first, or `Ungrouped`.
    With the six-group preset: max 3 tags, first = highest-z allowed mood,
    extras need `z >= 0.5` and raw `>= 0.08`; Christmas only from the file-name keyword and
    threshold-exempt; no `Uncertain`.
5.  `explorer.html` opens from `file://`: every row renders, search/vocals/mood/sort/play/
    zoom/pan work, no console error; when the local server is running, the page can attach
    to it for settings and "Select in Explorer"; otherwise it remains a standalone map.
6.  Second run with unchanged library: `Embedded 0 new tracks`, no audio re-read.
7.  Changing model/sample rate/clip length/clip count rebuilds the cache with a visible line.
8.  `MUSIC_DIR` unset exits with an actionable message, no traceback; no absolute library
    path in tracked source.
9.  Embeddings are not degenerate: mean pairwise audio cosine < 0.95.
10. Corrupt files are `Skipped:` without aborting; `<2` usable tracks exits clearly.
11. Without `user_data/analysis/essentia_tags.json` the run still succeeds with `tag_source = clap`;
    with it, `essentia`, or a printed fallback count.
12. The tool never creates/moves/renames/deletes inside `MUSIC_DIR`; application state writes are confined to `user_data/`; a `move_*` file in the current map directory fails `--check`. Registered extra
    folders are read-only too. The local server reveals a path (shell API) only when it is
    in the CSV and inside `MUSIC_DIR` or a registered extra folder. Folder changes
    preserve unrelated keys in `user_data/config/.env`.
13. `python -m unittest discover -s development/tests` exits 0; stdlib `unittest`, no added dependency,
    no model/GPU/external network/audio; legacy integration checks may skip without cached state.
14. Paths self-heal each run: moved/renamed tracks keep embeddings and evidence keys;
    matching requires a unique `(name, size)` or `(size, mtime_ns)` on both sides, never a
    guess; one `Library: ...` summary line; a stale cache schema is migrated or rebuilt.
    Extra-folder evidence is keyed by absolute path (`EXTRA_MUSIC_DIRS` in `user_data/config/.env` is the list).
15. Map operations are always user-triggered. **Update Map** applies mood edits and
    incrementally includes new or changed tracks while preserving existing coordinates
    where possible. New tracks without Essentia tags promote Update Map to
    **Smart Rebuild** and reload the published map automatically. Removal-only
    Update Map skips the tagger. **Smart Rebuild** recalculates all coordinates while reusing valid
    Essentia tags and CLAP embeddings. **Full Rebuild** forces audio analysis and recalculates
    the full layout. Unchanged files reuse cached results; Stop keeps the last published
    artifacts. Without WSL/the tagger, analysis falls back to CLAP with a log line. The map
    only hints when the library changed; it never starts an operation by itself.
16. Zones: Ward on the 2-D map cut at n/35 and n/10 (clamped, >=5 per sub-zone), so
    sub-zones nest; names scored by share-in-cluster minus share-in-library (plus the
    80/60 vocal type), duplicates get the dominant mood; faint outlines and haloed
    labels, zone names fade to sub-zone names on zoom, overlaps hide the smaller; HTML
    payload only (CSV stays 33 columns), every track in exactly one zone, deterministic.

## Constraints

- Windows + PowerShell; `runtime\venv\Scripts\python.exe`; CUDA when available, CPU must work.
- `laion/larger_clap_music_and_speech` only (`larger_clap_music` is degenerate).
- CLAP audio window fixed at 10 s; coverage via `CLAP_CLIPS` (1-12, default 6).
- `.env` holds `MUSIC_DIR`, `CLAP_MODEL`, `CLAP_CLIPS` (+ thresholds); `.env` ignored.
- The folder is never evidence; labels come from audio and, when named, the file name.
- MTG/Essentia weights are CC BY-NC-SA 4.0: personal, non-commercial use only.
- `.py` files use CRLF; `user_data/maps/current/` is generated and `user_data/analysis/` is input.

## Non-goals

- No moving, renaming, sorting, or folder proposals. No move plan, no apply step.
- No `Uncertain` bucket.
- No cloud, multi-user, auth, or monetisation.
- No audio transcoding, waveform editing, or DAW features.
- No formats outside `.mp3 .wav .flac .m4a .ogg`.
- No claim that UMAP axes or map positions are stable across runs/config changes.
