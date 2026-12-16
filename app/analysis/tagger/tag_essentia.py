#!/usr/bin/env python3
"""
ESSENTIA TAGGER (runs inside WSL2 / Linux, not native Windows)

Reads MUSIC_DIR from user_data/config/.env, runs the MTG Essentia TensorFlow models
over every track, and writes user_data/analysis/essentia_tags.json.

Why a sidecar: Essentia has no Windows wheels. This script only produces raw
model evidence. explorer.py stays the single tool that builds the CSV and the
map, and consumes this JSON when it exists.

Models used (all Discogs-EffNet embeddings):
  mtg_jamendo_moodtheme  56 mood/theme labels (calm, epic, christmas, ...)
  mtg_jamendo_genre      87 genre labels
  genre_discogs400      400 Discogs styles
  mtg_jamendo_instrument 40 instruments
  voice_instrumental      2 classes (voice / instrumental)

Run from the project root:
  ~/.venvs/essentia/bin/python -m app.analysis.tagger.tag_essentia
  ~/.venvs/essentia/bin/python -m app.analysis.tagger.tag_essentia --limit 5
  ~/.venvs/essentia/bin/python -m app.analysis.tagger.tag_essentia --report
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from app.analysis.tagger.evidence_reuse import reuse_relocated
from app.core.paths import PROJECT_ROOT as REPO

# Silence TensorFlow before it is imported. The bundled TF is built for CUDA 11,
# which WSL usually lacks; pointing it at the CPU keeps the logs readable.
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")

import numpy as np  # noqa: E402

try:
    import essentia  # noqa: E402
except ModuleNotFoundError:
    sys.exit(
        "Essentia is not installed for this Python.\n"
        "Essentia only runs on Linux - use WSL2:\n"
        "  wsl -d Ubuntu\n"
        "  cd <project root under /mnt>\n"
        "  bash app/analysis/tagger/setup_wsl.sh\n"
        "  ~/.venvs/essentia/bin/python -m app.analysis.tagger.tag_essentia\n"
        "Guide: development/docs/guides/essentia.md"
    )

# Essentia prints one line per audio patch; a 4-minute track is ~240 patches.
# Set this before importing essentia.standard, which logs on import.
essentia.log.infoActive = False
essentia.log.warningActive = False

import essentia.standard as es  # noqa: E402

DEFAULT_MODELS = Path.home() / ".cache" / "essentia-models"

EXTS = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aiff", ".aif"}
SAMPLE_RATE = 16000

# Local model layout, produced by app/analysis/tagger/setup_wsl.sh
FEATURE_STEM = "feature/discogs-effnet-bs64-1"
HEADS = {
    "moodtheme": "heads/mtg_jamendo_moodtheme/mtg_jamendo_moodtheme-discogs-effnet-1",
    "genres": "heads/mtg_jamendo_genre/mtg_jamendo_genre-discogs-effnet-1",
    "styles": "heads/genre_discogs400/genre_discogs400-discogs-effnet-1",
    "instruments": "heads/mtg_jamendo_instrument/mtg_jamendo_instrument-discogs-effnet-1",
    "voice": "heads/voice_instrumental/voice_instrumental-discogs-effnet-1",
}

# How many labels to keep for the wide label sets. Mood/theme is stored in full
# because it is the core signal explorer.py maps onto the user's categories.
TOP_K = {"genres": 10, "styles": 10, "instruments": 8, "moodtheme": 10, "voice": 2}
# Heads small enough to keep in full. The wide ones keep only their top-K, which
# cuts the JSON from ~20 KB to ~3 KB per track.
FULL_HEADS = {"moodtheme", "voice"}


# ----------------------------- CONFIG -----------------------------
def parse_env(path: Path) -> dict:
    out = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip().strip('"').strip("'")
        out[key.strip()] = os.path.expandvars(val)
    return out


def to_wsl_path(value: str) -> str:
    """Windows library path -> /mnt/c/... (no-op if already POSIX)."""
    value = value.strip().strip('"')
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", value)
    if m:
        return "/mnt/%s/%s" % (m.group(1).lower(), m.group(2).replace("\\", "/"))
    return value.replace("\\", "/")


def rel_key(path: str, root: str) -> str:
    """Stable, portable key: forward-slash path relative to MUSIC_DIR."""
    return os.path.relpath(path, root).replace(os.sep, "/")


def extra_key(path: str) -> str:
    """Windows-style absolute key for a file outside MUSIC_DIR.

    explorer.py matches extras on their absolute path, so the tagger must write
    the same shape (a drive-letter absolute path), not the WSL mount path.
    """
    if path.startswith("/mnt/") and len(path) > 6 and path[5].isalpha() and path[6] == "/":
        return path[5].upper() + ":" + path[6:]
    return path


def extra_folders(value: str) -> list[str]:
    """Parse the shared semicolon-separated list of configured folders."""
    out = []
    for item in value.split(";"):
        item = item.strip().strip('"').strip("'")
        if item:
            out.append(item)
    return out


# ----------------------------- MODELS -----------------------------
def load_model_spec(stem: Path):
    """Read the metadata JSON for the real node names, not guessed ones."""
    meta = json.loads(stem.with_suffix(".json").read_text(encoding="utf-8"))
    schema = meta["schema"]
    inp = schema["inputs"][0]["name"]
    preds = [o for o in schema["outputs"] if o.get("output_purpose") == "predictions"]
    out = (preds or schema["outputs"])[0]["name"]
    return inp, out, meta.get("classes", [])


class Tagger:
    def __init__(self, models: Path):
        self.models = models
        self.feature = es.TensorflowPredictEffnetDiscogs(
            graphFilename=str(stem_file(models / FEATURE_STEM)),
            output="PartitionedCall:1",
        )
        self.heads = {}
        for name, rel in HEADS.items():
            stem = models / rel
            inp, out, classes = load_model_spec(stem)
            self.heads[name] = (
                es.TensorflowPredict2D(
                    graphFilename=str(stem_file(stem)), input=inp, output=out
                ),
                classes,
            )

    @staticmethod
    def fingerprint(models) -> dict:
        fp = {"sample_rate": SAMPLE_RATE, "version": 2}
        for name, rel in HEADS.items():
            pb = stem_file(models / rel)
            fp[name] = pb.stat().st_size
        fp["feature"] = stem_file(models / FEATURE_STEM).stat().st_size
        return fp

    def tag(self, path: str) -> dict:
        audio = es.MonoLoader(filename=path, sampleRate=SAMPLE_RATE)()
        duration = len(audio) / SAMPLE_RATE
        if duration < 1.0:
            raise ValueError("track shorter than 1 s")
        emb = self.feature(audio)
        if len(emb) == 0:
            raise ValueError("no analysable patches")
        rec = {
            "duration": round(duration, 2),
            "patches": int(len(emb)),
        }
        for name, (algo, classes) in self.heads.items():
            probs = algo(emb).mean(axis=0)          # average over the track
            order = np.argsort(-probs)
            top = [[classes[i], round(float(probs[i]), 4)] for i in order[: TOP_K[name]]]
            rec["top_" + name] = top
            if name in FULL_HEADS:
                rec[name] = {classes[i]: round(float(probs[i]), 4)
                             for i in range(len(classes))}
            else:
                rec[name] = {label: prob for label, prob in top}
        rec["mood"] = rec["top_moodtheme"][0][0] if rec["top_moodtheme"] else ""
        rec["mood_score"] = rec["top_moodtheme"][0][1] if rec["top_moodtheme"] else 0.0
        rec["genre"] = rec["top_genres"][0][0] if rec["top_genres"] else ""
        rec["genre_score"] = rec["top_genres"][0][1] if rec["top_genres"] else 0.0
        rec["voice_score"] = rec["voice"].get("voice", 0.0)
        return rec


def stem_file(stem: Path) -> Path:
    """stem with .pb appended (model files are stored as <name>.pb)."""
    pb = stem.with_suffix(".pb")
    return pb


def require_models(models: Path):
    missing = []
    for stem in [FEATURE_STEM, *HEADS.values()]:
        for ext in (".pb", ".json"):
            p = models / (stem + ext)
            if not p.exists():
                missing.append(str(p))
    if missing:
        print("Missing model files:")
        for m in missing[:6]:
            print("  ", m)
        print("\nRun the setup script first:  bash app/analysis/tagger/setup_wsl.sh")
        sys.exit(2)


# ----------------------------- I/O -----------------------------
def find_tracks(root: str) -> list[str]:
    found = []
    for dirpath, _, names in os.walk(root):
        for n in names:
            if os.path.splitext(n)[1].lower() in EXTS:
                found.append(os.path.join(dirpath, n))
    return sorted(found)


def track_duration(path, ffprobe):
    """Read the container duration without decoding the audio a second time."""
    if not ffprobe:
        return "duration unavailable"
    try:
        probe = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", os.path.abspath(path)],
            capture_output=True, text=True, check=True, timeout=5)
        seconds = float(probe.stdout.strip())
        if math.isfinite(seconds) and seconds >= 0:
            minutes, seconds = divmod(int(seconds), 60)
            hours, minutes = divmod(minutes, 60)
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return "duration unavailable"


def save(out_path: Path, payload: dict):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(out_path)


def enrich_legacy_sizes(tracks, user_data):
    """Recover verified legacy sizes from the existing schema-2 embedding cache."""
    cache = user_data / "cache" / "embeddings.npz"
    if not cache.is_file():
        return
    try:
        with np.load(cache, allow_pickle=False) as data:
            if int(data["schema"].item()) != 2:
                return
            cached = [(to_wsl_path(str(path)).replace("\\", "/"),
                       int(mtime_ns) / 1e9, int(size))
                      for path, mtime_ns, size in zip(
                          data["paths"], data["mtimes"], data["sizes"])]
            candidates = {}
            uses = {}
            for key, record in tracks.items():
                if not isinstance(record, dict) or "size" in record:
                    continue
                norm = to_wsl_path(key).replace("\\", "/").casefold()
                absolute = norm.startswith("/")
                matches = [i for i, (path, mtime, _) in enumerate(cached)
                           if record.get("mtime") == mtime and
                           (path.casefold() == norm if absolute else
                            path.casefold().endswith("/" + norm))]
                candidates[key] = matches
                for i in matches:
                    uses[i] = uses.get(i, 0) + 1
            for key, matches in candidates.items():
                if len(matches) == 1 and uses[matches[0]] == 1:
                    tracks[key]["size"] = cached[matches[0]][2]
    except (OSError, ValueError, KeyError, TypeError):
        return


def report(tracks: dict):
    """Per-folder purity: does the library folder agree with the model?"""
    by_folder: dict[str, list[dict]] = {}
    for key, rec in tracks.items():
        folder = key.split("/")[0] if "/" in key else "(root)"
        by_folder.setdefault(folder, []).append(rec)

    print("\nFolder vs model (top mood / top genre per folder):")
    print("%-42s %5s  %-18s %-18s %s" % ("folder", "n", "top mood", "top genre", "agreement"))
    for folder in sorted(by_folder):
        recs = by_folder[folder]
        moods = [r.get("mood", "") for r in recs]
        genres = [r.get("genre", "") for r in recs]
        if not moods:
            continue
        top_mood = max(set(moods), key=moods.count)
        top_genre = max(set(genres), key=genres.count)
        agree = 100.0 * moods.count(top_mood) / len(moods)
        print("%-42s %5d  %-18s %-18s %5.0f%%"
              % (folder[:42], len(recs), top_mood[:18], top_genre[:18], agree))

    voice = sum(1 for r in tracks.values() if r.get("voice_score", 0) >= 0.5)
    print("\nVoice >= 0.5: %d of %d tracks (%.0f%%)"
          % (voice, len(tracks), 100.0 * voice / max(1, len(tracks))))


# ----------------------------- MAIN -----------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="Tag a music library with Essentia/MTG models.")
    ap.add_argument("--music-dir", help="override MUSIC_DIR (Windows or WSL path)")
    ap.add_argument("--extra", action="append",
                    help="extra folder outside MUSIC_DIR (repeatable; default: EXTRA_MUSIC_DIRS in .env)")
    ap.add_argument("--models", default=str(DEFAULT_MODELS), help="model folder")
    ap.add_argument("--out", help="output JSON path")
    ap.add_argument("--user-data", help="user data folder in WSL form")
    ap.add_argument("--limit", type=int, help="only tag the first N tracks")
    ap.add_argument("--force", action="store_true", help="ignore the cache")
    ap.add_argument("--report", action="store_true", help="print folder agreement")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    user_data = Path(args.user_data).expanduser() if args.user_data else REPO / "user_data"

    env_path = user_data / "config" / ".env"
    env = parse_env(env_path)
    music = args.music_dir or os.environ.get("MUSIC_DIR", env.get("MUSIC_DIR", ""))
    if not music:
        print(f"MUSIC_DIR is not set. Add it to {env_path} (see app/defaults/config.env.example).")
        return 2
    music = to_wsl_path(music)
    if not os.path.isdir(music):
        print("MUSIC_DIR does not exist inside WSL: %s" % music)
        print("Check the path, or pass --music-dir /mnt/c/...")
        return 2

    models = Path(args.models).expanduser()
    require_models(models)

    out_path = Path(args.out).expanduser() if args.out else user_data / "analysis" / "essentia_tags.json"
    print("Library :", music)
    print("Models  :", models)
    print("Output  :", out_path)

    tagger = None
    fingerprint = Tagger.fingerprint(models)

    payload = {"meta": {}, "tracks": {}}
    if out_path.exists() and not args.force:
        try:
            payload = json.loads(out_path.read_text(encoding="utf-8"))
            if payload.get("meta", {}).get("fingerprint") != fingerprint:
                print("Model files changed since the last run; re-tagging everything.")
                payload = {"meta": {}, "tracks": {}}
        except Exception as e:
            print("Existing JSON unreadable (%s); starting fresh." % e)
            payload = {"meta": {}, "tracks": {}}

    tracks = payload.setdefault("tracks", {})
    history = payload.setdefault("history", {})
    original_keys = set(tracks)
    previous_root = payload.get("library_root")
    payload["library_root"] = music
    extra_win = extra_folders(os.environ.get("EXTRA_MUSIC_DIRS", env.get("EXTRA_MUSIC_DIRS", "")))
    extra_win += args.extra or []
    extra_wsl, seen_extra = [], set()
    for folder in extra_win:
        wsl = to_wsl_path(folder)
        if not os.path.isdir(wsl):
            print("Extra folder not reachable, skipped:", folder)
            continue
        if os.path.normcase(wsl) in seen_extra or wsl.rstrip("/") == music.rstrip("/"):
            continue
        seen_extra.add(os.path.normcase(wsl))
        extra_wsl.append(wsl)

    files = find_tracks(music)
    for folder in extra_wsl:
        files += find_tracks(folder)
    if extra_wsl:
        print("Extra folders: %d (tagged with absolute keys)" % len(extra_wsl))
    if args.limit:
        files = files[: args.limit]
    if not files:
        print("No audio files found under", music)
        return 2

    if not args.force:
        enrich_legacy_sizes(tracks, user_data)
        current = {}
        for path in files:
            try:
                stat = os.stat(path)
            except OSError:
                continue
            key = rel_key(path, music) if path.startswith(music.rstrip("/") + "/") else extra_key(path)
            current[key] = (stat.st_size, stat.st_mtime)
            record = tracks.get(key)
            if isinstance(record, dict) and record.get("mtime") == stat.st_mtime:
                record.setdefault("size", stat.st_size)
        relocated = reuse_relocated(tracks, current)
        if relocated:
            print("Reused existing tags for %d uniquely matched relocated tracks." % relocated, flush=True)

    print("Found %d tracks (%d already tagged)\n" % (len(files), len(tracks)))
    done = skipped = reused = 0
    t_start = time.time()
    last_save = t_start
    ffprobe = shutil.which("ffprobe")

    def checkpoint(partial):
        payload["meta"] = {
            "fingerprint": fingerprint, "sample_rate": SAMPLE_RATE,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "heads": list(HEADS), "tracks": len(tracks), "partial": partial,
        }
        save(out_path, payload)

    for i, path in enumerate(files, 1):
        if i == 1 or i % 10 == 0 or time.time() - last_save > 1:
            print("TAG_PROGRESS %d/%d" % (i - 1, len(files)), flush=True)
        key = rel_key(path, music) if path.startswith(music.rstrip("/") + "/") else extra_key(path)
        try:
            stat = os.stat(path)
            mtime = stat.st_mtime
        except OSError as e:
            print("Skipped: %s (%s)" % (key, e))
            skipped += 1
            continue

        old = tracks.get(key)
        same_location = previous_root in (None, music) or key == extra_key(path)
        exact = (same_location and old and old.get("mtime") == mtime
                 and old.get("size") == stat.st_size)
        digest = old.get("sha256") if exact and key in original_keys else None
        if not digest:
            try:
                with open(path, "rb") as audio:
                    h = hashlib.sha256()
                    for block in iter(lambda: audio.read(1024 * 1024), b""):
                        h.update(block)
                    digest = h.hexdigest()
            except OSError as e:
                print("Skipped: %s (%s)" % (key, e))
                skipped += 1
                continue
        # Keep the content index independently of the active path: A -> B -> C
        # and returning after a removal must not create ambiguous path aliases.
        saved = history.get(digest)
        if not args.force and (saved or (exact and old.get("sha256", digest) == digest)):
            tracks[key] = dict(saved or old, sha256=digest, size=stat.st_size, mtime=mtime)
            history.setdefault(digest, tracks[key])
            reused += 1
            if not args.quiet:
                print("[%d/%d] cached  %s" % (i, len(files), key))
            continue

        t0 = time.time()
        try:
            duration = track_duration(path, ffprobe)
            print(f"TAG_PROGRESS {i - 1}/{len(files)} Analyzing "
                  f"{os.path.basename(path)} ({duration})", flush=True)
            if tagger is None:
                tagger = Tagger(models)
            rec = tagger.tag(path)
        except Exception as e:
            print("Skipped: %s (%s)" % (key, e))
            skipped += 1
            continue
        rec["mtime"] = mtime
        rec["size"] = stat.st_size
        rec["sha256"] = digest
        history[digest] = rec
        tracks[key] = rec
        done += 1

        if not args.quiet:
            print("[%d/%d] %5.1fs  %-42s mood=%-12s genre=%-10s voice=%.2f"
                  % (i, len(files), time.time() - t0, key[:42],
                     rec["mood"][:12], rec["genre"][:10], rec["voice_score"]))

        checkpoint(True)
        last_save = time.time()

    checkpoint(False)

    print("TAG_PROGRESS %d/%d" % (len(files), len(files)), flush=True)
    elapsed = time.time() - t_start
    print("\nTagged %d, cached %d, skipped %d in %.1f min"
          % (done, reused, skipped, elapsed / 60.0))
    print("Wrote", out_path)
    if args.report:
        report(tracks)
    return 0 if tracks else 2


if __name__ == "__main__":
    sys.exit(main())
