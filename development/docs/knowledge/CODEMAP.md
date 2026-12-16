# Code map

| Entry point | Responsibility |
|---|---|
| `start.bat` → `app.backend.launcher` | Open the local map and start the loopback helper; reuse the existing map when present |
| `app/backend/server.py` | Scan stages, drift notices, profile and override operations, map transfer, native Explorer and folder picker |
| `app/core/user_paths.py`, `app/core/paths.py` | Storage modes, verified migration and canonical source/state locations |
| `app/core/explorer.py` | `scan_sources`, `reconcile`, `load_cache`, `embed_all`, `analyze`, `anchored_layout`, `zones`, `write_build_outputs`, `check_artifacts` |
| `app/core/library_groups.py` | Mood rule validation, built-in preset, grouping and addition history |
| `app/core/portable_map.py` | Versioned map export/import and content-based track resolution |
| `app/analysis/tagger/` | Linux Essentia setup, incremental tagging and evidence reuse |
| `app/frontend/templates/explorer.html` | `file://` map, playback, settings, profiles and track actions; embedded `DATA` is generated |
| `development/tests/` | Unit, local HTTP and artifact fixtures |
| `windows-installer/Build-Installer.bat` | Small online setup ZIP; recipient installs a private Windows venv and a dedicated WSL Essentia distro |

Search by function name before reading `app/core/explorer.py`. Coordinates
live in `user_data/maps/coordinates/`, generated artifacts in
`user_data/maps/current/`, portable copies in `user_data/exports/`, and vectors
in `user_data/cache/`. See `SPEC-LITE.md` for expected behavior.
